"""Focused tests for library tag health inspection, ignore persistence, and MB duration deltas."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import get_librarian
from app.api.metadata_edit import router as metadata_edit_router
from app.services.metadata_editor import (
    MetadataSnapshotStore,
    build_mb_album_diff,
    score_mb_release_candidate,
)
from app.services.metadata_health import MetadataHealthIgnoreStore, compute_library_tag_health


def test_compute_library_tag_health_summary_and_filters():
    albums = [
        {
            "id": "alb-healthy",
            "name": "Kind of Blue",
            "artist": "Miles Davis",
            "year": 1959,
            "genre": "Jazz",
            "song_count": 1,
            "quality": "FLAC",
            "release_mbid": "11111111-1111-1111-1111-111111111111",
        },
        {
            "id": "alb-no-mbid",
            "name": "Geogaddi",
            "artist": "Boards of Canada",
            "year": 2002,
            "genre": "IDM",
            "song_count": 2,
            "quality": "FLAC",
            "release_mbid": None,
        },
        {
            "id": "alb-incomplete",
            "name": "Untitled Bootleg",
            "artist": "Unknown",
            "year": None,
            "genre": None,
            "song_count": 1,
            "quality": "MP3",
            "release_mbid": None,
        },
    ]
    songs = [
        {"album_id": "alb-healthy", "mbid": "rec-1", "track": 1},
        {"album_id": "alb-no-mbid", "mbid": "", "track": 1},
        {"album_id": "alb-no-mbid", "mbid": "rec-2", "track": 2},
        {"album_id": "alb-incomplete", "mbid": "", "track": None},
    ]

    result = compute_library_tag_health(albums, songs, ignored_ids={"alb-incomplete"}, filter_kind="missing_mbid")
    summary = result["summary"]
    assert summary["total_albums"] == 3
    assert summary["healthy_albums"] == 1
    assert summary["missing_mbid_count"] == 1
    assert summary["incomplete_core_tags_count"] == 0
    assert summary["ignored_count"] == 1
    assert summary["health_score"] == 50

    assert result["total_matching"] == 1
    assert result["items"][0]["album_id"] == "alb-no-mbid"
    assert result["items"][0]["missing_recording_mbid_count"] == 1
    assert "missing_mb_release_id" in result["items"][0]["issues"]
    assert "missing_mb_recording_ids" in result["items"][0]["issues"]

    ignored_view = compute_library_tag_health(albums, songs, ignored_ids={"alb-incomplete"}, filter_kind="ignored")
    assert [i["album_id"] for i in ignored_view["items"]] == ["alb-incomplete"]


def test_ignore_store_roundtrip(tmp_path: Path):
    store = MetadataHealthIgnoreStore(tmp_path / "snapshots.db")
    assert store.list_ignored_ids() == set()
    assert store.set_ignored("alb-1", True) is True
    assert store.list_ignored_ids() == {"alb-1"}
    assert store.set_ignored("alb-1", False) is False
    assert store.list_ignored_ids() == set()


def test_mb_diff_includes_duration_deltas():
    owned = [
        {
            "song_id": "s1",
            "relative_path": "Artist/Album/01.flac",
            "duration_sec": 200,
            "tags": {"title": "So What", "track_number": "1", "disc_number": "1"},
        }
    ]
    mb_release = {
        "id": "11111111-1111-1111-1111-111111111111",
        "title": "Kind of Blue",
        "media": [
            {
                "position": 1,
                "tracks": [
                    {
                        "id": "t1",
                        "position": 1,
                        "title": "So What",
                        "length": 202000,
                        "recording": {"id": "r1", "title": "So What", "length": 202000},
                    }
                ],
            }
        ],
    }
    diff = build_mb_album_diff(owned, mb_release)
    td = diff["track_diffs"][0]
    assert td["owned_duration_sec"] == 200
    assert td["mb_duration_sec"] == 202
    assert td["duration_delta_sec"] == 2


def test_tag_health_routes(tmp_path: Path, monkeypatch):
    fake_lib = SimpleNamespace(DATA_DIR=str(tmp_path))
    fake_data = SimpleNamespace(
        albums=[
            {
                "id": "alb-1",
                "name": "Discovery",
                "artist": "Daft Punk",
                "year": 2001,
                "genre": "House",
                "song_count": 1,
                "quality": "FLAC",
                "release_mbid": None,
            }
        ],
        songs=[{"album_id": "alb-1", "mbid": "", "track": 1}],
    )
    monkeypatch.setattr("app.api.metadata_edit.owned_view", lambda _lib: SimpleNamespace(data=fake_data))

    app = FastAPI()
    app.include_router(metadata_edit_router)
    app.dependency_overrides[get_librarian] = lambda: fake_lib
    client = TestClient(app)

    resp = client.get("/api/metadata-edit/tag-health?filter=missing_mbid")
    assert resp.status_code == 200
    body = resp.json()
    assert body["summary"]["missing_mbid_count"] == 1
    assert body["items"][0]["album_id"] == "alb-1"

    ign = client.post("/api/metadata-edit/tag-health/alb-1/ignore", json={"ignored": True})
    assert ign.status_code == 200
    assert ign.json() == {"ok": True, "album_id": "alb-1", "ignored": True}

    resp2 = client.get("/api/metadata-edit/tag-health?filter=missing_mbid")
    assert resp2.status_code == 200
    assert resp2.json()["summary"]["missing_mbid_count"] == 0
    assert resp2.json()["summary"]["ignored_count"] == 1


def test_tag_health_owned_index_keys_and_new_queues():
    albums = [
        {
            "id": "alb-ok",
            "name": "Charango",
            "artist": "Morcheeba",
            "year": 2002,
            "genre": "Trip Hop",
            "song_count": 1,
            "release_mbid": "26ee4eea-7482-47dc-8465-716347a38a63",
            "has_cover": True,
        },
        {
            "id": "alb-unknown",
            "name": "[Unknown Album]",
            "artist": "Cheb Mami",
            "year": None,
            "genre": "",
            "song_count": 1,
            "release_mbid": None,
            "has_cover": False,
        },
    ]
    songs = [
        {"album_id": "alb-ok", "recording_mbid": "rec-1", "track_number": 1},
        {"album_id": "alb-unknown", "recording_mbid": None, "track_number": 1},
    ]
    res = compute_library_tag_health(
        albums,
        songs,
        ignored_ids=set(),
        filter_kind="unknown_album",
        recently_edited={"alb-ok": 1700000000.0},
    )
    assert res["summary"]["healthy_albums"] == 1
    assert res["summary"]["no_artwork_count"] == 1
    assert res["summary"]["unknown_album_count"] == 1
    assert res["summary"]["recently_edited_count"] == 1
    assert [i["album_id"] for i in res["items"]] == ["alb-unknown"]

    no_art = compute_library_tag_health(albums, songs, ignored_ids=set(), filter_kind="no_artwork")
    assert [i["album_id"] for i in no_art["items"]] == ["alb-unknown"]

    recent = compute_library_tag_health(
        albums, songs, ignored_ids=set(), filter_kind="recently_edited", recently_edited={"alb-ok": 1700000000.0}
    )
    assert [i["album_id"] for i in recent["items"]] == ["alb-ok"]
    assert recent["items"][0]["last_edited_at"] == 1700000000.0


def test_score_mb_release_candidate_ranks_exact_match_highest():
    exact = {
        "title": "Charango",
        "artist": "Morcheeba",
        "track_count": 12,
        "date": "2002-07-16",
        "barcode": "093624834724",
        "status": "Official",
    }
    wrong = {
        "title": "Charango",
        "artist": "Lisza",
        "track_count": 11,
        "date": "2020-08-14",
        "barcode": "3616405910799",
        "status": "Official",
    }
    score_exact, reasons_exact = score_mb_release_candidate(
        exact,
        local_album="Charango",
        local_artist="Morcheeba",
        local_track_count=12,
        local_date="2002",
        local_barcode="093624834724",
    )
    score_wrong, _ = score_mb_release_candidate(
        wrong,
        local_album="Charango",
        local_artist="Morcheeba",
        local_track_count=12,
        local_date="2002",
        local_barcode="093624834724",
    )
    assert score_exact >= 95
    assert score_wrong < 50
    assert "12/12 tracks" in reasons_exact
    assert "barcode" in reasons_exact


def test_bulk_ignore_and_recently_edited_store(tmp_path: Path):
    ignore_store = MetadataHealthIgnoreStore(tmp_path / "snapshots.db")
    assert ignore_store.set_ignored_bulk(["a1", "a2", "a1"], True) == 2
    assert ignore_store.list_ignored_ids() == {"a1", "a2"}
    assert ignore_store.set_ignored_bulk(["a1"], False) == 1
    assert ignore_store.list_ignored_ids() == {"a2"}

    snap_store = MetadataSnapshotStore(tmp_path / "snapshots.db")
    snap_store.save_snapshot("album:alb-1", {"files": []})
    snap_store.save_snapshot("cover:alb-2", {"album_dir_rel": "x", "previous_b64": None})
    recent = snap_store.list_recently_edited_album_ids()
    assert set(recent.keys()) == {"alb-1", "alb-2"}


def test_suggested_match_and_auto_match_routes(tmp_path: Path, monkeypatch):
    fake_lib = SimpleNamespace(DATA_DIR=str(tmp_path))
    track_path = tmp_path / "01.flac"
    track_path.write_bytes(b"fake")
    fake_album = {"id": "alb-1", "name": "Charango", "artist": "Morcheeba", "year": 2002}
    fake_tracks = [
        {
            "song_id": "s1",
            "relative_path": "Morcheeba/Charango/01.flac",
            "filename": "01.flac",
            "full_path": track_path,
            "duration_sec": 200,
            "tags": {"album": "Charango", "album_artist": "Morcheeba", "title": "Slow Down", "track_number": "1", "disc_number": "1"},
        }
    ]
    mb_release = {
        "id": "26ee4eea-7482-47dc-8465-716347a38a63",
        "title": "Charango",
        "date": "2002-07-16",
        "artist-credit": [{"name": "Morcheeba"}],
        "media": [
            {
                "position": 1,
                "tracks": [
                    {
                        "id": "t1",
                        "position": 1,
                        "title": "Slow Down",
                        "length": 201000,
                        "recording": {"id": "r1", "title": "Slow Down", "length": 201000},
                    }
                ],
            }
        ],
    }
    written: list[dict[str, str]] = []
    monkeypatch.setattr("app.api.metadata_edit._load_album_tracks", lambda _lib, _aid: (fake_album, fake_tracks))
    monkeypatch.setattr(
        "app.api.metadata_edit.search_mb_releases",
        lambda **_kw: [
            {
                "mbid": "26ee4eea-7482-47dc-8465-716347a38a63",
                "title": "Charango",
                "artist": "Morcheeba",
                "date": "2002-07-16",
                "country": "US",
                "status": "Official",
                "format": "CD",
                "track_count": 1,
                "label": "Reprise",
                "catalog_number": "9 48347-2",
                "barcode": "",
                "match_score": 96,
                "match_reasons": ["1/1 tracks", "year"],
            }
        ],
    )
    monkeypatch.setattr("app.api.metadata_edit.fetch_mb_release_detail", lambda _mbid: mb_release)
    monkeypatch.setattr("app.api.metadata_edit.write_file_tags", lambda _p, updates: written.append(updates) or {"title": "Slow Down"})
    monkeypatch.setattr("app.api.metadata_edit._trigger_navidrome_scan", lambda _lib: True)

    app = FastAPI()
    app.include_router(metadata_edit_router)
    app.dependency_overrides[get_librarian] = lambda: fake_lib
    client = TestClient(app)

    sug = client.get("/api/metadata-edit/album/alb-1/suggested-match")
    assert sug.status_code == 200
    assert sug.json()["suggestion"]["confident"] is True
    assert sug.json()["suggestion"]["match_score"] == 96

    dry = client.post("/api/metadata-edit/tag-health/auto-match", json={"album_ids": ["alb-1"], "min_score": 90, "dry_run": True})
    assert dry.status_code == 200
    assert len(dry.json()["matched"]) == 1
    assert written == []

    applied = client.post("/api/metadata-edit/tag-health/auto-match", json={"album_ids": ["alb-1"], "min_score": 90})
    assert applied.status_code == 200
    assert applied.json()["updated_files"] == 1
    assert applied.json()["scan_triggered"] is True
    assert len(written) == 1

    bulk = client.post("/api/metadata-edit/tag-health/ignore-bulk", json={"album_ids": ["alb-1", "alb-2"], "ignored": True})
    assert bulk.status_code == 200
    assert bulk.json() == {"ok": True, "updated": 2, "ignored": True}
