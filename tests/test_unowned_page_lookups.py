"""Regression tests for non-owned artist and album page lookup speed and deduplication."""

from __future__ import annotations

import threading
import time
import unittest

from discovery.search.album_page import album_sections, similar_albums
from discovery.search.artist_page import artist_page
from discovery.search.artist_sections import ArtistNetwork, network_sections
from discovery.search.cache import provider_cache_key, write_cached
from discovery.search.index import IndexView, STATE_FRESH, build_owned_data
from discovery.search.merge import OwnedKeys
from discovery.search.providers import artist_candidate
from discovery.search.top_songs import top_songs


class _Store:
    def __init__(self):
        self.data = {}
        self._lock = threading.Lock()

    def read(self, key):
        with self._lock:
            return self.data.get(key)

    def write(self, key, payload):
        with self._lock:
            self.data[key] = payload


class _CountingMusicBrainz:
    def __init__(self, *, artists_delay=0.05, tags_delay=0.05, rg_mbid="rg-unowned-1"):
        self._lock = threading.Lock()
        self.artists_calls = 0
        self.tags_calls = 0
        self.albums_by_artist_calls = []
        self.artists_delay = artists_delay
        self.tags_delay = tags_delay
        self.rg_mbid = rg_mbid

    def artists(self, query, *, remaining, cancelled):
        time.sleep(self.artists_delay)
        with self._lock:
            self.artists_calls += 1
        return [artist_candidate("musicbrainz", query, "mb-artist-1")]

    def albums_by_artist(self, mbid, *, remaining, cancelled):
        with self._lock:
            self.albums_by_artist_calls.append(mbid)
        return [{
            "name": f"Album of {mbid}",
            "year": 2020,
            "release_group_mbid": f"rg-{mbid}",
            "source": "musicbrainz",
        }]

    def artist_tags(self, mbid, *, remaining, cancelled):
        time.sleep(self.tags_delay)
        with self._lock:
            self.tags_calls += 1
        return [{"name": "ambient"}, {"name": "electronic"}]

    def release_groups_named(self, artist, album, *, remaining, cancelled):
        return [{
            "id": self.rg_mbid,
            "title": album,
            "artist-credit": [{"name": artist, "joinphrase": ""}],
        }]

    def release_group_tracks(self, mbid, *, remaining, cancelled):
        return [{"track_number": 1, "title": "Opening", "duration_seconds": 210}]


class _CountingDiscogs:
    def __init__(self, delay=0.05):
        self._lock = threading.Lock()
        self.styles_calls = 0
        self.delay = delay

    def artist_styles(self, name, *, remaining, cancelled):
        time.sleep(self.delay)
        with self._lock:
            self.styles_calls += 1
        return [{"name": "dub techno"}]


class _FakeListenBrainz:
    def __init__(self, similar=()):
        self._similar = list(similar)
        self.top_recordings_calls = 0

    def similar(self, mbid, *, remaining, cancelled):
        return list(self._similar)

    def top_recordings(self, mbid, *, remaining, cancelled):
        self.top_recordings_calls += 1
        return [{"name": "Legacy Track", "listen_count": 50, "recording_mbid": "rec-legacy", "album": "Old"}]


def _empty_owned_data():
    return build_owned_data(generation=1, built_at=0, artists=[], albums=[], songs=[])


class UnownedPageLookupsTests(unittest.TestCase):
    def test_top_songs_reuses_shared_top_recordings_fetcher(self):
        lb = _FakeListenBrainz()
        shared_calls = []

        def shared_top_recordings(mbid, *, remaining, cancelled):
            shared_calls.append(mbid)
            return [
                {"title": "Shared Hit", "listen_count": 420, "recording_mbid": "rec-1", "album": "Debut"},
                {"title": "shared hit!", "listen_count": 300, "recording_mbid": "rec-2", "album": "Live"},
            ]

        network = ArtistNetwork(
            musicbrainz=None,
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: None,
            cache_read=lambda k: None,
            cache_write=lambda k, v: None,
            listenbrainz=lb,
            top_recordings=shared_top_recordings,
        )
        section = top_songs(
            network, "Unowned Artist", None, _empty_owned_data(),
            mbid="mb-1", remaining=lambda: 5.0, cancelled=threading.Event(),
        )
        self.assertEqual(shared_calls, ["mb-1"])
        self.assertEqual(lb.top_recordings_calls, 0)
        self.assertEqual([item["name"] for item in section["items"]], ["Shared Hit"])
        self.assertEqual(section["items"][0]["source"], "listenbrainz")

    def test_unowned_artist_page_deduplicates_seed_tags_and_styles(self):
        store = _Store()
        mb = _CountingMusicBrainz()
        discogs = _CountingDiscogs()
        lb = _FakeListenBrainz(similar=[])
        network = ArtistNetwork(
            musicbrainz=mb,
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: {"bio": "A bio.", "source": "apple_music"},
            cache_read=store.read,
            cache_write=store.write,
            listenbrainz=lb,
            discogs=discogs,
        )
        sections = network_sections(network, "Unknown Band", None, _empty_owned_data())
        self.assertEqual(mb.artists_calls, 1)
        self.assertEqual(mb.tags_calls, 1)
        self.assertEqual(discogs.styles_calls, 1)
        self.assertTrue(sections["tags"]["available"])
        self.assertIn("ambient", [t["name"] for t in sections["tags"]["items"]])
        self.assertIn("dub techno", [t["name"] for t in sections["tags"]["items"]])

    def test_unowned_artist_page_includes_active_years_and_influences_when_mbid_known(self):
        store = _Store()
        mb = _CountingMusicBrainz(artists_delay=0.0, tags_delay=0.0)
        network = ArtistNetwork(
            musicbrainz=mb,
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: None,
            cache_read=store.read,
            cache_write=store.write,
        )
        view = IndexView(state=STATE_FRESH, data=_empty_owned_data(), reason=None)
        page = artist_page(
            view,
            "miles davis",
            None,
            network=network,
            name="Miles Davis",
            mbid="mb-miles",
            life_span=lambda m: {"begin": "1944", "end": "1991", "ended": True} if m == "mb-miles" else None,
            influences=lambda m: {"influenced_by": [{"name": "Dizzy Gillespie"}], "influenced": []} if m == "mb-miles" else None,
        )
        self.assertEqual(page.status, "ok")
        self.assertEqual(page.sections["artist"]["artist"]["active_years"], {"begin": 1944, "end": 1991, "ended": True})
        self.assertEqual(page.sections["influences"]["influenced_by"], [{"name": "Dizzy Gillespie"}])

    def test_unowned_album_page_deduplicates_artist_lookup_and_surfaces_resolved_rg_mbid(self):
        store = _Store()
        mb = _CountingMusicBrainz(rg_mbid="rg-resolved-99")
        discogs = _CountingDiscogs()
        lb = _FakeListenBrainz(similar=[])
        network = ArtistNetwork(
            musicbrainz=mb,
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: None,
            cache_read=store.read,
            cache_write=store.write,
            listenbrainz=lb,
            discogs=discogs,
            album_year=lambda a, b: 1998,
            album_description=lambda a, b: {"paragraphs": ["Notes"], "source": "Apple Music", "url": None},
        )
        yielded = list(album_sections(
            network, _empty_owned_data(),
            album=None, artist="Boards of Canada", artist_key="boards of canada",
            name="Music Has the Right to Children", year=None, release_group_mbid=None,
        ))
        self.assertEqual(mb.artists_calls, 1)
        self.assertEqual(mb.tags_calls, 1)
        self.assertEqual(discogs.styles_calls, 1)
        album_events = [s for s in yielded if s["section"] == "album"]
        self.assertEqual(album_events[-1]["album"]["release_group_mbid"], "rg-resolved-99")
        # Second visit hits track cache and still surfaces the cached release_group_mbid.
        yielded_cached = list(album_sections(
            network, _empty_owned_data(),
            album=None, artist="Boards of Canada", artist_key="boards of canada",
            name="Music Has the Right to Children", year=None, release_group_mbid=None,
        ))
        album_events_cached = [s for s in yielded_cached if s["section"] == "album"]
        self.assertEqual(album_events_cached[-1]["album"]["release_group_mbid"], "rg-resolved-99")

    def test_similar_albums_serves_cached_artists_before_uncached_deadline(self):
        store = _Store()
        write_cached(
            store.write,
            provider_cache_key("musicbrainz", 0, "artist-mbid:mb-cached", "studio-albums"),
            [{
                "type": "album", "artist_key": "fast cached", "key": "fast cached/cached classic",
                "name": "Cached Classic", "year": 1995, "release_group_mbid": "rg-cached", "source": "musicbrainz",
            }],
            time.time(),
        )
        mb = _CountingMusicBrainz()
        network = ArtistNetwork(
            musicbrainz=mb,
            popularity=lambda mbids, can_cache: {},
            bio=lambda name: None,
            cache_read=store.read,
            cache_write=store.write,
        )
        similar = [
            {"name": "Slow Uncached", "key": "slow uncached", "mbid": "mb-slow"},
            {"name": "Fast Cached", "key": "fast cached", "mbid": "mb-cached"},
        ]
        # Remaining is already 0, so uncached lookup cannot run, yet the cached second artist still returns!
        items = similar_albums(
            network, similar, OwnedKeys(_empty_owned_data()),
            remaining=lambda: 0.0, cancelled=threading.Event(),
        )
        self.assertEqual([item["name"] for item in items], ["Cached Classic"])
        self.assertEqual(mb.albums_by_artist_calls, [])


if __name__ == "__main__":
    unittest.main()
