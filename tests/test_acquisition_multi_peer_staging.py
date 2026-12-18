"""Focused safety and aggregation tests for multi-peer staging and live progress."""
from __future__ import annotations

import os

from acquisition import completion, multi_peer_staging, status_service
from acquisition.progress_snapshots import ProgressSnapshots


def test_multi_peer_staging_assembles_tracks_from_two_peer_folders(tmp_path):
    downloads = tmp_path / "downloads"
    dir_a = downloads / "Album_PeerA"
    dir_b = downloads / "Album_PeerB"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)

    f1 = dir_a / "01 - Intro.flac"
    f2 = dir_b / "02 - Main.flac"
    f1.write_bytes(b"a" * 1024)
    f2.write_bytes(b"b" * 2048)

    candidate = {
        "username": "peerA",
        "folder": "Album_PeerA",
        "multi_peer": True,
        "peer_folders": {"peera": "Album_PeerA", "peerb": "Album_PeerB"},
        "files": [
            {"filename": "Album_PeerA/01 - Intro.flac", "size": 1024},
            {"filename": "Album_PeerB/02 - Main.flac", "size": 2048, "peer_override": "peerB"},
        ],
    }

    result = multi_peer_staging.inspect_multi_peer_album(downloads, candidate)
    staged = result["path"]
    assert staged is not None
    assert result["diagnostics"]["multi_peer_assembled"] is True
    assert staged.parent == downloads.resolve()
    matched = completion.match_completed_album_files(staged, candidate)
    assert matched is not None
    assert set(matched.keys()) == {"01 - Intro.flac", "02 - Main.flac"}


def test_multi_peer_staging_refuses_symlinks_and_unassigned_tracks(tmp_path):
    downloads = tmp_path / "downloads"
    outside = tmp_path / "outside"
    downloads.mkdir()
    outside.mkdir()

    # 1. Symlink download root refused.
    link_root = tmp_path / "link_downloads"
    os.symlink(downloads, link_root)
    candidate = {
        "username": "peerA",
        "folder": "AlbumA",
        "multi_peer": True,
        "files": [{"filename": "AlbumA/01 - Intro.flac", "size": 100}],
    }
    res_link = multi_peer_staging.inspect_multi_peer_album(link_root, candidate)
    assert res_link["path"] is None
    assert res_link["diagnostics"]["reason"] == "symlink_download_root_rejected"

    # 2. Symlink peer folder refused.
    real_folder = outside / "AlbumA"
    real_folder.mkdir()
    (real_folder / "01 - Intro.flac").write_bytes(b"x" * 100)
    os.symlink(real_folder, downloads / "AlbumA")
    res_folder = multi_peer_staging.inspect_multi_peer_album(downloads, candidate)
    assert res_folder["path"] is None
    assert "symlink_folder_rejected" in str(res_folder["diagnostics"])

    # 3. Unassigned track blocks completion.
    cand_unassigned = {
        "username": "peerA",
        "folder": "AlbumA",
        "multi_peer": True,
        "files": [{"filename": "AlbumA/01 - Intro.flac", "size": 100, "unassigned": True}],
    }
    res_unassigned = multi_peer_staging.inspect_multi_peer_album(downloads, cand_unassigned)
    assert res_unassigned["path"] is None
    assert res_unassigned["diagnostics"]["reason"] == "unassigned_tracks_remaining"


def test_clean_multi_peer_sources_scopes_each_peer_and_skips_unassigned(tmp_path):
    cleaned_peers = []

    def fake_clean(_root, cand, _url, _hdrs, *, retained=None):
        cleaned_peers.append((cand["username"], cand["folder"], len(cand["files"])))
        return True

    candidate = {
        "username": "peerA",
        "folder": "AlbumA",
        "multi_peer": True,
        "peer_folders": {"peera": "AlbumA", "peerb": "AlbumB"},
        "files": [
            {"filename": "AlbumA/01 - A.flac", "size": 1000},
            {"filename": "AlbumB/02 - B.flac", "size": 2000, "peer_override": "peerB"},
            {"filename": "AlbumA/03 - C.flac", "size": 3000, "unassigned": True},
        ],
    }
    ok = multi_peer_staging.clean_multi_peer_sources(
        tmp_path, candidate, "http://slskd", {}, clean_single_source=fake_clean
    )
    assert ok is True
    assert cleaned_peers == [("peerA", "AlbumA", 1), ("peerB", "AlbumB", 1)]


def test_live_download_progress_aggregates_bytes_and_speed_across_all_peers():
    now_box = [100.0]
    snapshots = ProgressSnapshots()
    job = {
        "artist": "Artist",
        "album": "Album",
        "artist_key": "artist",
        "album_key": "album",
        "candidate": {
            "username": "peerA",
            "folder": "AlbumA",
            "multi_peer": True,
            "files": [
                {"filename": "AlbumA/01 - One.flac", "size": 1000},
                {"filename": "AlbumB/02 - Two.flac", "size": 1000, "peer_override": "peerB"},
                {"filename": "AlbumA/03 - Three.flac", "size": 1000, "unassigned": True},
            ],
        },
    }
    transfers_by_peer = {
        "peerA": [{"filename": "AlbumA/01 - One.flac", "state": "InProgress", "size": 1000, "bytesTransferred": 500}],
        "peerB": [{"filename": "AlbumB/02 - Two.flac", "state": "Succeeded", "size": 1000, "bytesTransferred": 1000}],
    }
    services = {
        "slskd_config": lambda: ("http://slskd", "key", {}),
        "download_transfer_files": lambda _u, _h, peer: transfers_by_peer.get(peer, []),
        "monotonic": lambda: now_box[0],
        "music_key": lambda s: str(s).casefold(),
        "progress_snapshots": snapshots,
    }

    p1 = status_service.live_download_progress(job, services=services)
    assert p1["available"] is True
    assert p1["multi_peer"] is True
    assert p1["active_peers"] == ["peerA", "peerB"]
    assert p1["total_tracks"] == 3
    assert p1["completed_tracks"] == 1
    assert p1["unassigned_tracks"] == 1
    # 500 + 1000 = 1500 out of 3000 bytes -> 50.0%
    assert p1["percent"] == 50.0

    # Advance 2 seconds and add 400 bytes on peerA -> speed = 200 B/s.
    now_box[0] = 102.0
    transfers_by_peer["peerA"][0]["bytesTransferred"] = 900
    p2 = status_service.live_download_progress(job, services=services)
    assert p2["speed_bytes_per_second"] == 200
    assert p2["percent"] == 63.3


def test_multi_peer_staging_handles_glob_chars_and_skipped_tracks(tmp_path):
    downloads = tmp_path / "downloads"
    nested = downloads / "nested" / "Album [FLAC]"
    nested.mkdir(parents=True)
    (nested / "01 - Intro.flac").write_bytes(b"a" * 100)

    candidate = {
        "username": "peerA",
        "folder": "Album [FLAC]",
        "multi_peer": True,
        "peer_folders": {"peera": "Album [FLAC]"},
        "files": [
            {"filename": "Album [FLAC]/01 - Intro.flac", "size": 100},
            {"filename": "Album [FLAC]/02 - Skipped.flac", "size": 200, "skipped": True},
        ],
    }

    result = multi_peer_staging.inspect_multi_peer_album(downloads, candidate)
    assert result["path"] == nested.resolve()
    assert result["diagnostics"]["multi_peer_assembled"] is False
    assert result["diagnostics"]["file_count"] == 1
