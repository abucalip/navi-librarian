"""Focused tests for library tag health inspection, ignore persistence, and MB duration deltas."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import get_librarian
from app.api.metadata_edit import router as metadata_edit_router
from app.services.metadata_editor import build_mb_album_diff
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
