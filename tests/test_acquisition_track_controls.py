"""Focused tests for per-track download controls and slow-track auto-switch."""
from __future__ import annotations

import threading

from acquisition import status_service, track_controls
from acquisition.progress_snapshots import ProgressSnapshots


class _FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeHTTP:
    def __init__(self, runtime=None):
        self.runtime = runtime
        self.posts = []
        self.deletes = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, json))
        return _FakeResponse(200)

    def delete(self, url, params=None, headers=None, timeout=None):
        self.deletes.append((url, params))
        if self.runtime:
            for rows in self.runtime._tracked.values():
                for row in rows:
                    if url.endswith("/" + row["id"]):
                        row["state"] = "Completed, Cancelled"
        return _FakeResponse(200)


class _FakeRuntime:
    def __init__(self, jobs, tracked_by_peer=None):
        self.transition_lock = threading.RLock()
        self.slow_track_tracker = track_controls.SlowTrackTracker()
        self.auto_switch_enabled = True
        self._jobs = jobs
        self._tracked = tracked_by_peer or {}
        self.saved = []

    def list_jobs(self):
        return self._jobs

    def slskd_config(self):
        return "http://slskd.local", "secret", "/downloads"

    def download_transfer_files(self, base_url, headers, username):
        return list(self._tracked.get(username, []))

    def save_job(self, artist, album, status, details=None, candidate=None, settings=None):
        self.saved.append((artist, album, status, candidate))
        for job in self._jobs:
            if job["artist"] == artist and job["album"] == album:
                job["status"] = status
                job["details"] = details or {}
                job["candidate"] = candidate


def test_slow_track_tracker_grace_and_auto_switch_trigger():
    tracker = track_controls.SlowTrackTracker()

    # Within 10s grace period: never slow, never triggers
    slow, rem, trig = tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=10_000, now=100.0, auto_switch_enabled=True)
    assert (slow, rem, trig) == (0, None, False)
    slow, rem, trig = tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=10_000, now=109.0, auto_switch_enabled=True)
    assert (slow, rem, trig) == (0, None, False)

    # Past grace period, still < 100 KB/s: slow countdown begins
    slow, rem, trig = tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=40_000, now=110.0, auto_switch_enabled=True)
    assert (slow, rem, trig) == (0, 10, False)
    slow, rem, trig = tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=40_000, now=116.0, auto_switch_enabled=True)
    assert (slow, rem, trig) == (6, 4, False)

    # At 10s below threshold: triggers once
    slow, rem, trig = tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=40_000, now=120.0, auto_switch_enabled=True)
    assert (slow, rem, trig) == (10, 0, True)

    # Does not double-trigger while in-flight
    _, _, trig2 = tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=40_000, now=121.0, auto_switch_enabled=True)
    assert trig2 is False


def test_slow_track_tracker_resets_when_speed_recovers():
    tracker = track_controls.SlowTrackTracker()
    tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=20_000, now=0.0, auto_switch_enabled=True)
    tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=20_000, now=12.0, auto_switch_enabled=True)
    slow, rem, trig = tracker.observe("a", "b", "01.flac", "peer1", is_active=True, speed_bps=200_000, now=15.0, auto_switch_enabled=True)
    assert (slow, rem, trig) == (0, None, False)


def test_swap_track_source_cancels_old_and_queues_new_peer():
    job = {
        "artist": "Portishead",
        "album": "Dummy",
        "artist_key": "portishead",
        "album_key": "dummy",
        "status": "downloading",
        "details": {},
        "settings": {},
        "candidate": {
            "username": "vinyl_ripper",
            "files": [
                {"filename": "Dummy/01 Mysterons.flac", "size": 1000},
                {"filename": "Dummy/02 Sour Times.flac", "size": 2000},
            ],
            "fallback_candidates": [
                {
                    "username": "flac_vault",
                    "has_free_upload_slot": True,
                    "queue_length": 0,
                    "upload_speed": 1_800_000,
                    "files": [
                        {"filename": "Portishead/01 Mysterons.flac", "size": 1000},
                        {"filename": "Portishead/02 Sour Times.flac", "size": 2000},
                    ],
                }
            ],
        },
    }
    tracked = {
        "vinyl_ripper": [
            {"id": "uuid-1", "filename": "Dummy/01 Mysterons.flac", "state": "InProgress", "averageSpeed": 30_000},
            {"id": "uuid-2", "filename": "Dummy/02 Sour Times.flac", "state": "InProgress", "averageSpeed": 900_000},
        ]
    }
    runtime = _FakeRuntime([job], tracked)
    http = _FakeHTTP(runtime)

    cands = track_controls.list_track_candidates(runtime, "Portishead", "Dummy", "01 mysterons.flac")
    assert cands["ok"] is True
    assert cands["candidates"][0]["username"] == "flac_vault"

    res = track_controls.swap_track_source(runtime, "Portishead", "Dummy", "01 mysterons.flac", http_client=http)
    assert res["ok"] is True
    assert res["peer"] == "flac_vault"
    assert len(http.deletes) == 1
    assert "uuid-1" in http.deletes[0][0]
    assert len(http.posts) == 1
    assert "flac_vault" in http.posts[0][0]
    assert job["candidate"]["files"][0]["peer_override"] == "flac_vault"
    assert "peer_override" not in job["candidate"]["files"][1]


def test_retry_and_skip_track():
    job = {
        "artist": "Portishead",
        "album": "Dummy",
        "artist_key": "portishead",
        "album_key": "dummy",
        "status": "downloading",
        "details": {},
        "settings": {},
        "candidate": {
            "username": "vinyl_ripper",
            "files": [{"filename": "Dummy/01 Mysterons.flac", "size": 1000}],
        },
    }
    runtime = _FakeRuntime([job], {"vinyl_ripper": [{"id": "uuid-1", "filename": "Dummy/01 Mysterons.flac"}]})
    http = _FakeHTTP(runtime)

    skip_res = track_controls.skip_track(runtime, "Portishead", "Dummy", "01 mysterons.flac", http_client=http)
    assert skip_res["ok"] is True
    assert job["candidate"]["files"][0]["skipped"] is True

    retry_res = track_controls.retry_track(runtime, "Portishead", "Dummy", "01 mysterons.flac", http_client=http)
    assert retry_res["ok"] is True
    assert job["candidate"]["files"][0]["skipped"] is False
    assert len(http.posts) == 1


def test_live_download_progress_includes_per_track_rows():
    job = {
        "artist": "Portishead",
        "album": "Dummy",
        "artist_key": "portishead",
        "album_key": "dummy",
        "status": "downloading",
        "candidate": {
            "username": "vinyl_ripper",
            "files": [
                {"filename": "Dummy/01 Mysterons.flac", "size": 1000, "retained": True},
                {"filename": "Dummy/02 Sour Times.flac", "size": 2000, "peer_override": "flac_vault"},
            ],
            "fallback_candidates": [{"username": "backup_peer"}],
        },
    }

    def fake_transfers(base_url, headers, username):
        if username == "flac_vault":
            return [{"id": "u2", "filename": "Portishead/02 Sour Times.flac", "state": "InProgress", "bytesTransferred": 1000, "averageSpeed": 500_000}]
        return []

    progress = status_service.live_download_progress(job, services={
        "slskd_config": lambda: ("http://slskd", "key", "/dl"),
        "download_transfer_files": fake_transfers,
        "monotonic": lambda: 50.0,
        "music_key": lambda s: str(s).casefold(),
        "progress_snapshots": ProgressSnapshots(),
        "slow_track_tracker": track_controls.SlowTrackTracker(),
        "auto_switch_enabled": True,
    })
    assert progress["available"] is True
    assert progress["main_peer"] == "vinyl_ripper"
    assert progress["fallback_count"] == 1
    assert len(progress["tracks"]) == 2
    assert progress["tracks"][0]["state"] == "done"
    assert progress["tracks"][1]["state"] == "downloading"
    assert progress["tracks"][1]["alt_peer"] is True
    assert progress["tracks"][1]["peer"] == "flac_vault"
