"""Tests for Missing Essentials on artist pages (LB-30)."""

from __future__ import annotations

import threading
import unittest

import httpx

from discovery.missing_essentials import (
    MISSING_ESSENTIALS_LIMIT,
    missing_essentials,
    select_missing_essentials,
)
from discovery.search.artist_page import artist_page, drain_deferred, json_sections
from discovery.search.artist_sections import ArtistNetwork
from discovery.search.index import STATE_FRESH, IndexView, build_owned_data
from discovery.search.limiter import SourceLimiter
from discovery.search.network import artist_network
from discovery.search.top_songs import with_missing_essentials
from integrations.listenbrainz.artist_radio import top_recordings


def mbid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def lb_row(
    n: int,
    title: str,
    *,
    artist: str | None = "Portishead",
    album: str | None = "Dummy",
    duration_ms: int | None = 240_000,
    listen_count: int | None = 500,
    release_mbid: str | None = None,
) -> dict:
    return {
        "recording_mbid": mbid(n),
        "title": title,
        "artist": artist,
        "album": album,
        "duration_ms": duration_ms,
        "listen_count": listen_count,
        "release_mbid": release_mbid,
    }


def owned_library(songs=(), *, artist_mbid=None):
    return build_owned_data(
        generation=1,
        built_at=100.0,
        artists=[{"id": "ar1", "name": "Portishead", "album_count": 1}],
        albums=[{
            "id": "al1", "artist": "Portishead", "artist_id": "ar1",
            "album": "Dummy", "year": 1994, "song_count": len(songs),
        }],
        songs=list(songs),
        identities={"artist:ar1": {"mbid": artist_mbid or mbid(900)}},
    )


class Store:
    def __init__(self):
        self.data = {}

    def read(self, key):
        return self.data.get(key)

    def write(self, key, payload):
        self.data[key] = payload


class SelectMissingEssentialsTests(unittest.TestCase):
    def test_excludes_owned_by_mbid_and_corroborated_tags_and_preserves_order(self):
        owned = owned_library([
            {
                "id": "s1", "title": "Glory Box", "artist": "Portishead", "artistId": "ar1",
                "album": "Dummy", "albumId": "al1", "duration": 306, "musicBrainzId": mbid(1),
            },
            {
                "id": "s2", "title": "Sour Times", "artist": "Portishead", "artistId": "ar1",
                "album": "Dummy", "albumId": "al1", "duration": 251,
            },
        ])
        rows = [
            lb_row(1, "Glory Box", duration_ms=306_000, listen_count=1000),
            lb_row(2, "Roads", album="Dummy", duration_ms=303_000, listen_count=900, release_mbid=mbid(50)),
            lb_row(3, "Sour Times", album="Dummy", duration_ms=251_000, listen_count=800),
            lb_row(4, "Wandering Star", album=None, duration_ms=291_000, listen_count=700),
        ]

        items = select_missing_essentials(rows, owned, artist_name="Portishead")
        self.assertEqual([item["title"] for item in items], ["Roads", "Wandering Star"])
        self.assertEqual([item["rank"] for item in items], [1, 2])
        self.assertEqual([item["popularity_rank"] for item in items], [2, 4])
        self.assertEqual(items[0], {
            "rank": 1,
            "popularity_rank": 2,
            "title": "Roads",
            "artist": "Portishead",
            "album": "Dummy",
            "recording_mbid": mbid(2),
            "release_mbid": mbid(50),
            "duration_ms": 303_000,
            "listen_count": 900,
            "source": "listenbrainz",
            "owned": False,
            "download_eligible": True,
            "download_reason": None,
        })
        self.assertIs(items[1]["download_eligible"], False)
        self.assertEqual(items[1]["download_reason"], "missing_album")

    def test_excludes_ambiguous_matches_and_owned_title_duplicates(self):
        owned = owned_library([
            {
                "id": "s1", "title": "Glory Box", "artist": "Portishead", "artistId": "ar1",
                "album": "Dummy", "albumId": "al1", "duration": 306, "musicBrainzId": mbid(1),
            },
            # Untagged song on a different album triggers ambiguous state in match_recordings.
            {
                "id": "s2", "title": "Mysterons", "artist": "Portishead", "artistId": "ar1",
                "album": "Roseland NYC Live", "albumId": "al2", "duration": 310,
            },
        ])
        rows = [
            lb_row(1, "Glory Box", album="Dummy", listen_count=1000),
            # Different recording MBID for the already-owned song should not leak in.
            lb_row(2, "Glory Box", album="Best Of", listen_count=900),
            # Ambiguous match against owned live album should not be surfaced as missing.
            lb_row(3, "Mysterons", album="Dummy", duration_ms=302_000, listen_count=850),
            # Duplicate unowned title keeps only the highest-ranked version.
            lb_row(4, "Numb", album="Dummy", listen_count=800),
            lb_row(5, "numb!", album="Dummy (Deluxe)", listen_count=500),
        ]

        items = select_missing_essentials(rows, owned, artist_name="Portishead")
        self.assertEqual([(item["title"], item["album"]) for item in items], [("Numb", "Dummy")])

    def test_respects_limit_and_handles_v1_cached_rows_without_listen_count(self):
        owned = owned_library([])
        rows = [
            {"recording_mbid": mbid(i), "title": f"Track {i}", "artist": None, "album": "Album", "duration_ms": 200_000}
            for i in range(1, 20)
        ]
        items = select_missing_essentials(rows, owned, artist_name="Portishead")
        self.assertEqual(len(items), MISSING_ESSENTIALS_LIMIT)
        self.assertEqual(items[0]["artist"], "Portishead")
        self.assertIsNone(items[0]["listen_count"])
        self.assertIsNone(items[0]["release_mbid"])
        self.assertTrue(items[0]["download_eligible"])

    def test_fully_owned_artist_returns_empty_list(self):
        owned = owned_library([
            {
                "id": "s1", "title": "Glory Box", "artist": "Portishead", "artistId": "ar1",
                "album": "Dummy", "albumId": "al1", "duration": 306, "musicBrainzId": mbid(1),
            },
        ])
        items = select_missing_essentials([lb_row(1, "Glory Box")], owned, artist_name="Portishead")
        self.assertEqual(items, [])


class MissingEssentialsSectionTests(unittest.TestCase):
    def _network(self, fetcher):
        store = Store()
        return ArtistNetwork(
            musicbrainz=None,
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: None,
            cache_read=store.read,
            cache_write=store.write,
            top_recordings=fetcher,
        )

    def test_unconfigured_fetcher_and_missing_mbid_report_source_disabled(self):
        owned = owned_library([])
        no_fetcher = missing_essentials(
            self._network(None), "Portishead", owned,
            mbid=mbid(900), remaining=lambda: 5.0, cancelled=threading.Event(),
        )
        self.assertEqual((no_fetcher["available"], no_fetcher["reason"], no_fetcher["items"]),
                         (False, "source_disabled", []))

        no_mbid = missing_essentials(
            self._network(lambda *a, **k: []), "Portishead", owned,
            mbid=None, remaining=lambda: 5.0, cancelled=threading.Event(),
        )
        self.assertEqual((no_mbid["available"], no_mbid["reason"]), (False, "source_disabled"))

    def test_missing_owned_data_reports_index_unavailable(self):
        section = missing_essentials(
            self._network(lambda *a, **k: [lb_row(1, "Roads")]), "Portishead", None,
            mbid=mbid(900), remaining=lambda: 5.0, cancelled=threading.Event(),
        )
        self.assertEqual((section["available"], section["reason"], section["items"]),
                         (False, "index_unavailable", []))

    def test_provider_failure_and_deadline_states(self):
        owned = owned_library([])
        failed = missing_essentials(
            self._network(lambda *a, **k: None), "Portishead", owned,
            mbid=mbid(900), remaining=lambda: 5.0, cancelled=threading.Event(),
        )
        self.assertEqual((failed["available"], failed["reason"]), (False, "source_failed"))

        expired = missing_essentials(
            self._network(lambda *a, **k: None), "Portishead", owned,
            mbid=mbid(900), remaining=lambda: 0.0, cancelled=threading.Event(),
        )
        self.assertEqual((expired["available"], expired["reason"]), (False, "deadline"))

    def test_reuses_artist_radio_thirty_day_cache_without_extra_http_call(self):
        store = Store()
        limiter = SourceLimiter({"listenbrainz": 0.0})
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return httpx.Response(
                200,
                json=[
                    {
                        "recording_mbid": mbid(1), "recording_name": "Glory Box",
                        "artist_name": "Portishead", "release_name": "Dummy",
                        "release_mbid": mbid(51), "length": 306_000, "total_listen_count": 1000,
                    },
                    {
                        "recording_mbid": mbid(2), "recording_name": "Roads",
                        "artist_name": "Portishead", "release_name": "Dummy",
                        "release_mbid": mbid(51), "length": 303_000, "total_listen_count": 900,
                    },
                ],
                request=httpx.Request("GET", url),
            )

        # Populate the shared 30-day cache via LB-17's top_recordings helper first.
        cached_rows = top_recordings(
            mbid(900),
            read=store.read,
            write=store.write,
            headers={"User-Agent": "test"},
            limiter=limiter,
            remaining=lambda: 5.0,
            get=fake_get,
        )
        self.assertEqual(len(cached_rows), 2)
        self.assertEqual(len(calls), 1)

        # Artist page network reuses the exact same cache key with zero new HTTP requests.
        net = artist_network(
            cache_read=store.read,
            cache_write=store.write,
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: None,
            http_get=lambda *a, **k: self.fail("should have reused 30-day cache"),
            limiter=limiter,
        )
        owned = owned_library([
            {
                "id": "s1", "title": "Glory Box", "artist": "Portishead", "artistId": "ar1",
                "album": "Dummy", "albumId": "al1", "duration": 306, "musicBrainzId": mbid(1),
            },
        ])
        section = missing_essentials(
            net, "Portishead", owned, mbid=mbid(900), remaining=lambda: 5.0, cancelled=threading.Event(),
        )
        self.assertTrue(section["available"] and section["complete"])
        self.assertEqual([item["title"] for item in section["items"]], ["Roads"])
        self.assertTrue(section["items"][0]["download_eligible"])
        self.assertEqual(section["items"][0]["listen_count"], 900)
        self.assertEqual(len(calls), 1)

    def test_artist_page_json_and_stream_expose_missing_essentials(self):
        owned = owned_library([
            {
                "id": "s1", "title": "Glory Box", "artist": "Portishead", "artistId": "ar1",
                "album": "Dummy", "albumId": "al1", "duration": 306, "musicBrainzId": mbid(1),
            },
        ])
        view = IndexView(STATE_FRESH, owned, None)

        class StubMB:
            def artists(self, *a, **k):
                return []

            def artist_albums(self, *a, **k):
                return []

            def artist_tags(self, *a, **k):
                return []

        class StubListenBrainz:
            def top_recordings(self, *args, **kwargs):
                return [
                    {"name": "Glory Box", "album": "Dummy", "listen_count": 900, "recording_mbid": mbid(1)},
                    {"name": "Roads", "album": None, "listen_count": 800, "recording_mbid": mbid(2)},
                ]

        store = Store()
        net = ArtistNetwork(
            musicbrainz=StubMB(),
            listenbrainz=StubListenBrainz(),
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: None,
            cache_read=store.read,
            cache_write=store.write,
            top_recordings=lambda m, **k: [
                lb_row(1, "Glory Box"),
                lb_row(2, "Roads", album="Dummy"),
                lb_row(3, "It Could Be Sweet", album=None),
            ],
        )

        page = artist_page(view, "portishead", "ar1", network=net)
        self.assertTrue(page.capabilities["sections"]["missing_essentials"]["available"])
        sections = json_sections(page)
        items = sections["missing_essentials"]["items"]
        self.assertEqual([(i["title"], i["download_eligible"]) for i in items], [
            ("Roads", True),
            ("It Could Be Sweet", False),
        ])
        top = sections["top_songs"]["items"]
        self.assertEqual([(i["rank"], i["name"], i["owned"]) for i in top], [
            (1, "Glory Box", True), (2, "Roads", False), (3, "It Could Be Sweet", False),
        ])
        self.assertEqual((top[1]["album"], top[1]["artist"], top[1]["download_eligible"]), ("Dummy", "Portishead", True))
        self.assertFalse(top[2]["download_eligible"])

        streamed_page = artist_page(view, "portishead", "ar1", network=net, defer_network=True)
        events = list(drain_deferred(streamed_page, view))
        emitted = {sec["section"]: sec for sec in events}
        self.assertIn("missing_essentials", emitted)
        self.assertEqual([i["title"] for i in emitted["missing_essentials"]["items"]], ["Roads", "It Could Be Sweet"])
        self.assertEqual([sec["items"] for sec in events if sec["section"] == "top_songs"], [top])

    def test_missing_essentials_can_supply_top_tracks_when_the_legacy_source_is_disabled(self):
        legacy = {"section": "top_songs", "available": False, "reason": "source_disabled", "items": []}
        items = select_missing_essentials([lb_row(2, "Roads")], owned_library(), artist_name="Portishead")
        missing = {"section": "missing_essentials", "available": True, "complete": True, "reason": None, "items": items}
        top = with_missing_essentials(legacy, missing)
        self.assertTrue(top["available"] and top["complete"])
        self.assertEqual([(i["name"], i["rank"]) for i in top["items"]], [("Roads", 1)])
        self.assertEqual(with_missing_essentials(legacy, {**missing, "available": False}), legacy)


class TestEssentialAlbums(unittest.TestCase):
    def _album(self, idx: int, *, owned: bool = False) -> dict:
        entry = {"id": f"al{idx}", "key": f"artist/album-{idx}", "name": f"Album {idx}", "year": 2000 + idx} if owned else None
        return {
            "name": f"Album {idx}",
            "year": 2000 + idx,
            "release_group_mbid": mbid(idx),
            "sources": ["musicbrainz"],
            "owned_entry": entry,
        }

    def test_marks_top_five_owned_and_missing_above_floor_and_orders_first(self):
        from discovery.search.artist_sections import _shape_items, unowned_only

        albums = [self._album(i, owned=(i in (1, 3))) for i in range(1, 8)]
        stats = {
            mbid(1): {"playcount": 5000, "listeners": 300},
            mbid(2): {"playcount": 4000, "listeners": 250},
            mbid(3): {"playcount": 3000, "listeners": 200},
            mbid(4): {"playcount": 2000, "listeners": 150},
            mbid(5): {"playcount": 1000, "listeners": 100},
            mbid(6): {"playcount": 500, "listeners": 50},   # 6th -> outside cutoff
            mbid(7): {"playcount": 50, "listeners": 10},    # below floor
        }
        shaped = _shape_items(albums, stats, artist="Artist", artist_key="artist")
        self.assertEqual(
            [(a["name"], a["essential"], a["owned"]) for a in shaped],
            [
                ("Album 1", True, True),
                ("Album 2", True, False),
                ("Album 3", True, True),
                ("Album 4", True, False),
                ("Album 5", True, False),
                ("Album 6", False, False),
                ("Album 7", False, False),
            ],
        )
        missing = unowned_only(shaped)
        self.assertEqual([(a["name"], a["essential"]) for a in missing[:4]], [
            ("Album 2", True), ("Album 4", True), ("Album 5", True), ("Album 6", False),
        ])

    def test_skips_essentials_when_all_five_top_albums_are_already_owned(self):
        from discovery.search.artist_sections import _shape_items

        albums = [self._album(i, owned=(i <= 5)) for i in range(1, 7)]
        stats = {mbid(i): {"playcount": 1000 * (7 - i), "listeners": 100} for i in range(1, 7)}
        shaped = _shape_items(albums, stats, artist="Artist", artist_key="artist")
        self.assertTrue(all(a["essential"] is False for a in shaped))

    def test_enforces_minimum_playcount_and_listener_floors(self):
        from discovery.search.artist_sections import _shape_items

        albums = [self._album(1, owned=False), self._album(2, owned=False), self._album(3, owned=False)]
        stats = {
            mbid(1): {"playcount": 99, "listeners": 50},    # playcount below floor
            mbid(2): {"playcount": 500, "listeners": 24},   # listeners below floor
            mbid(3): {"playcount": 100, "listeners": 25},   # meets floor
        }
        shaped = _shape_items(albums, stats, artist="Artist", artist_key="artist")
        self.assertEqual([(a["name"], a["essential"]) for a in shaped], [
            ("Album 3", True),
            ("Album 2", False),
            ("Album 1", False),
        ])


if __name__ == "__main__":
    unittest.main()
