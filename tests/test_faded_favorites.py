"""Tests for true time-windowed faded favorites (MacHome Slice 7)."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.insights as insights_routes
from app.api.dependencies import get_librarian
from discovery.faded_favorites import (
    CACHE_SECONDS,
    DAY_SECONDS,
    FadedFavoritesCache,
    build_faded_favorites,
)

NOW = 1_795_996_800.0  # 2026-11-30T00:00:00Z


def _listen(ts: float, artist: str, album: str) -> dict:
    return {
        "listened_at": int(ts),
        "track_metadata": {
            "artist_name": artist,
            "release_name": album,
            "track_name": "Track",
        },
    }


def _album(album_id: str, artist: str, name: str, year: int = 2007) -> dict:
    return {"id": album_id, "artist": artist, "name": name, "year": year}


class BuildFadedFavoritesTests(unittest.TestCase):
    """Pure ranking and caching tests for discovery.faded_favorites."""

    def test_ranks_by_windowed_plays_and_excludes_recent_plays(self):
        """Albums with recent plays or <5 older plays are excluded; peak month is recorded."""
        oct_ts = NOW - 40 * DAY_SECONDS
        sep_ts = NOW - 70 * DAY_SECONDS
        recent_ts = NOW - 5 * DAY_SECONDS

        owned = [
            _album("a1", "Radiohead", "In Rainbows", 2007),
            _album("a2", "Portishead", "Dummy", 1994),
            _album("a3", "Bjork", "Homogenic", 1997),
            _album("a4", "Burial", "Untrue", 2007),
        ]
        listens = (
            [_listen(oct_ts + i * 60, "Radiohead", "In Rainbows") for i in range(8)]
            + [_listen(sep_ts + i * 60, "Portishead", "Dummy") for i in range(6)]
            # Played recently -> disqualified even with 10 older plays
            + [_listen(oct_ts + i * 60, "Bjork", "Homogenic") for i in range(10)]
            + [_listen(recent_ts, "Bjork", "Homogenic")]
            # Too few plays -> disqualified
            + [_listen(oct_ts + i * 60, "Burial", "Untrue") for i in range(4)]
            # Unowned -> ignored
            + [_listen(oct_ts + i * 60, "Unknown", "Bootleg") for i in range(12)]
        )

        items = build_faded_favorites(listens, owned, now=NOW, limit=4)
        self.assertEqual([item["album_id"] for item in items], ["a1", "a2"])
        self.assertEqual(items[0]["plays"], 8)
        self.assertEqual(items[0]["peak_month"], "October")
        self.assertEqual(items[0]["peak_month_plays"], 8)
        self.assertEqual(items[0]["days_quiet"], 39)
        self.assertEqual(items[1]["peak_month"], "September")

    def test_cache_reuses_listens_and_handles_missing_reader(self):
        """Cache reuses listens within TTL and serves stale listens if reader fails."""
        clock = [NOW]
        cache = FadedFavoritesCache(clock=lambda: clock[0])
        owned = [_album("a1", "Radiohead", "In Rainbows", 2007)]

        self.assertEqual(cache.response(None, owned)["source"], "none")

        calls = []

        def reader(start, end):
            calls.append((start, end))
            return [
                _listen(NOW - 35 * DAY_SECONDS + i * 60, "Radiohead", "In Rainbows")
                for i in range(5)
            ]

        first = cache.response(reader, owned)
        second = cache.response(reader, owned)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(first["items"]), 1)
        self.assertEqual(first, second)

        clock[0] += CACHE_SECONDS + 1

        def failing_reader(start, end):
            raise RuntimeError("boom")

        stale = cache.response(failing_reader, owned)
        self.assertEqual(len(stale["items"]), 1)


class FadedFavoritesRouteTests(unittest.TestCase):
    """HTTP route tests for GET /api/insights/faded-favorites."""

    def setUp(self):
        self.api = FastAPI()
        self.api.include_router(insights_routes.router)
        self.api.dependency_overrides[get_librarian] = object
        self.client = TestClient(self.api)

    def test_limit_validation_and_library_unavailable(self):
        """Out-of-range limits return 400; unavailable owned index returns empty with status."""
        for bad in (0, 21):
            res = self.client.get("/api/insights/faded-favorites", params={"limit": bad})
            self.assertEqual(res.status_code, 400)

        unavailable = SimpleNamespace(data=None, state="building")
        with mock.patch.object(insights_routes, "_owned_view", return_value=unavailable):
            res = self.client.get("/api/insights/faded-favorites")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["source"], "library_unavailable")
        self.assertEqual(res.json()["items"], [])

    def test_route_returns_expected_contract_shape(self):
        """Valid request returns ListenBrainz-backed items."""
        owned_album = _album("a1", "Radiohead", "In Rainbows", 2007)
        owned = SimpleNamespace(data=SimpleNamespace(albums=(owned_album,)), state="fresh")
        listens = [
            _listen(NOW - 35 * DAY_SECONDS + i * 60, "Radiohead", "In Rainbows")
            for i in range(6)
        ]
        cache = FadedFavoritesCache(clock=lambda: NOW)
        with (
            mock.patch.object(insights_routes, "_owned_view", return_value=owned),
            mock.patch.object(insights_routes, "_week_reader", return_value=lambda s, e: listens),
            mock.patch.object(insights_routes, "_FADED_FAVORITES", cache),
        ):
            res = self.client.get("/api/insights/faded-favorites", params={"limit": 4})
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["source"], "listenbrainz")
        self.assertEqual(len(body["items"]), 1)
        self.assertEqual(body["items"][0]["album_id"], "a1")

    def test_contract_fixture_has_expected_keys(self):
        """Contract fixture matches the documented response shape."""
        root = Path(__file__).resolve().parents[1]
        fixture = root / "intelligence" / "contract-fixtures" / "insights_faded_favorites.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertIn("items", data)
        self.assertEqual(data["source"], "listenbrainz")
        self.assertEqual(data["items"][0]["peak_month"], "October")


if __name__ == "__main__":
    unittest.main()
