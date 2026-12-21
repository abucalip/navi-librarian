"""Album page sections: owned tracks, the tracklist race, and similar albums."""
import threading
import time
import unittest
from unittest.mock import patch

from discovery.search.album_page import album_sections, find_album, mark_owned_tracks, owned_tracks, race_tracks
from discovery.search.artist_sections import ArtistNetwork
from discovery.search.index import build_owned_data
from discovery.search.providers import album_candidate, artist_candidate


class Store:
    def __init__(self):
        self.data = {}

    def read(self, key):
        return self.data.get(key)

    def write(self, key, value):
        self.data[key] = value


class FakeMusicBrainz:
    def __init__(self, tracks=(), delay=0.0, artists=(), albums=()):
        self.tracks = list(tracks)
        self.delay = delay
        self._artists = list(artists)
        self._albums = list(albums)

    def artists(self, query, *, remaining, cancelled):
        return self._artists

    def albums_by_artist(self, mbid, *, remaining, cancelled):
        return self._albums

    def artist_tags(self, mbid, *, remaining, cancelled):
        return []

    def release_group_tracks(self, mbid, *, remaining, cancelled):
        time.sleep(self.delay)
        return self.tracks


class FakeDeezer:
    def __init__(self, related=()):
        self._related = list(related)

    def similar(self, artist_name, *, remaining, cancelled):
        return self._related


def track(n, title, seconds=100):
    return {"track_number": n, "title": title, "duration_seconds": seconds}


def make_network(**kwargs):
    store = Store()
    values = dict(
        musicbrainz=FakeMusicBrainz(), popularity=lambda mbids, can_cache: {}, bio=lambda name: None,
        cache_read=store.read, cache_write=store.write, deadline_seconds=3.0,
    )
    values.update(kwargs)
    network = ArtistNetwork(**values)
    network.store = store
    return network


def owned():
    return build_owned_data(
        generation=1, built_at=0,
        artists=[{"id": "ar1", "name": "Radiohead", "album_count": 1}],
        albums=[{"id": "al1", "artist": "Radiohead", "artist_id": "ar1", "album": "Kid A", "year": 2000, "song_count": 2}],
        songs=[
            {"id": "s2", "title": "The National Anthem", "artist": "Radiohead", "artistId": "ar1",
             "album": "Kid A", "albumId": "al1", "duration": 351, "track": 2},
            {"id": "s1", "title": "Everything In Its Right Place", "artist": "Radiohead", "artistId": "ar1",
             "album": "Kid A", "albumId": "al1", "duration": 251, "track": 1},
        ],
    )


def album_songs(*rows):
    """The library songs of one album from (title, track number, seconds) rows."""
    data = build_owned_data(
        generation=1, built_at=0,
        artists=[{"id": "ar1", "name": "Radiohead", "album_count": 1}],
        albums=[{"id": "al1", "artist": "Radiohead", "artist_id": "ar1", "album": "Kid A", "year": 2000, "song_count": len(rows)}],
        songs=[{"id": f"s{n}", "title": title, "artist": "Radiohead", "artistId": "ar1", "album": "Kid A",
                "albumId": "al1", "duration": seconds, "track": n} for title, n, seconds in rows],
    )
    return data.songs


def run(network, data=None, album=None, **kwargs):
    values = dict(artist="Radiohead", artist_key="radiohead", name="Kid A", year=2000, release_group_mbid="rg1")
    values.update(kwargs)
    return {s["section"]: s for s in album_sections(network, data, album=album, **values)}


class OwnedAlbumTests(unittest.TestCase):
    def test_find_album_by_keys(self):
        data = owned()
        self.assertEqual(find_album(data, "radiohead", "kid a", None)["id"], "al1")
        self.assertIsNone(find_album(data, "radiohead", "ok computer", None))

    def test_an_album_id_wins_over_a_mismatched_artist_key(self):
        self.assertEqual(find_album(owned(), "various artists", "kid a", "al1")["id"], "al1")

    def test_tracks_come_from_the_index_in_track_order(self):
        tracks = owned_tracks(owned(), "al1")
        self.assertEqual([t["title"] for t in tracks], ["Everything In Its Right Place", "The National Anthem"])
        self.assertEqual(tracks[0]["duration_seconds"], 251)

    def test_compilation_skips_artist_enrichment_and_keeps_library_genre(self):
        data = owned()
        album = {**data.albums[0], "artist": "Various Artists"}
        with (
            patch("discovery.search.album_page.similar_items") as similar,
            patch("discovery.search.album_page.similar_albums") as similar_albums,
            patch("discovery.search.album_page.tag_items") as tags,
        ):
            for genre in (None, "Jazz"):
                sections = run(make_network(), data, album={**album, "genre": genre})
                for section in ("genre", "similar_artists", "similar_albums"):
                    self.assertTrue(sections[section]["available"])
                    self.assertTrue(sections[section]["complete"])
                self.assertEqual(sections["genre"]["genre"], genre.lower() if genre else None)
                self.assertEqual(sections["similar_artists"]["items"], [])
                self.assertEqual(sections["similar_albums"]["items"], [])
            similar.assert_not_called()
            similar_albums.assert_not_called()
            tags.assert_not_called()

    def test_track_artists_survive_provider_matching_and_library_extras(self):
        data = owned()
        provider = [
            track(1, "Everything In Its Right Place"),
            {**track(3, "Bonus Track"), "artist": "Provider Artist"},
        ]
        self.assertEqual([song["artist"] for song in owned_tracks(data, "al1")], ["Radiohead", "Radiohead"])
        marked = mark_owned_tracks(provider, list(data.songs))
        self.assertEqual([(item["artist"], item["owned"]) for item in marked], [
            ("Radiohead", True), ("Provider Artist", False), ("Radiohead", True),
        ])
        provider[0]["artist"] = "Guest Artist"
        placeholder = {**data.songs[1], "artist": "Various Artists"}
        self.assertEqual(mark_owned_tracks(provider, [placeholder])[0]["artist"], "Guest Artist")

    def test_owned_album_page_needs_no_tracklist_provider(self):
        data = owned()
        sections = run(make_network(), data, album=find_album(data, "radiohead", "kid a", None))
        self.assertTrue(sections["album"]["album"]["owned"])
        self.assertTrue(sections["album"]["album"]["artwork_url"].endswith("al1"))
        self.assertEqual(len(sections["tracks"]["items"]), 2)
        self.assertEqual((sections["album"]["album"]["library_position"], sections["album"]["album"]["library_total"]), (1, 1))

    def test_an_album_not_owned_has_no_library_position(self):
        album = run(make_network())["album"]["album"]
        self.assertIsNone(album["library_position"])
        self.assertIsNone(album["library_total"])


class TrackOwnershipTests(unittest.TestCase):
    def test_provider_tracks_are_marked_owned_by_title(self):
        data = owned()
        provider = [track(1, "Everything In Its Right Place"), track(2, "Kid A"), track(3, "The National Anthem")]
        marked = mark_owned_tracks(provider, [s for s in data.songs if s["album_id"] == "al1"])
        self.assertEqual([(t["title"], t["owned"]) for t in marked],
                         [("Everything In Its Right Place", True), ("Kid A", False), ("The National Anthem", True)])

    def test_a_renamed_track_in_the_same_place_and_length_is_owned(self):
        data = owned()
        provider = [track(1, "Everything In Its Right Place - Remastered", 252), track(2, "The National Anthem", 351)]
        marked = mark_owned_tracks(provider, [s for s in data.songs if s["album_id"] == "al1"])
        self.assertEqual([t["owned"] for t in marked], [True, True])

    def test_a_different_track_with_the_same_number_but_another_length_is_not_owned(self):
        data = owned()
        marked = mark_owned_tracks([track(1, "Something Else", 100)], [s for s in data.songs if s["album_id"] == "al1"])
        self.assertFalse(marked[0]["owned"])

    def test_a_song_with_a_near_identical_title_in_the_same_place_is_owned_even_when_the_length_differs(self):
        songs = album_songs(("Excerpt From the Blues", 4, 175), ("You'd Be So Easy to Love", 5, 192))
        provider = [track(4, "Excerpts From The Blues", 181), track(5, "Easy To Love", 198)]
        marked = mark_owned_tracks(provider, songs)
        self.assertEqual([(t["title"], t["owned"]) for t in marked],
                         [("Excerpts From The Blues", True), ("Easy To Love", True)])

    def test_alike_titles_in_another_place_stay_unowned_and_the_song_is_appended(self):
        songs = album_songs(("You'd Be So Easy to Love", 9, 198))
        marked = mark_owned_tracks([track(5, "Easy To Love", 100)], songs)
        self.assertEqual([(t["title"], t["owned"]) for t in marked], [("Easy To Love", False), ("You'd Be So Easy to Love", True)])

    def test_library_songs_the_provider_does_not_list_are_appended_as_owned(self):
        data = owned()
        marked = mark_owned_tracks([track(1, "Everything In Its Right Place")], [s for s in data.songs if s["album_id"] == "al1"])
        self.assertEqual([(t["title"], t["owned"]) for t in marked],
                         [("Everything In Its Right Place", True), ("The National Anthem", True)])

    def test_an_owned_album_marks_provider_tracks_and_an_unowned_album_marks_none(self):
        network = make_network(deezer_tracks=lambda a, b: [track(1, "Everything In Its Right Place"), track(2, "Kid A")])
        data = owned()
        items = run(network, data, album=find_album(data, "radiohead", "kid a", None))["tracks"]["items"]
        self.assertEqual([t["owned"] for t in items[:2]], [True, False])
        items = run(make_network(deezer_tracks=lambda a, b: [track(1, "x")]))["tracks"]["items"]
        self.assertEqual([t["owned"] for t in items], [False])

    def test_an_owned_album_falls_back_to_the_library_tracklist_when_no_provider_answers(self):
        def broken(artist, album):
            raise RuntimeError("down")
        data = owned()
        items = run(make_network(deezer_tracks=broken), data, album=find_album(data, "radiohead", "kid a", None))["tracks"]["items"]
        self.assertEqual([(t["title"], t["owned"]) for t in items],
                         [("Everything In Its Right Place", True), ("The National Anthem", True)])

    def test_mismatched_provider_tracklist_falls_back_to_musicbrainz_and_updates_cache(self):
        data = owned()
        bogus_deezer = [track(1, "Unrelated Bootleg Track 1", 779), track(2, "Unrelated Bootleg Track 2", 324)]
        mb_tracks = [track(1, "Everything In Its Right Place", 251), track(2, "Kid A", 284), track(3, "The National Anthem", 351)]
        network = make_network(
            deezer_tracks=lambda a, b: bogus_deezer,
            musicbrainz=FakeMusicBrainz(tracks=mb_tracks, delay=0.05),
        )
        items = run(
            network, data,
            album=find_album(data, "radiohead", "kid a", None),
            release_group_mbid="rg-kida",
        )["tracks"]["items"]
        self.assertEqual(
            [(t["title"], t["owned"]) for t in items],
            [("Everything In Its Right Place", True), ("Kid A", False), ("The National Anthem", True)],
        )
        from discovery.search.cache import provider_cache_key
        cached = network.cache_read(provider_cache_key("tracks", 0, "radiohead/kid a", "tracks"))
        self.assertEqual(cached["results"], mb_tracks)

    def test_mismatched_provider_tracklist_falls_back_to_library_when_musicbrainz_also_mismatches(self):
        data = owned()
        bogus = [track(1, "Unrelated Bootleg Track 1", 779), track(2, "Unrelated Bootleg Track 2", 324)]
        network = make_network(
            deezer_tracks=lambda a, b: bogus,
            musicbrainz=FakeMusicBrainz(tracks=bogus, delay=0.05),
        )
        items = run(
            network, data,
            album=find_album(data, "radiohead", "kid a", None),
            release_group_mbid="rg-kida",
        )["tracks"]["items"]
        self.assertEqual(
            [(t["title"], t["owned"]) for t in items],
            [("Everything In Its Right Place", True), ("The National Anthem", True)],
        )


class EarlyLibraryTracksTests(unittest.TestCase):
    """An owned album's library tracklist goes out first (permanent, docs/plans/efficiency.md K3 "K3 part 2 measured")."""

    def stream(self, network, identity=None):
        data = owned()
        return list(album_sections(network, data, album=find_album(data, "radiohead", "kid a", None),
                                   artist="Radiohead", artist_key="radiohead", name="Kid A", year=2000,
                                   release_group_mbid="rg1", edition_identity=identity))

    def test_only_confirmed_complete_editions_skip_the_track_race(self):
        for identity, races in [({"status": "confirmed", "complete": True}, 0),
                                ({"status": "confirmed", "complete": False}, 1),
                                ({"status": "confirmed"}, 1),
                                ({"status": "ambiguous", "complete": True}, 1)]:
            with self.subTest(identity=identity), patch("discovery.search.album_page.race_tracks") as race:
                race.return_value = [track(1, "Everything In Its Right Place"), track(2, "Bonus")]
                sections = self.stream(make_network(), identity)
                self.assertEqual(race.call_count, races)
                tracks = [s["items"] for s in sections if s["section"] == "tracks"]
                self.assertEqual(len(tracks), 1 + races)
                self.assertEqual("Bonus" in [t["title"] for t in tracks[-1]], bool(races))

    def test_the_library_tracklist_comes_before_the_provider_and_the_provider_replaces_it(self):
        sections = self.stream(make_network(deezer_tracks=lambda a, b: [track(1, "Everything In Its Right Place"), track(2, "Kid A")]))
        tracks = [s for s in sections if s["section"] == "tracks"]
        self.assertEqual(len(tracks), 2)
        self.assertEqual([t["title"] for t in tracks[0]["items"]], ["Everything In Its Right Place", "The National Anthem"])
        self.assertLess(sections.index(tracks[0]), [s["section"] for s in sections].index("similar_artists"))
        self.assertIn("Kid A", [t["title"] for t in tracks[-1]["items"]])

    def test_a_late_provider_does_not_blank_the_library_tracklist(self):
        network = make_network(deezer_tracks=lambda a, b: time.sleep(1) or [track(1, "x")], deadline_seconds=0.2)
        tracks = [s for s in self.stream(network) if s["section"] == "tracks"]
        # Every tracks section sent (the early one, and the library fallback if the race gave up in time) lists the library's songs.
        self.assertTrue(all(t["available"] and len(t["items"]) == 2 for t in tracks))

    def test_an_unowned_album_sends_one_tracklist(self):
        sections = list(album_sections(make_network(deezer_tracks=lambda a, b: [track(1, "x")]), None, album=None,
                                       artist="Radiohead", artist_key="radiohead", name="Kid A", year=2000, release_group_mbid="rg1"))
        self.assertEqual(len([s for s in sections if s["section"] == "tracks"]), 1)


class GenreTests(unittest.TestCase):
    def test_the_library_genre_is_emitted_at_once_without_a_lookup(self):
        data = build_owned_data(
            generation=1, built_at=0,
            artists=[{"id": "ar1", "name": "Radiohead", "album_count": 1}],
            albums=[{"id": "al1", "artist": "Radiohead", "artist_id": "ar1", "album": "Kid A", "year": 2000, "song_count": 0, "genre": "Electronic"}],
            songs=[],
        )
        sections = run(make_network(deezer_tracks=lambda a, b: [track(1, "x")]), data, album=find_album(data, "radiohead", "kid a", None))
        self.assertEqual(sections["genre"]["genre"], "electronic")

    def test_without_a_library_genre_the_first_artist_tag_is_used(self):
        mb = FakeMusicBrainz()
        mb.artists = lambda query, *, remaining, cancelled: [artist_candidate("musicbrainz", "Portishead", "mb-p")]
        mb.artist_tags = lambda mbid, *, remaining, cancelled: [{"name": "trip hop"}]
        network = make_network(musicbrainz=mb, deezer_tracks=lambda a, b: [track(1, "x")])
        section = run(network, artist="Portishead", artist_key="portishead", name="Dummy")["genre"]
        self.assertEqual((section["available"], section["genre"]), (True, "trip hop"))

    def test_no_known_genre_is_a_valid_empty_answer(self):
        section = run(make_network(deezer_tracks=lambda a, b: [track(1, "x")]), artist="Nobody", artist_key="nobody", name="Nothing")["genre"]
        self.assertTrue(section["available"])
        self.assertIsNone(section["genre"])


class YearTests(unittest.TestCase):
    def test_a_known_year_is_emitted_at_once_without_a_lookup(self):
        def never(artist, album):
            raise AssertionError("no lookup needed")

        sections = run(make_network(album_year=never, deezer_tracks=lambda a, b: [track(1, "x")]))
        self.assertEqual(sections["year"]["year"], 2000)

    def test_a_missing_year_is_looked_up(self):
        network = make_network(album_year=lambda artist, album: 1994, deezer_tracks=lambda a, b: [track(1, "x")])
        self.assertEqual(run(network, year=None)["year"]["year"], 1994)

    def test_a_failed_lookup_leaves_the_year_empty(self):
        def broken(artist, album):
            raise RuntimeError("down")

        network = make_network(album_year=broken, deezer_tracks=lambda a, b: [track(1, "x")])
        section = run(network, year=None)["year"]
        self.assertIsNone(section["year"])
        self.assertEqual(section["reason"], "source_failed")


class DescriptionTests(unittest.TestCase):
    def test_description_comes_from_the_network_lookup(self):
        found = {"paragraphs": ["One.", "Two."], "source": "Apple Music", "url": "https://music.apple.com/x"}
        network = make_network(album_description=lambda artist, album: found, deezer_tracks=lambda a, b: [track(1, "x")])
        self.assertEqual(run(network)["description"]["description"], found)

    def test_no_notes_is_a_valid_empty_description(self):
        network = make_network(deezer_tracks=lambda a, b: [track(1, "x")])
        section = run(network)["description"]
        self.assertTrue(section["available"])
        self.assertEqual(section["description"]["paragraphs"], [])


class TracklistRaceTests(unittest.TestCase):
    def test_known_owned_count_beats_a_fast_partial_tracklist(self):
        expected = [track(1, "One"), track(2, "Two")]
        network = make_network(musicbrainz=FakeMusicBrainz(expected, delay=0.03),
                               deezer_tracks=lambda *_: [track(1, "Partial")])
        result = race_tracks(network, "A", "B", "rg", remaining=lambda: 1, cancelled=threading.Event(),
                             expected_count=2)
        self.assertEqual(result, expected)

    def test_fastest_non_empty_source_wins_and_is_cached(self):
        network = make_network(
            musicbrainz=FakeMusicBrainz([track(1, "Slow")], delay=0.5),
            deezer_tracks=lambda artist, album: [track(1, "Fast")],
        )
        sections = run(network)
        self.assertEqual([t["title"] for t in sections["tracks"]["items"]], ["Fast"])
        self.assertTrue(network.store.data)

    def test_empty_answers_are_skipped(self):
        network = make_network(
            deezer_tracks=lambda artist, album: [],
            musicbrainz=FakeMusicBrainz([track(1, "From MusicBrainz")], delay=0.1),
        )
        self.assertEqual(run(network)["tracks"]["items"][0]["title"], "From MusicBrainz")

    def test_all_sources_failing_is_source_failed(self):
        def broken(artist, album):
            raise RuntimeError("down")

        sections = run(make_network(deezer_tracks=broken), release_group_mbid=None)
        self.assertEqual(sections["tracks"]["reason"], "source_failed")
        self.assertFalse(sections["tracks"]["available"])

    def test_catalog_miss_does_not_hide_a_temporary_musicbrainz_failure(self):
        def unavailable(*args, **kwargs):
            raise RuntimeError("unavailable")

        mb = FakeMusicBrainz([track(1, "Opening")])
        network = make_network(musicbrainz=mb, deezer_tracks=lambda *_: [])
        with patch.object(mb, "release_group_tracks", unavailable):
            result = run(network)["tracks"]
            self.assertFalse(result["complete"])
            self.assertEqual(result["reason"], "source_failed")
        self.assertEqual(run(network)["tracks"]["items"][0]["title"], "Opening")

    def test_nothing_found_is_a_valid_empty_list(self):
        sections = run(make_network(deezer_tracks=lambda artist, album: []), release_group_mbid=None)
        self.assertTrue(sections["tracks"]["available"])
        self.assertEqual(sections["tracks"]["items"], [])

    def test_unowned_album_without_mbid_resolves_musicbrainz_tracks_by_name(self):
        mb = FakeMusicBrainz([track(1, "From MusicBrainz")])
        mb.release_groups_named = lambda artist, album, *, remaining, cancelled: [
            {"id": "rg-other", "title": "Other", "artist-credit": [{"name": "Radiohead"}]},
            {"id": "rg-match", "title": "Kid A", "artist-credit": [{"name": "Radiohead"}]},
        ]
        seen = []
        original = mb.release_group_tracks
        mb.release_group_tracks = lambda mbid, *, remaining, cancelled: (
            seen.append(mbid) or original(mbid, remaining=remaining, cancelled=cancelled)
        )
        network = make_network(deezer_tracks=lambda artist, album: [], musicbrainz=mb)
        sections = run(network, release_group_mbid=None)
        self.assertEqual([t["title"] for t in sections["tracks"]["items"]], ["From MusicBrainz"])
        self.assertEqual(seen, ["rg-match"])

    def test_alternate_credit_resolves_tracks_and_artists_on_repeat_visits(self):
        mb = FakeMusicBrainz([track(1, "Toulo"), track(2, "Dou Coula")])
        group = {"id": "rg-selam", "title": "Visions of Selam", "artist-credit": [
            {"name": "Arat Kilo", "joinphrase": ", "},
            {"name": "Mamani Keïta", "joinphrase": " & ", "artist": {"aliases": [{"name": "Assitan Mama Keita"}]}},
            {"name": "Mike Ladd"},
        ]}
        mb.release_groups_named = lambda *args, **kwargs: [group]
        network = make_network(musicbrainz=mb, deezer_tracks=lambda *_: [])
        for _ in range(2):
            sections = run(network, release_group_mbid=None, artist="Arat Kilo, Assitan Keïta*, Mike Ladd",
                           name="Visions Of Selam", year=2018)
            self.assertEqual(sections["album"]["album"]["release_group_mbid"], "rg-selam")
            self.assertEqual([t["title"] for t in sections["tracks"]["items"]], ["Toulo", "Dou Coula"])
            self.assertEqual([a["name"] for a in sections["album_artists"]["items"]],
                             ["Arat Kilo", "Mamani Keïta", "Mike Ladd"])
            mb.release_groups_named = None

    def test_unowned_album_without_mbid_ignores_non_matching_musicbrainz_groups(self):
        mb = FakeMusicBrainz([track(1, "Wrong Album")])
        mb.release_groups_named = lambda artist, album, *, remaining, cancelled: [
            {"id": "rg-other", "title": "Amnesiac", "artist-credit": [{"name": "Radiohead"}]},
        ]
        network = make_network(deezer_tracks=lambda artist, album: [], musicbrainz=mb)
        sections = run(network, release_group_mbid=None)
        self.assertTrue(sections["tracks"]["available"])
        self.assertEqual(sections["tracks"]["items"], [])


class SimilarTests(unittest.TestCase):
    def test_similar_albums_take_one_album_per_similar_artist(self):
        mb = FakeMusicBrainz(
            artists=[artist_candidate("musicbrainz", "Portishead", "mb-p")],
            albums=[album_candidate("musicbrainz", "Dummy", "Portishead", 1994, "rg-p")],
        )
        network = make_network(
            musicbrainz=mb,
            deezer=FakeDeezer(related=[{"name": "Portishead", "mbid": None, "match": None}]),
            deezer_tracks=lambda a, b: [track(1, "x")],
        )
        sections = run(network)
        self.assertEqual([i["name"] for i in sections["similar_artists"]["items"]], ["Portishead"])
        albums = sections["similar_albums"]["items"]
        self.assertEqual(albums[0]["artist"], "Portishead")
        self.assertEqual(albums[0]["key"], "portishead/dummy")
        self.assertFalse(albums[0]["owned"])

    def test_similar_albums_are_empty_when_no_similar_artists_found(self):
        sections = run(make_network(deezer_tracks=lambda a, b: [track(1, "x")]))
        self.assertTrue(sections["similar_albums"]["available"])
        self.assertEqual(sections["similar_albums"]["items"], [])

    def test_compound_credit_falls_back_to_primary_artist_for_similar_sections(self):
        class CompoundDeezer(FakeDeezer):
            def __init__(self):
                super().__init__()
                self.seen = []

            def similar(self, artist_name, *, remaining, cancelled):
                self.seen.append(artist_name)
                if artist_name == "Orlando Julius":
                    return [{"name": "Fela Kuti", "mbid": None, "match": None}]
                return []

        dz = CompoundDeezer()
        mb = FakeMusicBrainz(
            artists=[artist_candidate("musicbrainz", "Fela Kuti", "mb-fk")],
            albums=[album_candidate("musicbrainz", "Zombie", "Fela Kuti", 1976, "rg-fk")],
        )
        data = build_owned_data(
            generation=1, built_at=0,
            artists=[
                {"id": "ar-oj", "name": "Orlando Julius", "album_count": 1},
                {"id": "ar-comp", "name": "Orlando Julius with The Heliocentrics", "album_count": 1},
            ],
            albums=[{
                "id": "al-ja", "artist": "Orlando Julius with The Heliocentrics", "artist_id": "ar-comp",
                "album": "Jaiyede Afro", "year": 2014, "song_count": 0,
            }],
            songs=[],
        )
        network = make_network(musicbrainz=mb, deezer=dz, deezer_tracks=lambda a, b: [track(1, "x")])
        album = find_album(data, "orlando julius with the heliocentrics", "jaiyede afro", None)
        sections = run(
            network, data, album=album,
            artist="Orlando Julius with The Heliocentrics",
            artist_key="orlando julius with the heliocentrics",
            name="Jaiyede Afro", year=2014,
        )
        self.assertEqual([i["name"] for i in sections["similar_artists"]["items"]], ["Fela Kuti"])
        self.assertEqual([i["name"] for i in sections["similar_albums"]["items"]], ["Zombie"])
        self.assertEqual(dz.seen, ["Orlando Julius with The Heliocentrics", "Orlando Julius"])

    def test_compound_credit_does_not_fall_back_when_full_credit_matches(self):
        class DuoDeezer(FakeDeezer):
            def __init__(self):
                super().__init__(related=[{"name": "Nick Drake", "mbid": None, "match": None}])
                self.seen = []

            def similar(self, artist_name, *, remaining, cancelled):
                self.seen.append(artist_name)
                return super().similar(artist_name, remaining=remaining, cancelled=cancelled)

        dz = DuoDeezer()
        network = make_network(deezer=dz, deezer_tracks=lambda a, b: [track(1, "x")])
        sections = run(
            network, artist="Simon & Garfunkel", artist_key="simon garfunkel",
            name="Bookends", year=1968,
        )
        self.assertEqual([i["name"] for i in sections["similar_artists"]["items"]], ["Nick Drake"])
        self.assertEqual(dz.seen, ["Simon & Garfunkel"])


if __name__ == "__main__":
    unittest.main()
