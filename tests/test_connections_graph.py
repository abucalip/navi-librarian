"""Edges among loaded nodes for GET /api/knowledge/connections?include_graph=true (Connections plan, Phase 1).

Store-only checks of ``pairs_for_page`` and ``KnowledgeReader.connections_page``: a pair belongs to the page where
its later endpoint arrives, pages added together equal one single page, retries are identical, and nothing is
promoted to a credit. The routes and fixtures are checked in test_api_knowledge_routes.py and
test_intelligence_contract_fixtures.py.
"""
import tempfile
import unittest
from pathlib import Path

from intelligence.graph import Limits, explore, pairs_for_page
from intelligence.knowledge import KnowledgeReader
from intelligence.store import open_store
from intelligence.store import repositories as repo

DUMP = dict(evidence_class="source_explicit", match_quality="exact_mbid", source="musicbrainz_dump")


class GraphTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = open_store(Path(self.tmp.name) / "intelligence.sqlite3")
        self.addCleanup(self.db.close)

    def ent(self, kind, name, mbid=None, **kw):
        return repo.upsert_entity(self.db, kind, name, mbid=mbid or f"{kind}-{name}".lower(), **kw)[0]

    def link(self, a, b, relation, **kw):
        return repo.add_edge(self.db, a, b, relation, **{**DUMP, **kw})[0]

    def sideman_store(self):
        """A leader on three albums; one musician credited on a recording of each, on top of the leader's credits."""
        self.leader = self.ent("artist", "Leader")
        self.albums = [self.ent("release_group", n) for n in ("A", "B", "C")]
        names = dict(zip(self.albums, "ABC"))
        self.musician = self.ent("artist", "Musician")
        self.recordings = []
        for album in self.albums:
            self.link(self.leader, album, "producer")
            rec = self.ent("recording", f"Take {names[album]}")
            self.recordings.append(rec)
            self.link(rec, album, "part_of_release")
            self.link(self.musician, rec, "instrument", role="piano")

    def walk(self, limit=2, cursor=None, **kw):
        flags = {"collapse_tracks": True, **kw}
        limits = Limits(max_depth=2, max_rows=200, page_size=limit)
        page = explore(self.db, self.leader, limits=limits, cursor=cursor, **flags)
        return page, pairs_for_page(self.db, page, limits=limits, **flags)

    def reader(self):
        return KnowledgeReader(self.db, clock=lambda: 0.0)

    def key(self, pair):
        return pair.near_id, pair.far_id


class PairsTests(GraphTestCase):
    def test_a_musician_on_three_albums_across_two_pages_gives_three_pairs(self):
        self.sideman_store()
        first, first_pairs = self.walk()
        second, second_pairs = self.walk(cursor=first.next_cursor)
        self.assertEqual([h.entity_id for h in first.hops], self.albums[:2])
        self.assertEqual([h.entity_id for h in second.hops], [self.albums[2], self.musician])
        # Page one: only the leader's links; the musician has not arrived yet, so nothing waits on a future endpoint.
        self.assertEqual({self.key(p) for p in first_pairs.pairs}, {(self.leader, a) for a in self.albums[:2]})
        # Page two: the leader's third album, then every musician pair, two of them to albums of the earlier page.
        self.assertEqual({self.key(p) for p in second_pairs.pairs},
                         {(self.leader, self.albums[2])} | {(a, self.musician) for a in self.albums})
        tracks = sorted(e.track_id for p in second_pairs.pairs if p.far_id == self.musician
                        for e in p.evidence)
        self.assertEqual(tracks, sorted(self.recordings))
        for p in second_pairs.pairs:
            if p.far_id == self.musician:
                (only,) = p.evidence
                self.assertEqual((only.scope, only.evidence.role, only.evidence.direction), ("recording", "piano", "in"))
                self.assertTrue(p.credit)

    def test_pages_added_together_equal_one_single_page(self):
        self.sideman_store()
        _, single_pairs = self.walk(limit=50)
        for size in (1, 2, 3):
            with self.subTest(page_size=size):
                merged, cursor = [], None
                while True:
                    page, pairs = self.walk(limit=size, cursor=cursor)
                    merged.extend(pairs.pairs)
                    cursor = page.next_cursor
                    if cursor is None:
                        break
                self.assertEqual(merged, list(single_pairs.pairs))
                self.assertEqual(len({self.key(p) for p in merged}), len(merged), "a pair is never returned twice")

    def test_retrying_a_cursor_returns_the_same_pairs(self):
        self.sideman_store()
        first, _ = self.walk()
        self.assertEqual(self.walk(cursor=first.next_cursor)[1], self.walk(cursor=first.next_cursor)[1])
        self.assertEqual(self.walk()[1], self.walk()[1])

    def test_multiple_roles_and_sources_stay_distinct(self):
        self.sideman_store()
        self.link(self.musician, self.recordings[0], "vocal", role="backing vocals")
        self.link(self.musician, self.recordings[0], "instrument", role="piano", source="library_tag")
        self.link(self.musician, self.albums[0], "producer")  # stated on the album itself
        _, pairs = self.walk(limit=50)
        (pair,) = [p for p in pairs.pairs if self.key(p) == (self.albums[0], self.musician)]
        seen = {(e.scope, e.evidence.relation, e.evidence.role, e.evidence.source) for e in pair.evidence}
        self.assertEqual(seen, {("recording", "instrument", "piano", "musicbrainz_dump"),
                                ("recording", "vocal", "backing vocals", "musicbrainz_dump"),
                                ("recording", "instrument", "piano", "library_tag"),
                                ("direct", "producer", None, "musicbrainz_dump")})

    def test_a_credit_on_a_work_carries_the_recording_it_was_reached_through(self):
        self.sideman_store()
        work = self.ent("work", "Song")
        writer = self.ent("artist", "Writer")
        self.link(self.recordings[0], work, "performance")
        self.link(writer, work, "composer")
        _, pairs = self.walk(limit=50)
        (pair,) = [p for p in pairs.pairs if self.key(p) == (self.albums[0], writer)]
        (only,) = pair.evidence
        self.assertEqual((only.scope, only.track_id, only.evidence.relation), ("work", self.recordings[0], "composer"))

    def test_non_credit_links_are_kept_apart_and_filtered_by_credits_only(self):
        self.sideman_store()
        self.link(self.musician, self.albums[1], "similar", evidence_class="inferred", match_quality="exact_mbid")
        self.link(self.musician, self.albums[2], "mentioned", match_quality="fuzzy_unconfirmed")
        _, every = self.walk(limit=50)
        inferred = [p for p in every.pairs if self.key(p) == (self.albums[1], self.musician)][0]
        self.assertTrue(inferred.credit, "the recording credit is still a credit")
        self.assertEqual(sorted(e.evidence.evidence_class for e in inferred.evidence), ["inferred", "source_explicit"])
        weak = [p for p in every.pairs if self.key(p) == (self.albums[2], self.musician)][0]
        self.assertEqual(sorted(e.evidence.match_quality for e in weak.evidence), ["exact_mbid", "fuzzy_unconfirmed"])
        _, credits = self.walk(limit=50, credits_only=True)
        for p in credits.pairs:
            self.assertTrue(all(e.evidence.evidence_class != "inferred" for e in p.evidence))
            self.assertTrue(all(e.evidence.match_quality != "fuzzy_unconfirmed" for e in p.evidence))

    def test_an_inferred_only_link_is_never_a_credit(self):
        a, b = self.ent("artist", "P"), self.ent("artist", "Q")
        self.link(a, b, "similar", evidence_class="inferred")
        page = explore(self.db, a)
        (pair,) = pairs_for_page(self.db, page).pairs
        self.assertFalse(pair.credit)
        self.assertEqual(pairs_for_page(self.db, explore(self.db, a, credits_only=True), credits_only=True).pairs, ())

    def test_relation_and_direction_filters_follow_the_walk(self):
        self.sideman_store()
        _, only = self.walk(limit=50, relations=["producer"], collapse_tracks=False)
        self.assertEqual({self.key(p) for p in only.pairs}, {(self.leader, a) for a in self.albums})
        # "in" keeps edges that arrive at the endpoint the walk reached first: the leader produced the albums, so none.
        _, arriving = self.walk(limit=50, direction="in", collapse_tracks=False)
        self.assertFalse([p for p in arriving.pairs if p.near_id == self.leader])
        _, leaving = self.walk(limit=50, direction="out", collapse_tracks=False)
        self.assertEqual({self.key(p) for p in leaving.pairs if p.near_id == self.leader},
                         {(self.leader, a) for a in self.albums})

    def test_without_collapsing_tracks_a_recording_is_its_own_node(self):
        self.sideman_store()
        page = explore(self.db, self.albums[0], limits=Limits(max_depth=1))
        pairs = pairs_for_page(self.db, page, limits=Limits(max_depth=1))
        self.assertEqual({self.key(p) for p in pairs.pairs},
                         {(self.albums[0], self.leader), (self.albums[0], self.recordings[0])})

    def test_the_pair_cap_reports_partial_and_stops_deterministically(self):
        self.sideman_store()
        page, _ = self.walk(limit=50)
        capped = pairs_for_page(self.db, page, limits=Limits(max_depth=2), collapse_tracks=True, max_pairs=4)
        full = pairs_for_page(self.db, page, limits=Limits(max_depth=2), collapse_tracks=True)
        self.assertEqual(capped.truncated, "edge_cap")
        self.assertEqual(capped.pairs, full.pairs[:4])
        self.assertLess(capped.checked, capped.total)
        self.assertIsNone(full.truncated)

    def test_the_time_cap_reports_partial(self):
        self.sideman_store()
        page, _ = self.walk(limit=50)
        ticks = iter(range(100))
        result = pairs_for_page(self.db, page, limits=Limits(max_seconds=1.5), collapse_tracks=True,
                                clock=lambda: next(ticks))
        self.assertEqual(result.truncated, "time")
        self.assertLess(result.checked, result.total)

    def test_reading_pairs_writes_nothing(self):
        self.sideman_store()
        before = list(self.db.iterdump())
        self.walk(limit=50)
        self.assertEqual(before, list(self.db.iterdump()))


class ReaderGraphTests(GraphTestCase):
    def body(self, **kw):
        args = dict(mbid="artist-leader", type="artist", collapse_tracks=True, include_graph=True,
                    limits=Limits(max_depth=2, max_rows=200, page_size=2))
        return self.reader().connections_page(**{**args, **kw})

    def test_dense_artist_first_page_contains_musicians_and_shared_credits(self):
        self.sideman_store()
        for i in range(510):
            self.link(self.leader, self.ent("recording", f"Session {i}"), "instrument")
        for recording in self.recordings:
            self.link(self.leader, recording, "instrument")
        person = self.ent("artist", "Relative")
        self.link(self.leader, person, "married")
        self.link(self.albums[0], person, "named after artist")
        limits = Limits(max_depth=2, max_rows=500, page_size=50)
        body = self.body(limits=limits, credits_only=True)
        self.assertIsNone(body["truncated"])
        self.assertEqual([h["depth"] for h in body["hops"]], [1, 1, 1, 2])
        self.assertEqual(body["hops"][-1]["via_mbid"], "release_group-a")
        musician = [e for e in body["edges"] if e["to"]["mbid"] == "artist-musician"]
        self.assertEqual(len(musician), 3)
        self.assertTrue(all(e["credit"] and e["evidence"][0]["track_mbid"] for e in musician))
        raw = self.body(limits=Limits(max_depth=1, max_rows=600, page_size=600), collapse_tracks=False,
                        credits_only=True, include_graph=False)
        self.assertIn("artist-relative", [h["entity"]["mbid"] for h in raw["hops"]])
        unfiltered = self.body(limits=limits)
        context = [e for e in unfiltered["edges"] if e["to"]["mbid"] == "artist-relative"]
        self.assertEqual(len(context), 2)
        self.assertFalse(any(e["credit"] or e["evidence"][0]["credit"] for e in context))

    def test_track_only_player_reaches_album_then_bandmate(self):
        self.leader = self.ent("artist", "Leader")
        track = self.ent("recording", "Take")
        album = self.ent("release", "Album")
        self.link(self.leader, track, "instrument")
        self.link(track, album, "track_on")
        self.link(self.ent("artist", "Bandmate"), track, "vocal")
        result = self.body(credits_only=True)
        self.assertEqual([h["entity"]["mbid"] for h in result["hops"]], ["release-album", "artist-bandmate"])
        self.assertEqual(result["edges"][0]["evidence"][0]["scope"], "recording")

    def test_dense_direct_links_leave_space_for_album_people_across_pages(self):
        self.leader = self.ent("artist", "Leader")
        for i in range(8):
            self.link(self.leader, self.ent("label", str(i)), "released_on")
        album = self.ent("release", "First")
        self.link(album, self.leader, "release_artist")
        self.link(self.ent("artist", "Player"), album, "instrument")
        limits = Limits(max_depth=2, max_rows=6, page_size=1)
        names, cursor = [], None
        while True:
            page = self.body(limits=limits, cursor=cursor)
            names.extend(h["entity"]["canonical_name"] for h in page["hops"])
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(page["truncated"], "rows")
        self.assertEqual(names[0], "First")
        self.assertIn("Player", names)
        self.assertEqual(len(names), len(set(names)))

    def test_the_legacy_body_is_unchanged_without_the_flag(self):
        self.sideman_store()
        legacy = self.body(include_graph=False)
        self.assertEqual(set(legacy), {"start", "hops", "next_cursor", "truncated", "sources"})
        graph = self.body()
        self.assertEqual({k: v for k, v in graph.items() if k in legacy}, legacy)
        self.assertEqual(set(graph) - set(legacy), {"edges", "album_dates", "graph_coverage"})

    def test_pages_merge_to_the_single_page_body(self):
        self.sideman_store()
        single = self.body(limits=Limits(max_depth=2, max_rows=200, page_size=50))
        one = self.body()
        two = self.body(cursor=one["next_cursor"])
        self.assertEqual(one["edges"] + two["edges"], single["edges"])
        self.assertEqual(one["album_dates"] + two["album_dates"], single["album_dates"])
        self.assertEqual(two, self.body(cursor=one["next_cursor"]), "a retried page is identical")

    def test_one_musician_three_pairs_all_distinct_evidence(self):
        self.sideman_store()
        two = self.body(cursor=self.body()["next_cursor"])
        musician = [e for e in two["edges"] if e["to"]["mbid"] == "artist-musician"]
        self.assertEqual([e["from"] for e in musician],
                         [{"type": "release_group", "mbid": f"release_group-{n}"} for n in "abc"])
        tracks = [e["evidence"][0]["track"] for e in musician]
        self.assertEqual(tracks, ["Take A", "Take B", "Take C"])
        self.assertEqual(len({e["evidence"][0]["track_mbid"] for e in musician}), 3)
        for edge in musician:
            (ev,) = edge["evidence"]
            self.assertEqual((ev["scope"], ev["role"], ev["direction"], ev["credit"]), ("recording", "piano", "in", True))
            self.assertEqual(ev["source"], "musicbrainz_dump")
        self.assertNotIn("'id'", str(two))

    def test_duplicate_editions_share_one_album_date_and_unknown_dates_are_null(self):
        self.sideman_store()
        for name, date in (("A1", "1999-03-02"), ("A2", "1998-11"), ("A3", "")):
            edition = self.ent("release", name)
            self.link(edition, self.albums[0], "member_of")
            with self.db:
                self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (edition, date))
        with self.db:
            self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, '1960')", (self.albums[1],))
        body = self.body(limits=Limits(max_depth=1, max_rows=200, page_size=50))
        dates = {d["mbid"]: (d["date"], d["precision"]) for d in body["album_dates"]}
        self.assertEqual(dates["release_group-a"], ("1998-11", "month"), "earliest known across editions")
        self.assertEqual(dates["release_group-b"], ("1960", "year"))
        self.assertEqual(dates["release_group-c"], (None, None))
        self.assertEqual(len(body["album_dates"]), 3, "one entry per displayed album, never per edition")
        self.assertEqual(body["graph_coverage"]["dates"], {
            "complete": True, "reasons": [], "albums": 3, "dated": 2, "unknown": 1, "unfinished": 0})
        self.assertEqual(body["graph_coverage"]["edges"], {"complete": True, "reasons": [], "checked": 3, "loaded": 3})

    def test_dates_match_the_timeline_logic_and_come_with_the_page_they_arrive_on(self):
        from intelligence.knowledge.timeline import _album_date
        self.sideman_store()
        with self.db:
            for album, date in zip(self.albums, ("1959-08-17", "1964", "")):
                self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (album, date))
        one = self.body()
        two = self.body(cursor=one["next_cursor"])
        self.assertEqual([d["mbid"] for d in one["album_dates"]], ["release_group-a", "release_group-b"])
        self.assertEqual([d["mbid"] for d in two["album_dates"]], ["release_group-c"])
        for album in self.albums:
            entity = repo.get_entity(self.db, album)
            body = one if album in self.albums[:2] else two
            row = next(d for d in body["album_dates"] if d["mbid"] == entity["mbid"])
            self.assertEqual(row["date"], _album_date(self.db, entity))

    def test_an_album_start_is_dated_on_the_first_page_only(self):
        self.sideman_store()
        first = self.reader().connections_page(mbid="release_group-a", type="release_group", include_graph=True,
                                               limits=Limits(max_depth=1, page_size=1), collapse_tracks=True)
        self.assertEqual([d["mbid"] for d in first["album_dates"]], ["release_group-a"])
        self.assertIsNotNone(first["next_cursor"])
        later = self.reader().connections_page(mbid="release_group-a", type="release_group", include_graph=True,
                                               limits=Limits(max_depth=1, page_size=1), collapse_tracks=True,
                                               cursor=first["next_cursor"])
        self.assertEqual(later["album_dates"], [])

    def test_unfinished_date_lookups_are_counted_apart_from_unknown_dates(self):
        ticks = iter(range(1000))
        reader = KnowledgeReader(self.db, clock=lambda: next(ticks) * 10.0)
        albums = [{"id": self.ent("release_group", f"G{i}"), "type": "release_group", "mbid": f"g{i}"} for i in range(150)]
        dates, unfinished = reader._album_dates(albums, Limits(max_seconds=15.0))
        self.assertEqual((len(dates), unfinished), (100, 50))
        self.assertTrue(all(d["date"] is None for d in dates))

    def test_a_time_limited_page_says_which_lookup_stopped(self):
        self.sideman_store()
        ticks = iter(range(1000))
        reader = KnowledgeReader(self.db, clock=lambda: next(ticks) * 10.0)
        body = reader.connections_page(mbid="artist-leader", type="artist", include_graph=True, collapse_tracks=True,
                                       limits=Limits(max_depth=2, max_rows=200, page_size=50, max_seconds=15.0))
        edges = body["graph_coverage"]["edges"]
        self.assertEqual((edges["complete"], edges["reasons"]), (False, ["time"]))
        self.assertLess(edges["checked"], edges["loaded"])

    def test_artist_walk_folds_reissues_ranks_essentials_first_and_includes_sidemen_on_page_one(self):
        coltrane = self.ent("artist", "John Coltrane", mbid="mbid-coltrane")
        elvin = self.ent("artist", "Elvin Jones", mbid="mbid-elvin")
        mccoy = self.ent("artist", "McCoy Tyner", mbid="mbid-mccoy")
        # 6 reissues of A Love Supreme (one owned, earliest date on another)
        als_titles = [
            ("A Love Supreme", 0, "1965-02"),
            ("A Love Supreme (Deluxe Edition)", 0, "2002"),
            ("A Love Supreme (Remastered)", 1, "2015"),
            ("A Love Supreme [Japan SHM-CD]", 0, "2010"),
            ("A Love Supreme (Bonus Tracks)", 0, "2008"),
            ("A Love Supreme: Complete Masters", 0, "2015-11"),
        ]
        for idx, (title, owned, date) in enumerate(als_titles):
            rel = self.ent("release", title, mbid=f"rel-als-{idx}", owned=owned)
            self.link(rel, coltrane, "release_artist")
            with self.db:
                self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (rel, date))
            rec = self.ent("recording", f"Acknowledgement {idx}", mbid=f"rec-als-{idx}")
            self.link(rec, rel, "appears_on")
            self.link(elvin, rec, "instrument", role="drums")
            self.link(mccoy, rec, "instrument", role="piano")
        # 10 more studio albums so total exceeds initial_albums=8
        for i in range(10):
            rel = self.ent("release", f"Studio Album {i:02d}", mbid=f"rel-studio-{i}")
            self.link(rel, coltrane, "release_artist")
            with self.db:
                self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (rel, f"{1957 + (i % 8)}"))
            rec = self.ent("recording", f"Track {i}", mbid=f"rec-studio-{i}")
            self.link(rec, rel, "appears_on")
            self.link(elvin, rec, "instrument", role="drums")
        # 1 compilation box set (even with high plays, should sort after studio albums)
        comp = self.ent("release", "The Best of John Coltrane", mbid="rel-comp")
        self.link(comp, coltrane, "release_artist")
        rec_comp = self.ent("recording", "Comp Track", mbid="rec-comp")
        self.link(rec_comp, comp, "appears_on")
        self.link(elvin, rec_comp, "instrument", role="drums")

        def fake_cache_get(key, ttl_seconds=0):
            if key == "lb:popularity:top-release-groups:mbid-coltrane":
                return [
                    {"release_group_mbid": "rg-als", "name": "A Love Supreme", "playcount": 50000, "listeners": 5000},
                    {"release_group_mbid": "rg-s09", "name": "Studio Album 09", "playcount": 12000, "listeners": 1200},
                    {"release_group_mbid": "rg-comp", "name": "The Best of John Coltrane", "playcount": 99999, "listeners": 9999},
                ]
            return None

        reader = KnowledgeReader(self.db, cache_get=fake_cache_get)
        page1 = reader.connections_page(
            mbid="mbid-coltrane", type="artist", collapse_tracks=True, include_graph=True,
            limits=Limits(max_depth=2, max_rows=200, page_size=50),
        )
        hops = page1["hops"]
        d1_albums = [h for h in hops if h["depth"] == 1 and h["entity"]["type"] in ("release", "release_group")]
        d2_people = [h for h in hops if h["depth"] == 2 and h["entity"]["type"] in ("artist", "person", "group")]
        # Only 1 canonical A Love Supreme, Essentials first, compilation not on Page 1.
        als_hits = [h for h in d1_albums if h["entity"]["canonical_name"].startswith("A Love Supreme")]
        self.assertEqual(len(als_hits), 1)
        self.assertEqual(als_hits[0]["entity"]["owned"], 1, "owned propagates from folded reissue")
        self.assertEqual(d1_albums[0]["entity"]["canonical_name"], "A Love Supreme")
        self.assertEqual(d1_albums[1]["entity"]["canonical_name"], "Studio Album 09")
        self.assertNotIn("The Best of John Coltrane", [h["entity"]["canonical_name"] for h in d1_albums])
        self.assertLessEqual(len(d1_albums), 8)
        # Sidemen arrive on Page 1 alongside their albums.
        self.assertEqual({h["entity"]["mbid"] for h in d2_people}, {"mbid-elvin", "mbid-mccoy"})
        # Earliest date across folded editions is kept.
        als_mbid = als_hits[0]["entity"]["mbid"]
        date_by_mbid = {d["mbid"]: d["date"] for d in page1["album_dates"]}
        self.assertEqual(date_by_mbid[als_mbid], "1965-02")
        # Shared edges connect Elvin and McCoy to A Love Supreme.
        self.assertTrue(any(
            {e["from"]["mbid"], e["to"]["mbid"]} == {als_mbid, "mbid-elvin"} and e["credit"]
            for e in page1["edges"]
        ))

    def test_reissue_bonus_tracks_do_not_leak_credits_and_lifespan_and_recording_dates_surface(self):
        from intelligence.graph.path_stop_facts import shared_albums

        miles = self.ent("artist", "Miles Davis", mbid="mbid-miles", owned=1)
        self.db.execute(
            "INSERT INTO artist_life_span (entity_id, begin_date, end_date, ended) VALUES (?, ?, ?, 1)",
            (miles, "1926-05-26", "1991-09-28"),
        )
        bill = self.ent("artist", "Bill Evans", mbid="mbid-bill")
        gil = self.ent("artist", "Gil Evans", mbid="mbid-gil")

        # 1959 original pressing vs 2009 bonus-track reissue folded into Kind of Blue.
        kob_orig = self.ent("release", "Kind of Blue", mbid="mbid-kob-1959")
        kob_pd = self.ent("release", "Kind of Blue", mbid="mbid-kob-2009", owned=1)
        self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (kob_orig, "1959-08-17"))
        self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (kob_pd, "2009"))
        self.link(kob_orig, miles, "release_artist")
        self.link(kob_pd, miles, "release_artist")

        rec_sowhat = self.ent("recording", "So What", mbid="mbid-rec-sowhat")
        rec_bonus = self.ent("recording", "Summertime", mbid="mbid-rec-bonus")
        self.link(rec_sowhat, kob_orig, "track_on")
        self.link(rec_sowhat, kob_pd, "track_on")
        self.link(rec_bonus, kob_pd, "track_on")
        self.link(bill, rec_sowhat, "instrument", role="piano", valid_from="1959-03-02")
        self.link(gil, rec_bonus, "arranger")

        # Posthumous original release with stated recording date + release_group first_release_date.
        arch_rg = self.ent("release_group", "Archival Live", mbid="mbid-rg-arch")
        arch_rel = self.ent("release", "Archival Live (2015 Reissue)", mbid="mbid-rel-arch-2015", owned=1)
        self.db.execute(
            "INSERT INTO release_group_facts (entity_id, primary_type, secondary_types, first_release_date) "
            "VALUES (?, 'Album', '[\"Live\"]', ?)",
            (arch_rg, "1998"),
        )
        self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (arch_rel, "2015"))
        self.link(arch_rel, arch_rg, "member_of")
        self.link(arch_rel, miles, "release_artist")
        rec_arch = self.ent("recording", "Live Tune", mbid="mbid-rec-arch")
        self.link(rec_arch, arch_rel, "track_on")
        self.link(bill, rec_arch, "instrument", role="piano", valid_from="1958-05-26")

        reader = KnowledgeReader(self.db)
        page = reader.connections_page(
            mbid="mbid-miles", type="artist", collapse_tracks=True, include_graph=True,
            limits=Limits(max_depth=2, max_rows=200, page_size=50),
        )
        self.assertEqual(page["start"]["life_span"], {"begin": "1926-05-26", "end": "1991-09-28", "ended": True})
        hop_mbids = {h["entity"]["mbid"] for h in page["hops"]}
        self.assertIn("mbid-bill", hop_mbids)
        self.assertNotIn("mbid-gil", hop_mbids, "bonus-track sideman from 2009 reissue must not leak")

        dates = {d["mbid"]: d for d in page["album_dates"]}
        self.assertEqual(dates["mbid-kob-1959"]["date"], "1959-08-17")
        self.assertEqual(dates["mbid-kob-1959"]["recorded_date"], "1959-03-02")
        self.assertEqual(dates["mbid-rg-arch"]["date"], "1998")
        self.assertEqual(dates["mbid-rg-arch"]["recorded_date"], "1958-05-26")

        # Paths shared_albums also resolves the 2015 reissue to the release group's 1998 original date.
        shared = shared_albums(self.db, [arch_rel])
        self.assertEqual(shared[0]["year"], 1998)

    def test_lazy_batch_scan_demotes_mono_box_set_and_balances_sidemen_across_page_one_albums(self):
        miles = self.ent("artist", "Miles Davis", mbid="mbid-miles-rr", owned=1)
        # Box set with 45 sidemen should be demoted below studio albums and never starve Page 1.
        box = self.ent("release", "The Original Mono Recordings", mbid="mbid-mono-box", owned=1)
        self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, '2013-11-11')", (box,))
        self.link(box, miles, "release_artist")
        box_rec = self.ent("recording", "Box Track", mbid="mbid-box-rec")
        self.link(box_rec, box, "track_on")
        for i in range(45):
            p = self.ent("artist", f"Box Player {i:02d}", mbid=f"mbid-box-p-{i:02d}")
            self.link(p, box_rec, "instrument", role="trumpet")

        # 8 studio albums: album 0 is very dense (40 sidemen), album 7 (Bitches Brew) has 6 distinct sidemen.
        studio_mbids = []
        for idx in range(8):
            title = "Bitches Brew" if idx == 7 else f"Studio {idx}"
            mbid = "mbid-bitches-brew" if idx == 7 else f"mbid-studio-{idx}"
            studio_mbids.append(mbid)
            rel = self.ent("release", title, mbid=mbid, owned=1)
            self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (rel, f"{1957 + idx}"))
            self.link(rel, miles, "release_artist")
            rec = self.ent("recording", f"Track {idx}", mbid=f"mbid-st-rec-{idx}")
            self.link(rec, rel, "track_on")
            sideman_n = 40 if idx == 0 else (6 if idx == 7 else 4)
            for s in range(sideman_n):
                p = self.ent("artist", f"Alb{idx} Sideman {s:02d}", mbid=f"mbid-a{idx}-s{s:02d}")
                self.link(p, rec, "instrument", role="piano")

        # 12 extra albums beyond Page 1 to verify Page 1 does not time out pre-scanning them.
        for extra in range(12):
            rel = self.ent("release", f"Later Album {extra:02d}", mbid=f"mbid-later-{extra:02d}")
            self.db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (rel, f"{1980 + extra}"))
            self.link(rel, miles, "release_artist")
            rec = self.ent("recording", f"Later Track {extra:02d}", mbid=f"mbid-later-rec-{extra:02d}")
            self.link(rec, rel, "track_on")
            p = self.ent("artist", f"Later Sideman {extra:02d}", mbid=f"mbid-later-s{extra:02d}")
            self.link(p, rec, "instrument", role="drums")

        reader = KnowledgeReader(self.db)
        page1 = reader.connections_page(
            mbid="mbid-miles-rr", type="artist", collapse_tracks=True, include_graph=True,
            limits=Limits(max_depth=2, max_rows=500, page_size=50),
        )
        self.assertIsNone(page1["truncated"])
        self.assertIsNotNone(page1["next_cursor"])

        d1_mbids = [h["entity"]["mbid"] for h in page1["hops"] if h["depth"] == 1]
        self.assertNotIn("mbid-mono-box", d1_mbids, "box set must be demoted below studio albums")
        self.assertIn("mbid-bitches-brew", d1_mbids)

        d2_by_via: dict[str, list[str]] = {}
        for h in page1["hops"]:
            if h["depth"] == 2:
                d2_by_via.setdefault(h["via_mbid"], []).append(h["entity"]["mbid"])
        # Every album on Page 1 — including Bitches Brew — gets credited sidemen via round-robin.
        self.assertGreaterEqual(len(d2_by_via.get("mbid-bitches-brew", ())), 4)
        self.assertGreaterEqual(len(d2_by_via), 8, "via_mbid should balance across all 8 Page 1 albums")
        # Bitches Brew has credit edges to its sidemen on Page 1.
        bb_edges = [
            e for e in page1["edges"]
            if "mbid-bitches-brew" in (e["from"]["mbid"], e["to"]["mbid"]) and e["credit"]
            and "mbid-miles-rr" not in (e["from"]["mbid"], e["to"]["mbid"])
        ]
        self.assertGreaterEqual(len(bb_edges), 4)

        # Page 1 + Page 2 merge identically to walking with a smaller page_size (25).
        page2 = reader.connections_page(
            mbid="mbid-miles-rr", type="artist", collapse_tracks=True, include_graph=True,
            limits=Limits(max_depth=2, max_rows=500, page_size=50), cursor=page1["next_cursor"],
        )
        small_hops, cur = [], None
        while len(small_hops) < len(page1["hops"]) + len(page2["hops"]):
            chunk = reader.connections_page(
                mbid="mbid-miles-rr", type="artist", collapse_tracks=True, include_graph=True,
                limits=Limits(max_depth=2, max_rows=500, page_size=25), cursor=cur,
            )
            small_hops.extend(chunk["hops"])
            cur = chunk["next_cursor"]
            if cur is None:
                break
        self.assertEqual(page1["hops"] + page2["hops"], small_hops[:len(page1["hops"]) + len(page2["hops"])])


if __name__ == "__main__":
    unittest.main()
