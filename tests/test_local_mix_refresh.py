"""Tests for scheduled Discair local mix refresh (LB-29)."""

from contextlib import closing
from datetime import datetime, timezone
import logging
from pathlib import Path
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import worker_schedule
from app.api import playlist_inbox as inbox_api
from app.api.dependencies import get_librarian
from app.services import local_mix_refresh as refresh
from app.services.playlist_reconcile import PlaylistReconciler
from discovery.local_mix_inbox import LOCAL_CREATOR, REDISCOVER_RECIPE, REDISCOVER_TITLE
from discovery.search.index import SongInventoryError, build_owned_data
from integrations.navidrome.playlists import PlaylistProviderError
from intelligence.insights.forgotten_gems import DAY
from intelligence.store import ensure_store, open_readonly
from intelligence.store.playlist_editions import list_current_editions
from test_playlist_sync import CONFIG, Navidrome

WEEK_1 = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc).timestamp()
WEEK_2 = WEEK_1 + refresh.CADENCE_SECONDS
MBID_1 = "00000000-0000-4000-8000-000000000201"
MBID_2 = "00000000-0000-4000-8000-000000000202"
MBID_3 = "00000000-0000-4000-8000-000000000203"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _nav_songs(now: float) -> list[dict]:
    return [
        {
            "id": "s-fav-1",
            "title": "Dormant Anthem",
            "artist": "Artist A",
            "album": "Album A",
            "musicBrainzId": MBID_1,
            "playCount": 12,
            "played": _iso(now - 120 * DAY),
            "year": 2001,
            "duration": 210,
        },
        {
            "id": "s-neg-1",
            "title": "Untagged Gem",
            "artist": "Artist B",
            "album": "Album B",
            "playCount": 0,
            "year": 1998,
            "duration": 185,
        },
        {
            "id": "s-fav-2",
            "title": "Old Classic",
            "artist": "Artist C",
            "album": "Album C",
            "musicBrainzId": MBID_2,
            "playCount": 9,
            "played": _iso(now - 90 * DAY),
            "year": 2004,
            "duration": 240,
        },
        {
            "id": "s-recent",
            "title": "Played Yesterday",
            "artist": "Artist D",
            "album": "Album D",
            "musicBrainzId": MBID_3,
            "playCount": 10,
            "played": _iso(now - 2 * DAY),
            "year": 2020,
            "duration": 200,
        },
    ]


@pytest.fixture
def env(monkeypatch, tmp_path):
    path = tmp_path / "intelligence.sqlite3"
    ensure_store(path)
    nav = Navidrome()
    nav.songs = _nav_songs(WEEK_1)
    librarian = SimpleNamespace(
        DATA_DIR=tmp_path,
        DISCOVERY_DB=tmp_path / "discovery.sqlite3",
        _navidrome_config=lambda: CONFIG,
        _discovery_settings_read=lambda: {},
        _metadata_cache_get=lambda key, ttl_seconds: None,
        _music_key=lambda value: value.casefold(),
    )
    monkeypatch.setattr(refresh, "PlaylistClient", nav.client)
    return SimpleNamespace(path=path, nav=nav, librarian=librarian)


def _editions(path: Path):
    with closing(open_readonly(path)) as db:
        return list_current_editions(db)


def test_scheduler_runs_local_mix_on_its_own_weekly_cadence(env):
    now = [WEEK_1]
    entry = worker_schedule.Entry(
        "local_mix_refresh",
        worker_schedule.interval(refresh.CADENCE_SECONDS),
        lambda: refresh.refresh_once(env.librarian, env.path, now=now[0]),
    )
    scheduler = worker_schedule.Scheduler((entry,), env.path, clock=lambda: now[0])
    stop = threading.Event()

    assert scheduler.run_due(stop) == ["local_mix_refresh"]
    first_editions = _editions(env.path)
    assert len(first_editions) == 1
    first = first_editions[0]
    assert first.snapshot.source_kind == "local"
    assert first.snapshot.source_key == REDISCOVER_RECIPE
    assert first.snapshot.edition_key == refresh.scheduled_edition_key(WEEK_1)
    assert first.snapshot.metadata["creator"] == LOCAL_CREATOR
    assert len(env.nav.playlists) == 1
    playlist_id = next(iter(env.nav.playlists))
    assert env.nav.playlists[playlist_id]["name"] == REDISCOVER_TITLE
    assert env.nav.playlists[playlist_id].get("public") is not True
    assert [row["id"] for row in env.nav.playlists[playlist_id]["entry"]] == [
        "s-fav-1", "s-neg-1", "s-fav-2",
    ]

    # Inside the weekly window the entry is not due and makes no Navidrome calls.
    env.nav.requests.clear()
    now[0] = WEEK_1 + 3 * DAY
    assert scheduler.run_due(stop) == []
    assert not env.nav.requests

    # Next week: s-fav-1 was played recently, so week 2 drops it and reuses the same rolling copy.
    now[0] = WEEK_2
    env.nav.songs = [
        {**song, "played": _iso(WEEK_2 - DAY)} if song["id"] == "s-fav-1" else song
        for song in _nav_songs(WEEK_1)
    ]
    assert scheduler.run_due(stop) == ["local_mix_refresh"]
    second_editions = _editions(env.path)
    assert len(second_editions) == 1
    assert second_editions[0].id != first.id
    assert second_editions[0].snapshot.edition_key == refresh.scheduled_edition_key(WEEK_2)
    assert list(env.nav.playlists) == [playlist_id]
    assert [row["id"] for row in env.nav.playlists[playlist_id]["entry"]] == ["s-fav-2", "s-neg-1"]


def test_empty_generation_and_failures_retain_prior_playable_edition(env, monkeypatch, caplog):
    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_1) is None
    initial = _editions(env.path)[0]
    playlist_id = next(iter(env.nav.playlists))
    initial_entries = list(env.nav.playlists[playlist_id]["entry"])

    # Empty generation (all songs played recently): keeps prior edition & playlist, does not spin.
    env.nav.songs = [
        {
            "id": "s-recent",
            "title": "Played Yesterday",
            "artist": "Artist D",
            "album": "Album D",
            "playCount": 10,
            "played": _iso(WEEK_2 - DAY),
        },
    ]
    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_2) is None
    assert _editions(env.path)[0].id == initial.id
    assert env.nav.playlists[playlist_id]["entry"] == initial_entries

    # Active Navidrome scan defers cleanly without touching prior edition.
    env.nav.songs = _nav_songs(WEEK_2)
    env.nav.scan["scanning"] = True
    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_2) is worker_schedule.NOT_READY
    assert _editions(env.path)[0].id == initial.id
    assert env.nav.playlists[playlist_id]["entry"] == initial_entries
    env.nav.scan["scanning"] = False

    # Inventory failure logs error type only, returns NOT_READY, and retains prior edition.
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger=refresh.logger.name):
        patch.setattr(
            refresh,
            "fetch_song_inventory",
            lambda *args, **kwargs: (_ for _ in ()).throw(SongInventoryError("http://secret.local")),
        )
        assert refresh.refresh_once(env.librarian, env.path, now=WEEK_2) is worker_schedule.NOT_READY
    assert _editions(env.path)[0].id == initial.id
    assert env.nav.playlists[playlist_id]["entry"] == initial_entries
    assert any("SongInventoryError" in record.message and "secret" not in record.message for record in caplog.records)

    # Unexpected generator failure logs error type only, returns NOT_READY, and retains prior edition.
    caplog.clear()
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger=refresh.logger.name):
        patch.setattr(
            refresh,
            "save_rediscover_edition",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("internal-detail")),
        )
        assert refresh.refresh_once(env.librarian, env.path, now=WEEK_2) is worker_schedule.NOT_READY
    assert _editions(env.path)[0].id == initial.id
    assert env.nav.playlists[playlist_id]["entry"] == initial_entries
    assert any("RuntimeError" in record.message and "internal-detail" not in record.message for record in caplog.records)

    # Sync provider error returns NOT_READY and retains prior Navidrome copy.
    caplog.clear()
    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, logger=refresh.logger.name):
        patch.setattr(
            refresh,
            "save_rediscover_edition",
            lambda *args, **kwargs: (_ for _ in ()).throw(PlaylistProviderError("http://navidrome.local")),
        )
        assert refresh.refresh_once(env.librarian, env.path, now=WEEK_2) is worker_schedule.NOT_READY
    assert _editions(env.path)[0].id == initial.id
    assert env.nav.playlists[playlist_id]["entry"] == initial_entries
    assert any("PlaylistProviderError" in record.message and "navidrome" not in record.message
               for record in caplog.records)


def test_interrupted_create_returns_not_ready_and_retry_reuses_edition(env):
    env.nav.drop_create_reply = True
    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_1) is worker_schedule.NOT_READY
    first_id = _editions(env.path)[0].id

    env.nav.drop_create_reply = False
    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_1 + 1800) is None
    assert _editions(env.path)[0].id == first_id
    assert len(env.nav.playlists) == 1


def test_unconfigured_navidrome_and_unlinked_opt_out(env):
    unconfigured = SimpleNamespace(
        _navidrome_config=lambda: (_ for _ in ()).throw(ValueError("not configured")),
    )
    assert refresh.refresh_once(unconfigured, env.path, now=WEEK_1) is None
    assert not _editions(env.path)

    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_1) is None
    playlist_id = next(iter(env.nav.playlists))
    del env.nav.playlists[playlist_id]
    assert PlaylistReconciler(env.path).run_once(env.nav.client()) is None

    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_2) is None
    assert not env.nav.playlists
    assert _editions(env.path)[0].snapshot.edition_key == refresh.scheduled_edition_key(WEEK_2)


def test_inbox_api_and_web_client_expose_discair_attribution_without_listenbrainz(env, monkeypatch):
    assert refresh.refresh_once(env.librarian, env.path, now=WEEK_1) is None

    owned = build_owned_data(
        generation=env.nav.client().target_key,
        built_at=WEEK_1,
        artists=(),
        albums=(),
        songs=env.nav.songs,
    )
    monkeypatch.setattr(inbox_api, "owned_view", lambda _lib: SimpleNamespace(state="fresh", data=owned))
    monkeypatch.setattr(inbox_api, "PlaylistClient", env.nav.client)
    monkeypatch.setattr(inbox_api, "read_track_statuses", lambda _db: {})
    monkeypatch.delenv("LISTENBRAINZ_TOKEN", raising=False)

    app = FastAPI()
    app.include_router(inbox_api.router)
    app.dependency_overrides[get_librarian] = lambda: env.librarian
    client = TestClient(app)

    listing = client.get("/api/playlists/inbox")
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["state"] == "ready"
    assert payload["listenbrainz_configured"] is False
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["source_kind"] == "local"
    assert item["creator"] == LOCAL_CREATOR
    assert item["title"] == REDISCOVER_TITLE
    assert item["owned_count"] == item["total_count"] == 3
    assert item["navidrome_sync_state"] == "linked"

    detail = client.get(f"/api/playlists/inbox/{item['edition_id']}")
    assert detail.status_code == 200
    detail_payload = detail.json()
    assert detail_payload["source_kind"] == "local"
    assert detail_payload["creator"] == LOCAL_CREATOR
    assert [track["song_id"] for track in detail_payload["tracks"]] == ["s-fav-1", "s-neg-1", "s-fav-2"]
    assert all(track["match_state"] == "owned" for track in detail_payload["tracks"])

    web_js = (Path(__file__).resolve().parents[1] / "static" / "listening-room" / "playlist-inbox.js").read_text()
    assert "local: 'Discair'" in web_js
