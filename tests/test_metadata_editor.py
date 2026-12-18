"""Focused tests for server-side metadata & cover.jpg editor."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mutagen.id3 import ID3, TIT2, TXXX
from mutagen.mp3 import MP3

from app.api.dependencies import get_librarian
from app.api.metadata_edit import router as metadata_edit_router
from app.services.metadata_editor import (
    MetadataSnapshotStore,
    build_mb_album_diff,
    extract_mbid,
    normalize_album_dir_mbids,
    read_file_tags,
    resolve_music_path,
    revert_album_cover,
    validate_raster_image,
    write_album_cover,
    write_file_tags,
)


def _make_minimal_mp3(path: Path) -> Path:
    """Create a valid minimal MP3 frame with an ID3v2 header for mutagen tests."""
    # Minimal MPEG1 Layer3 128kbps 44.1kHz frame (417 bytes)
    frame_header = b"\xff\xfb\x90\x00"
    frame_body = b"\x00" * 413
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((frame_header + frame_body) * 4)
    audio = MP3(path)
    audio.add_tags()
    audio.tags["TIT2"] = TIT2(encoding=3, text=["Original Title"])
    audio.tags["TXXX:REPLAYGAIN_TRACK_GAIN"] = TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text=["-6.5 dB"])
    audio.save()
    return path


def test_resolve_music_path_safe_and_unsafe(tmp_path: Path):
    music_root = tmp_path / "music"
    track = music_root / "Fairuz" / "Album" / "01.mp3"
    track.parent.mkdir(parents=True)
    track.write_bytes(b"data")

    resolved = resolve_music_path(music_root, "Fairuz/Album/01.mp3")
    assert resolved == track.resolve()

    # Navidrome may return an absolute path already under music_root.
    resolved_abs = resolve_music_path(music_root, str(track))
    assert resolved_abs == track.resolve()

    with pytest.raises(ValueError):
        resolve_music_path(music_root, "../outside.mp3", require_exists=False)
    with pytest.raises(ValueError):
        resolve_music_path(music_root, "/etc/passwd", require_exists=False)
    with pytest.raises(ValueError):
        resolve_music_path(music_root, f"{music_root}/../outside.mp3", require_exists=False)

    outside = tmp_path / "secret.mp3"
    outside.write_bytes(b"secret")
    link = music_root / "escape.mp3"
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        resolve_music_path(music_root, "escape.mp3")


def test_write_file_tags_preserves_untouched_tags(tmp_path: Path):
    mp3_path = _make_minimal_mp3(tmp_path / "01.mp3")
    prev = write_file_tags(
        mp3_path,
        {
            "title": "New Title",
            "artist": "Fairuz",
            "album": "Aghani Al-Layl",
            "composer": "Rahbani Brothers",
            "mb_release_id": "a8f3c210-91b4-4d2e-8e1a-5c1109a32f01",
            "mb_recording_id": "11111111-2222-3333-4444-555555555555",
        },
    )
    assert prev["title"] == "Original Title"

    updated = read_file_tags(mp3_path)
    assert updated["title"] == "New Title"
    assert updated["artist"] == "Fairuz"
    assert updated["composer"] == "Rahbani Brothers"
    assert updated["mb_release_id"] == "a8f3c210-91b4-4d2e-8e1a-5c1109a32f01"
    assert updated["mb_recording_id"] == "11111111-2222-3333-4444-555555555555"

    # Untouched ReplayGain tag must remain intact.
    raw_id3 = ID3(mp3_path)
    assert raw_id3["TXXX:REPLAYGAIN_TRACK_GAIN"].text == ["-6.5 dB"]


def test_write_file_tags_strips_legacy_musicbrainz_txxx_aliases(tmp_path: Path):
    mp3_path = _make_minimal_mp3(tmp_path / "10.mp3")
    raw = ID3(mp3_path)
    raw["TXXX:MUSICBRAINZ_ALBUMID"] = TXXX(encoding=3, desc="MUSICBRAINZ_ALBUMID", text=["old-stale-mbid"])
    raw["TXXX:MusicBrainz Album Id"] = TXXX(encoding=3, desc="MusicBrainz Album Id", text=["old-canonical-mbid"])
    raw.save(mp3_path)

    write_file_tags(mp3_path, {"mb_release_id": "new-canonical-mbid"})

    updated_id3 = ID3(mp3_path)
    assert "TXXX:MUSICBRAINZ_ALBUMID" not in updated_id3
    assert updated_id3["TXXX:MusicBrainz Album Id"].text == ["new-canonical-mbid"]
    assert read_file_tags(mp3_path)["mb_release_id"] == "new-canonical-mbid"


def test_normalize_album_dir_mbids_aligns_and_strips_aliases(tmp_path: Path):
    album_dir = tmp_path / "Morcheeba" / "Charango"
    t1 = _make_minimal_mp3(album_dir / "01.mp3")
    t2 = _make_minimal_mp3(album_dir / "02.mp3")
    t3 = _make_minimal_mp3(album_dir / "03.mp3")
    t4 = _make_minimal_mp3(album_dir / "04.mp3")

    write_file_tags(t1, {"mb_release_id": "majority-mbid"})
    write_file_tags(t2, {"mb_release_id": "majority-mbid"})
    # t3 has both canonical and stale Vorbis-style alias
    write_file_tags(t3, {"mb_release_id": "majority-mbid"})
    raw3 = ID3(t3)
    raw3["TXXX:MUSICBRAINZ_ALBUMID"] = TXXX(encoding=3, desc="MUSICBRAINZ_ALBUMID", text=["stale-mbid"])
    raw3.save(t3)
    # t4 has no MBID at all

    changed = normalize_album_dir_mbids(album_dir)
    assert changed == 2
    for track in (t1, t2, t3, t4):
        assert read_file_tags(track)["mb_release_id"] == "majority-mbid"
        assert "TXXX:MUSICBRAINZ_ALBUMID" not in ID3(track)


def test_cover_write_validation_and_revert(tmp_path: Path):
    music_root = tmp_path / "music"
    album_dir = music_root / "Fairuz" / "Album"
    album_dir.mkdir(parents=True)
    store = MetadataSnapshotStore(tmp_path / "snapshots.db")

    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    assert validate_raster_image(jpeg_bytes) == "image/jpeg"
    with pytest.raises(ValueError):
        validate_raster_image(b"<svg><script>alert(1)</script></svg>")

    cover_path = write_album_cover(music_root, "Fairuz/Album", jpeg_bytes, store, "alb-1")
    assert cover_path.exists()
    assert cover_path.read_bytes() == jpeg_bytes
    assert store.has_snapshot("cover:alb-1")

    # Revert when no cover existed before removes cover.jpg.
    assert revert_album_cover(music_root, store, "alb-1") is True
    assert not cover_path.exists()


def test_extract_mbid_and_build_mb_album_diff():
    assert (
        extract_mbid("https://musicbrainz.org/release/A8F3C210-91B4-4D2E-8E1A-5C1109A32F01")
        == "a8f3c210-91b4-4d2e-8e1a-5c1109a32f01"
    )
    owned = [
        {
            "song_id": "s1",
            "relative_path": "Fairuz/Album/01.mp3",
            "tags": {"title": "Track 1", "album": "Old", "date": "1970", "mb_recording_id": "rec-1"},
        }
    ]
    mb_release = {
        "id": "a8f3c210-91b4-4d2e-8e1a-5c1109a32f01",
        "title": "Aghani Al-Layl",
        "date": "1971-06-01",
        "country": "LB",
        "status": "Official",
        "barcode": "123456",
        "artist-credit": [{"name": "Fairuz", "artist": {"id": "art-1", "name": "Fairuz"}}],
        "release-group": {
            "id": "rg-1",
            "first-release-date": "1971",
            "primary-type": "Album",
            "genres": [{"name": "Arabic Pop"}],
        },
        "label-info": [{"catalog-number": "VDL 104", "label": {"name": "Voix de l'Orient"}}],
        "media": [
            {
                "position": 1,
                "format": '12" Vinyl',
                "tracks": [
                    {
                        "id": "trk-1",
                        "position": 1,
                        "title": "Layali Al-Shamal",
                        "recording": {"id": "rec-1", "title": "Layali Al-Shamal", "isrcs": ["LB001"]},
                    }
                ],
            }
        ],
    }
    diff = build_mb_album_diff(owned, mb_release)
    assert diff["track_count_matches"] is True
    album_fields = {d["field"]: d["proposed"] for d in diff["album_diffs"]}
    assert album_fields["label"] == "Voix de l'Orient"
    assert album_fields["catalog_number"] == "VDL 104"
    assert album_fields["barcode"] == "123456"
    assert album_fields["mb_release_group_id"] == "rg-1"
    track_fields = {d["field"]: d["proposed"] for d in diff["track_diffs"][0]["fields"]}
    assert track_fields["title"] == "Layali Al-Shamal"
    assert track_fields["mb_recording_id"] == "rec-1"
    assert track_fields["isrc"] == "LB001"


def test_api_album_edit_and_revert(tmp_path: Path):
    music_root = tmp_path / "music"
    track_path = _make_minimal_mp3(music_root / "Fairuz" / "Album" / "01.mp3")
    scan_calls: list[str] = []

    def fake_api_call(method: str, **params):
        if method == "getAlbum":
            return {
                "album": {
                    "id": params["id"],
                    "name": "Old Album",
                    "artist": "Fairuz",
                    "song": [{"id": "s1", "path": "Fairuz/Album/01.mp3", "title": "Original Title"}],
                }
            }
        if method == "startScan":
            scan_calls.append("startScan")
            return {"scanStatus": {"scanning": True}}
        raise AssertionError(f"Unexpected method {method}")

    fake_lib = SimpleNamespace(
        NAVIDROME_MUSIC_DIR=music_root,
        DATA_DIR=tmp_path / "data",
        api_call=fake_api_call,
    )
    app = FastAPI()
    app.include_router(metadata_edit_router)
    app.dependency_overrides[get_librarian] = lambda: fake_lib
    client = TestClient(app)

    res = client.get("/api/metadata-edit/album/alb-1")
    assert res.status_code == 200
    assert res.json()["tracks"][0]["title"] == "Original Title"
    assert res.json()["can_revert_metadata"] is False

    save_res = client.post(
        "/api/metadata-edit/album/alb-1",
        json={
            "album": "Aghani Al-Layl",
            "tracks": [{"song_id": "s1", "title": "Edited Title"}],
        },
    )
    assert save_res.status_code == 200
    assert save_res.json()["updated_files"] == 1
    assert len(scan_calls) == 1
    assert read_file_tags(track_path)["title"] == "Edited Title"

    revert_res = client.post("/api/metadata-edit/album/alb-1/revert")
    assert revert_res.status_code == 200
    assert read_file_tags(track_path)["title"] == "Original Title"

    # Cover upload via base64
    jpeg_b64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 16).decode("ascii")
    cov_res = client.post("/api/metadata-edit/album/alb-1/cover", json={"image_base64": jpeg_b64})
    assert cov_res.status_code == 200
    assert (music_root / "Fairuz" / "Album" / "cover.jpg").exists()


def test_music_root_falls_back_to_env(monkeypatch, tmp_path: Path):
    from app.api.metadata_edit import _music_root

    monkeypatch.setenv("NAVIDROME_MUSIC_DIR", str(tmp_path))
    assert _music_root(SimpleNamespace()) == tmp_path


def _mb_release(*titles: str) -> dict:
    return {
        "id": "a8f3c210-91b4-4d2e-8e1a-5c1109a32f01",
        "title": "Release from MusicBrainz",
        "media": [{
            "position": 1,
            "tracks": [
                {"id": f"track-{position}", "position": position, "title": title,
                 "recording": {"id": f"recording-{position}"}}
                for position, title in enumerate(titles, 1)
            ],
        }],
    }


def _local_track(title: str, position: str, **tags: str) -> dict:
    return {"song_id": position, "relative_path": f"{position}.mp3",
            "tags": {"title": title, "track_number": position, **tags}}


@pytest.mark.parametrize("positions", [(1, 3), (3, 1, 2)])
def test_mb_diff_matches_partial_and_shuffled_collections_by_evidence(positions):
    titles = ("First", "Second", "Third")
    owned = [_local_track(titles[i - 1].upper(), f"0{i}/3") for i in positions]
    diff = build_mb_album_diff(owned, _mb_release(*titles))
    assert diff["track_count_matches"] is (len(positions) == 3)
    for expected, track in zip(positions, diff["track_diffs"], strict=True):
        assert track["matched"]
        fields = {field["field"]: field["proposed"] for field in track["fields"]}
        assert fields["mb_recording_id"] == f"recording-{expected}"
        assert fields["track_number"] == str(expected)


@pytest.mark.parametrize("tags", [
    {"title": "", "track_number": "1"},
    {"title": "First", "track_number": ""},
    {"title": "First", "track_number": "2"},
    {"title": "Different", "track_number": "1"},
    {"title": "First", "track_number": "1", "disc_number": "2"},
    {"title": "First", "track_number": "1", "mb_recording_id": "different-recording"},
    {"title": "First", "track_number": "1", "mb_release_id": "different-edition"},
    {"title": "First", "track_number": "1", "mb_track_id": "track-1", "mb_recording_id": "recording-2"},
])
def test_mb_diff_does_not_guess_or_ignore_conflicting_tags(tags):
    owned = [_local_track("First", "1")]
    owned[0]["tags"] = tags
    track = build_mb_album_diff(owned, _mb_release("First", "Second"))["track_diffs"][0]
    assert not track["matched"]
    assert track["fields"] == []


def test_mb_diff_requires_disc_when_release_has_multiple_media():
    release = _mb_release("Intro")
    release["media"].append({"position": 2, "tracks": [
        {"id": "disc2-track1", "position": 1, "title": "Part Two", "recording": {"id": "disc2-rec1"}}
    ]})
    tracks = build_mb_album_diff([
        _local_track("Part Two", "1"),
        _local_track("Part Two", "1", disc_number="2/2"),
    ], release)["track_diffs"]
    assert not tracks[0]["matched"]
    assert tracks[1]["matched"]
    assert any(f["proposed"] == "disc2-rec1" for f in tracks[1]["fields"])


def test_mb_diff_uses_known_recording_id_instead_of_position():
    owned = [_local_track("Alternate spelling", "1", mb_recording_id="recording-2")]
    track = build_mb_album_diff(owned, _mb_release("First", "Second"))["track_diffs"][0]
    assert track["matched"]
    assert any(f["field"] == "title" and f["proposed"] == "Second" for f in track["fields"])


def test_mb_diff_rejects_duplicate_claims_and_ambiguous_titles():
    track = _local_track("First", "1", mb_recording_id="recording-1")
    release = _mb_release("First", "Second")
    collisions = build_mb_album_diff([track, {**track, "song_id": "another"}], release)["track_diffs"]
    assert [row["matched"] for row in collisions] == [False, False]

    ambiguous = build_mb_album_diff([_local_track("Intro", "1")], _mb_release("Intro", "Intro"))["track_diffs"]
    assert not ambiguous[0]["matched"]


@pytest.fixture
def mb_album_api(tmp_path, monkeypatch):
    music = tmp_path / "music"
    files = [_make_minimal_mp3(music / "Album" / f"{i}.mp3") for i in (1, 3)]
    for path, position, title in zip(files, ("1", "3"), ("First", "Third"), strict=True):
        write_file_tags(path, {"album": "Keep this album title", "title": title, "track_number": position})
    release = _mb_release("First", "Second", "Third")
    monkeypatch.setattr("app.api.metadata_edit.fetch_mb_release_detail", lambda _mbid: release)
    scan_calls = []

    def fake_api_call(method: str, **_params):
        if method == "getAlbum":
            return {"album": {"song": [
                {"id": path.stem, "path": str(path.relative_to(music))} for path in files
            ]}}
        assert method == "startScan"
        scan_calls.append(method)
        return {}

    app = FastAPI()
    app.include_router(metadata_edit_router)
    lib = SimpleNamespace(NAVIDROME_MUSIC_DIR=music, DATA_DIR=tmp_path / "data", api_call=fake_api_call)
    app.dependency_overrides[get_librarian] = lambda: lib
    return TestClient(app), files, release, scan_calls


def test_mb_apply_partial_release_honors_empty_album_fields(mb_album_api):
    client, files, release, scan_calls = mb_album_api
    preview = client.get("/api/metadata-edit/album/album/musicbrainz-diff", params={"release_mbid": release["id"]})
    assert preview.status_code == 200
    assert [row["matched"] for row in preview.json()["track_diffs"]] == [True, True]
    result = client.post("/api/metadata-edit/album/album/musicbrainz-apply", json={
        "release_mbid": release["id"],
        "selected_album_fields": [],
        "selected_track_fields": ["mb_recording_id", "track_number"],
    })
    assert result.status_code == 200
    assert result.json()["updated_files"] == 2
    assert len(scan_calls) == 1
    first, third = (read_file_tags(path) for path in files)
    assert first["mb_recording_id"] == "recording-1"
    assert third["mb_recording_id"] == "recording-3"
    assert third["track_number"] == "3"
    assert third["album"] == "Keep this album title"


@pytest.mark.parametrize("selections", [{}, {"selected_album_fields": [], "selected_track_fields": []}])
def test_mb_apply_defaults_and_empty_selections_are_noops(mb_album_api, selections):
    client, files, release, scan_calls = mb_album_api
    before = [path.read_bytes() for path in files]
    result = client.post("/api/metadata-edit/album/album/musicbrainz-apply", json={
        "release_mbid": release["id"], **selections,
    })
    assert result.status_code == 200
    assert result.json()["updated_files"] == 0
    assert result.json()["scan_triggered"] is False
    assert not scan_calls
    assert [path.read_bytes() for path in files] == before


def test_mb_apply_album_only_does_not_write_track_tags(mb_album_api):
    client, files, release, _ = mb_album_api
    result = client.post("/api/metadata-edit/album/album/musicbrainz-apply", json={
        "release_mbid": release["id"],
        "selected_album_fields": ["album"],
        "selected_track_fields": [],
    })
    assert result.status_code == 200
    assert result.json()["updated_files"] == 2
    third = read_file_tags(files[1])
    assert third["album"] == release["title"]
    assert third["title"] == "Third"
    assert third["track_number"] == "3"
    assert third["mb_recording_id"] == ""


def test_mb_apply_refuses_all_writes_if_one_track_is_ambiguous(mb_album_api, monkeypatch):
    client, files, release, scan_calls = mb_album_api
    write_file_tags(files[1], {"title": "Unrelated recording", "track_number": "2"})
    release["media"][0]["tracks"].pop()  # counts now agree; one owned track is still incompatible
    before = [path.read_bytes() for path in files]

    def unexpected_cover_fetch(_mbid):
        pytest.fail("Refused apply must not fetch or write cover art")

    monkeypatch.setattr("app.api.metadata_edit.fetch_caa_covers", unexpected_cover_fetch)
    result = client.post("/api/metadata-edit/album/album/musicbrainz-apply", json={
        "release_mbid": release["id"],
        "selected_album_fields": ["album"],
        "selected_track_fields": ["mb_recording_id"],
        "update_cover": True,
    })
    assert result.status_code == 409
    assert "1 of 2" in result.json()["detail"]
    assert not scan_calls
    assert [path.read_bytes() for path in files] == before
    assert not (files[0].parent / "cover.jpg").exists()


def test_mb_get_json_retries_transient_503_and_transport_errors(monkeypatch):
    import httpx
    from app.services.metadata_editor import _mb_get_json

    monkeypatch.setattr("app.services.metadata_editor.time.sleep", lambda _s: None)
    monkeypatch.setattr("app.services.metadata_editor.musicbrainz_lane", lambda: SimpleNamespace(acquire=lambda **_k: None))

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("transient reset", request=request)
        if calls == 2:
            return httpx.Response(503, text="rate limited", request=request)
        return httpx.Response(200, json={"recordings": [{"id": "rec-1"}]}, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        data = _mb_get_json("https://musicbrainz.org/ws/2/recording", {"query": "test"}, client=mock_client, backoff_seconds=0.0)

    assert calls == 3
    assert data == {"recordings": [{"id": "rec-1"}]}


def test_metadata_editor_merges_split_navidrome_albums(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.dependencies import get_librarian
    from app.api.metadata_edit import router as metadata_edit_router

    music_root = tmp_path / "music"
    album_dir = music_root / "Groupe RTD" / "The Dancing Devils of Djibouti"
    f1 = _make_minimal_mp3(album_dir / "01 - Track One.mp3")
    f2 = _make_minimal_mp3(album_dir / "02 - Track Two.mp3")
    f3 = _make_minimal_mp3(album_dir / "03 - Track Three.mp3")
    write_file_tags(f1, {"title": "Track One", "track_number": "1"})
    write_file_tags(f2, {"title": "Track Two", "track_number": "2"})
    write_file_tags(f3, {"title": "Track Three", "track_number": "3"})

    class FakeLibrarian:
        NAVIDROME_MUSIC_DIR = str(music_root)
        DATA_DIR = str(tmp_path / "data")

        def api_call(self, method, **params):
            if method == "getAlbum" and params.get("id") == "alb-primary":
                return {
                    "album": {
                        "id": "alb-primary",
                        "name": "The Dancing Devils of Djibouti",
                        "artist": "Groupe RTD",
                        "song": [
                            {"id": "s2", "track": 2, "discNumber": 1, "duration": 200, "path": str(f2.relative_to(music_root))},
                            {"id": "s3", "track": 3, "discNumber": 1, "duration": 210, "path": str(f3.relative_to(music_root))},
                        ],
                    }
                }
            if method == "getAlbum" and params.get("id") == "alb-split":
                return {
                    "album": {
                        "id": "alb-split",
                        "name": "The Dancing Devils of Djibouti",
                        "artist": "Groupe RTD",
                        "song": [
                            {"id": "s1", "track": 1, "discNumber": 1, "duration": 190, "path": str(f1.relative_to(music_root))},
                        ],
                    }
                }
            return {}

    monkeypatch.setattr(
        "app.api.metadata_edit.owned_view",
        lambda _lib: SimpleNamespace(data=SimpleNamespace(album_id_map={"alb-split": "alb-primary"})),
    )

    app = FastAPI()
    app.include_router(metadata_edit_router)
    app.dependency_overrides[get_librarian] = lambda: FakeLibrarian()
    client = TestClient(app)

    resp = client.get("/api/metadata-edit/album/alb-primary")
    assert resp.status_code == 200
    tracks = resp.json()["tracks"]
    assert [t["song_id"] for t in tracks] == ["s1", "s2", "s3"]
    assert [t["track_number"] for t in tracks] == ["1", "2", "3"]


def test_mb_apply_writes_tags_when_track_durations_do_not_align(mb_album_api):
    client, files, release, _scan_calls = mb_album_api
    # Give MusicBrainz tracks lengths that differ significantly from the owned tracks.
    release["media"][0]["tracks"][0]["length"] = 240_000  # 240s vs owned
    release["media"][0]["tracks"][1]["length"] = 300_000
    release["media"][0]["tracks"][2]["length"] = 180_000

    result = client.post("/api/metadata-edit/album/album/musicbrainz-apply", json={
        "release_mbid": release["id"],
        "selected_album_fields": ["album", "mb_release_id"],
        "selected_track_fields": ["title", "mb_recording_id"],
        "update_cover": False,
    })
    assert result.status_code == 200
    payload = result.json()
    assert payload["ok"] is True
    assert payload["updated_files"] == 2
    assert "duration_mismatch_count" in payload
    assert read_file_tags(files[0])["mb_release_id"] == release["id"]


def test_mb_diff_matches_typographic_punctuation_variants():
    owned = [
        _local_track("Raga Kaan Ka'Eegtow (You Are the One I Love)", "1"),
        _local_track("Halkaasad Dhigi Magtiisa (That's Where You'll Leave His Reward)", "2"),
        _local_track('Part 1 - "Intro"...', "3"),
    ]
    release = _mb_release(
        "Raga Kaan Ka\u2019Eegtow (You Are the One I Love)",
        "Halkaasad Dhigi Magtiisa (That\u2019s Where You\u2019ll Leave His Reward)",
        "Part 1 \u2013 \u201cIntro\u201d\u2026",
    )
    diff = build_mb_album_diff(owned, release)
    assert [row["matched"] for row in diff["track_diffs"]] == [True, True, True]


def test_metadata_editor_recovers_when_navidrome_changes_album_id_after_edit(tmp_path: Path, monkeypatch):
    from integrations.navidrome.client import NavidromeAPIError

    music_root = tmp_path / "music"
    track_path = _make_minimal_mp3(music_root / "Noori" / "Beja Power" / "01.mp3")
    current_album_id = {"id": "alb-old"}

    def fake_api_call(method: str, **params):
        if method == "getAlbum":
            if params["id"] != current_album_id["id"]:
                raise NavidromeAPIError(70, "Album not found")
            return {
                "album": {
                    "id": current_album_id["id"],
                    "name": "Beja Power",
                    "artist": "Noori & His Dorpa Band",
                    "song": [{"id": "s1", "path": "Noori/Beja Power/01.mp3", "title": "Al Amal"}],
                }
            }
        if method == "getSong" and params["id"] == "s1":
            return {"song": {"id": "s1", "albumId": current_album_id["id"], "path": "Noori/Beja Power/01.mp3"}}
        if method == "startScan":
            # Navidrome recomputes the album ID when MBID / album tags change.
            current_album_id["id"] = "alb-new"
            return {"scanStatus": {"scanning": True}}
        raise AssertionError(f"Unexpected method {method}")

    monkeypatch.setattr("app.api.metadata_edit.owned_view", lambda _lib: SimpleNamespace(data=None))
    fake_lib = SimpleNamespace(
        NAVIDROME_MUSIC_DIR=music_root,
        DATA_DIR=tmp_path / "data",
        api_call=fake_api_call,
    )
    app = FastAPI()
    app.include_router(metadata_edit_router)
    app.dependency_overrides[get_librarian] = lambda: fake_lib
    client = TestClient(app)

    save_res = client.post(
        "/api/metadata-edit/album/alb-old",
        json={"mb_release_id": "d2c1ed36-f579-46e4-a58b-d73c0b37d662", "tracks": []},
    )
    assert save_res.status_code == 200
    assert current_album_id["id"] == "alb-new"

    # Reloading with the stale album ID must recover via getSong -> albumId instead of 404.
    reload_res = client.get("/api/metadata-edit/album/alb-old")
    assert reload_res.status_code == 200
    body = reload_res.json()
    assert body["album_id"] == "alb-new"
    assert body["can_revert_metadata"] is True
    assert body["mb_release_id"] == "d2c1ed36-f579-46e4-a58b-d73c0b37d662"

    # Reverting via the new album ID must still find the snapshot recorded under alb-old.
    revert_res = client.post("/api/metadata-edit/album/alb-new/revert")
    assert revert_res.status_code == 200
    assert read_file_tags(track_path)["mb_release_id"] == ""


def test_fetch_caa_covers_prefers_1200_thumbnail_and_download_respects_deadline(monkeypatch):
    import httpx
    from app.services.metadata_editor import download_cover_bytes, fetch_caa_covers

    def caa_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "images": [
                    {
                        "id": "1",
                        "front": True,
                        "types": ["Front"],
                        "image": "https://coverartarchive.org/release/abc/full.png",
                        "thumbnails": {
                            "1200": "https://coverartarchive.org/release/abc/1200.jpg",
                            "500": "https://coverartarchive.org/release/abc/500.jpg",
                        },
                    }
                ]
            },
            request=request,
        )

    with httpx.Client(transport=httpx.MockTransport(caa_handler)) as mock_client:
        covers = fetch_caa_covers("d2c1ed36-f579-46e4-a58b-d73c0b37d662", client=mock_client)
    assert covers[0]["image_url"] == "https://coverartarchive.org/release/abc/1200.jpg"
    assert covers[0]["thumbnail_url"] == "https://coverartarchive.org/release/abc/500.jpg"

    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"\xff\xd8\xff"
            yield b"\x00" * 10

    def slow_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=SlowStream(), request=request)

    ticks = iter([0.0, 25.0])
    monkeypatch.setattr("app.services.metadata_editor.time.monotonic", lambda: next(ticks))
    with httpx.Client(transport=httpx.MockTransport(slow_handler)) as mock_client:
        with pytest.raises(httpx.ReadTimeout):
            download_cover_bytes("https://coverartarchive.org/release/abc/1200.jpg", max_seconds=20.0, client=mock_client)


def test_custom_release_mapping_and_exclusion(mb_album_api):
    client, files, release, scans = mb_album_api
    release["media"][0]["tracks"][1]["recording"]["isrcs"] = ["USABC1234567"]
    base = "/api/metadata-edit/album/album"
    request = {"release_mbid": release["id"], "track_mapping": {"1": "track-2"}, "excluded_song_ids": ["3"]}
    before = files[1].read_bytes()
    diff = client.post(base + "/musicbrainz-diff", json=request).json()
    assert [t["title"] for t in diff["release_tracks"]] == ["First", "Second", "Third"]
    assert diff["track_diffs"][0]["manual"] and diff["track_diffs"][0]["mb_track_id"] == "track-2"
    assert diff["track_diffs"][1]["excluded"]
    assert not scans
    request.update(selected_album_fields=["album"], selected_track_fields=["title", "mb_track_id", "isrc"])
    result = client.post(base + "/musicbrainz-apply", json=request)
    assert result.json()["updated_files"] == 1 and len(scans) == 1
    tags = read_file_tags(files[0])
    assert tags["title"] == "Second" and tags["album"] == release["title"]
    assert tags["mb_track_id"] == "track-2" and tags["isrc"] == "USABC1234567"
    assert files[1].read_bytes() == before


@pytest.mark.parametrize(("mapping", "excluded"), [
    ({"1": "track-3"}, []), ({"1": "missing"}, []), ({"4": "track-2"}, []),
    ({"1": "track-1"}, ["1"]), ({}, ["unknown"]), ({"1": "track-2", "3": "track-2"}, []),
])
def test_invalid_mapping_rejects_before_writes(mb_album_api, mapping, excluded):
    client, files, release, scans = mb_album_api
    before = [path.read_bytes() for path in files]
    response = client.post("/api/metadata-edit/album/album/musicbrainz-apply", json={
        "release_mbid": release["id"], "track_mapping": mapping, "excluded_song_ids": excluded,
        "selected_album_fields": ["album"], "selected_track_fields": ["title"],
    })
    assert response.status_code == 409
    assert not scans and before == [path.read_bytes() for path in files]


def test_history_scoped_paged_and_restorable_after_undo(mb_album_api):
    client, files, _, scans = mb_album_api
    base = "/api/metadata-edit/album/album"
    for title in ("Edit A", "Edit B"):
        assert client.post(base, json={"album": title}).is_success
    latest = client.get(base + "/history?limit=1").json()["revisions"]
    assert len(latest) == 1 and latest[0]["file_count"] == 2
    first, = client.get(base + "/history", params={"before": latest[0]["id"]}).json()["revisions"]
    detail = f"/history/{first['id']}"
    assert client.get(base + detail).json()["files"][0]["tags"]["album"] == "Keep this album title"
    assert client.post("/api/metadata-edit/album/other" + detail + "/restore").status_code == 404
    assert client.get("/api/metadata-edit/song/album" + detail).status_code == 404
    assert client.post(base + detail + "/restore").json()["restored_files"] == 2
    assert all(read_file_tags(path)["album"] == "Keep this album title" for path in files)
    assert client.post(base + "/revert").is_success
    assert all(read_file_tags(path)["album"] == "Edit B" for path in files)
    assert len(client.get(base + "/history").json()["revisions"]) == 3
    assert len(scans) == 4


def test_history_restore_rejects_foreign_paths_before_writing(mb_album_api, tmp_path):
    client, files, _, scans = mb_album_api
    store = MetadataSnapshotStore(tmp_path / "data" / "metadata_edit_snapshots.db")
    store.save_snapshot("album:album", {"files": [
        {"relative_path": "Album/1.mp3", "tags": {"title": "Wrong"}},
        {"relative_path": "../outside.mp3", "tags": {"title": "Wrong"}},
    ]})
    assert client.post("/api/metadata-edit/album/album/history/1/restore").status_code == 409
    assert read_file_tags(files[0])["title"] == "First" and not scans


def test_song_history_restore_survives_reopen(tmp_path):
    music = tmp_path / "music"
    path = _make_minimal_mp3(music / "Song.mp3")

    def open_client():
        app = FastAPI()
        app.include_router(metadata_edit_router)
        lib = SimpleNamespace(NAVIDROME_MUSIC_DIR=music, DATA_DIR=tmp_path / "data",
                              api_call=lambda *args, **kwargs: {"song": {"path": "Song.mp3"}})
        app.dependency_overrides[get_librarian] = lambda: lib
        return TestClient(app)

    base = "/api/metadata-edit/song/solo"
    assert open_client().post(base, json={"title": "Edited"}).is_success
    client = open_client()
    revision, = client.get(base + "/history").json()["revisions"]
    assert client.post(f"{base}/history/{revision['id']}/restore").is_success
    assert read_file_tags(path)["title"] == "Original Title"
    assert client.post(base + "/revert").is_success
    assert read_file_tags(path)["title"] == "Edited"
