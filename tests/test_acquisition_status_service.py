"""Direct tests for acquisition status transitions and download monitoring."""

import json
import threading
from functools import partial
from unittest.mock import Mock

import pytest

from acquisition.progress_snapshots import ProgressSnapshots
from acquisition.state import list_jobs, save_job, update_status
from acquisition.status_service import get_acquisition_status, live_download_progress
from discovery.store import init_discovery_db


@pytest.fixture
def status_store(tmp_path):
    path = tmp_path / "discovery.sqlite3"
    clock = Mock(return_value=123.0)
    persistence = {
        "init": partial(init_discovery_db, path),
        "db_path": path,
        "music_key": str.casefold,
        "clock": clock,
    }
    transition_lock = threading.Lock()
    read = partial(list_jobs, services=persistence)
    save = partial(save_job, services=persistence)

    def is_dismissed(artist, album):
        assert transition_lock.locked()
        return any(
            job["artist"] == artist and job["album"] == album and job["status"] == "dismissed"
            for job in read()
        )

    feedback_rows = Mock(return_value=[{
        "scope": "album",
        "status": "for_me",
        "artist_key": "artist",
        "album_key": "album",
        "metadata": {"lens": "deep cuts"},
    }])
    return read, {
        "transition_lock": transition_lock,
        "is_dismissed": Mock(side_effect=is_dismissed),
        "save_job": Mock(wraps=save),
        "feedback_rows": feedback_rows,
        "save_feedback": Mock(),
        "music_key": str.casefold,
        "clock": clock,
    }


def test_update_status_persists_and_mirrors_for_me(status_store):
    read, services = status_store

    assert update_status("Artist", "Album", "downloading", {"file_count": 2}, services=services)
    details = {"status": "downloading", "updated_at": 123.0, "file_count": 2}
    assert read()[0]["details"] == details
    services["save_feedback"].assert_called_once_with(
        "album", "Artist", "Album", "for_me", {"lens": "deep cuts", "auto_acquisition": details}
    )


def test_update_status_refuses_to_overwrite_dismissed_job(status_store):
    read, services = status_store
    services["save_job"]("Artist", "Album", "dismissed")
    services["save_job"].reset_mock()

    assert update_status("Artist", "Album", "downloading", services=services) is False
    assert read()[0]["status"] == "dismissed"
    services["is_dismissed"].assert_called_once_with("Artist", "Album")
    services["save_job"].assert_not_called()
    services["feedback_rows"].assert_not_called()


def test_update_status_keeps_success_when_feedback_write_fails(status_store):
    read, services = status_store
    services["save_feedback"].side_effect = OSError("feedback unavailable")

    assert update_status("Artist", "Album", "downloading", services=services)
    assert read()[0]["status"] == "downloading"
    services["save_feedback"].assert_called_once()


def test_update_status_reports_failed_transaction_and_skips_feedback(status_store):
    read, services = status_store
    services["save_job"].side_effect = OSError("store unavailable")

    assert update_status("Artist", "Album", "downloading", services=services) is False
    assert read() == []
    services["feedback_rows"].assert_not_called()


def test_live_progress_counts_retained_tracks_without_inflating_speed():
    services = {
        "slskd_config": Mock(return_value=("http://slskd", "test-key", {})),
        "download_transfer_files": Mock(side_effect=[
            [{"filename": "Album/02.flac", "state": "InProgress", "bytesTransferred": 20}],
            [{"filename": "Album/02.flac", "state": "InProgress", "bytesTransferred": 60}],
            OSError("transfer lookup unavailable"),
        ]),
        "monotonic": Mock(side_effect=[1.0, 3.0]),
        "music_key": str.casefold,
        "progress_snapshots": ProgressSnapshots(),
    }
    job = {"artist": "Artist", "album": "Album", "candidate": {"username": "Peer", "files": [
        {"filename": "Album/01.flac", "size": 100, "retained": True},
        {"filename": "Album/02.flac", "size": 100},
    ]}}

    first = live_download_progress(job, services=services)
    assert first["percent"] == 60.0
    assert first["speed_bytes_per_second"] is None
    services["download_transfer_files"].assert_called_once_with(
        "http://slskd", {"X-API-KEY": "test-key"}, "Peer"
    )

    second = live_download_progress(job, services=services)
    for key, expected in {
        "available": True, "total_tracks": 2, "completed_tracks": 1, "remaining_tracks": 1,
        "percent": 80.0, "total_size_bytes": 200, "remaining_size_bytes": 40,
        "speed_bytes_per_second": 20, "main_peer": "Peer", "fallback_count": 0,
        "auto_switch_enabled": True,
    }.items():
        assert second[key] == expected
    assert len(second["tracks"]) == 2
    assert live_download_progress(job, services=services) == {
        "available": False, "total_tracks": 2, "completed_tracks": 1, "remaining_tracks": 1,
        "percent": None, "speed_bytes_per_second": None,
    }


def test_status_resumes_only_one_eligible_monitor_and_hides_private_state():
    job = {
        "artist": "Artist", "album": "Été", "artist_key": "artist", "album_key": "été",
        "status": "downloading", "details": {"message": "downloading"},
        "candidate": {"username": "Peer", "files": [{"filename": "01.flac"}]},
        "settings": {"slskd_downloads_path": "/downloads"},
    }
    dismissed = {**job, "album": "Dismissed", "album_key": "dismissed", "status": "dismissed"}
    no_inventory = {**job, "album": "Other", "album_key": "other", "candidate": {}}
    thread = Mock()
    progress = {"available": True, "percent": 50.0}
    services = {
        "list_jobs": lambda: [job, dismissed, no_inventory],
        "active": set(),
        "import_lock": threading.Lock(),
        "watcher_entry": Mock(),
        "live_progress": Mock(side_effect=lambda item: progress if item is job else None),
        "thread_factory": Mock(return_value=thread),
    }

    response = get_acquisition_status(services=services)
    assert "Été" in response
    assert json.loads(response) == {"ok": True, "acquisitions": [
        {"artist": "Artist", "album": "Été", "status": "downloading",
         "details": {"message": "downloading", "live_progress": progress}},
        {"artist": "Artist", "album": "Other", "status": "downloading",
         "details": {"message": "downloading"}},
    ]}
    assert job["details"] == {"message": "downloading"}
    assert get_acquisition_status(services=services) == response
    assert services["active"] == {("artist", "été")}
    services["thread_factory"].assert_called_once_with(
        target=services["watcher_entry"],
        args=("Artist", "Été", job["candidate"], job["settings"], ("artist", "été")),
        name="navidrome-import-recovery",
        daemon=True,
    )
    thread.start.assert_called_once_with()
    assert all(call.args[0] is not dismissed for call in services["live_progress"].call_args_list)


def test_status_releases_active_identity_when_recovery_thread_start_fails():
    job = {
        "artist": "Artist", "album": "Album", "artist_key": "artist", "album_key": "album",
        "status": "downloading", "details": {},
        "candidate": {"username": "Peer", "files": [{"filename": "01.flac"}]},
        "settings": {},
    }
    thread = Mock()
    thread.start.side_effect = RuntimeError("can't start new thread")
    services = {
        "list_jobs": lambda: [job],
        "active": set(),
        "import_lock": threading.Lock(),
        "watcher_entry": Mock(),
        "live_progress": Mock(return_value=None),
        "thread_factory": Mock(return_value=thread),
    }

    with pytest.raises(RuntimeError, match="can't start new thread"):
        get_acquisition_status(services=services)
    assert services["active"] == set()


def test_live_progress_isolates_helper_error_and_skips_inactive_peers():
    polled = []

    def fetch(_url, _headers, peer):
        polled.append(peer)
        if peer == "badHelper":
            raise RuntimeError("peer timeout")
        return [{"filename": "01.flac", "state": "InProgress", "size": 100, "bytesTransferred": 50}]

    job = {
        "artist": "Artist", "album": "Album", "artist_key": "artist", "album_key": "album",
        "candidate": {
            "username": "Main",
            "files": [
                {"filename": "01.flac", "size": 100},
                {"filename": "02.flac", "size": 100, "peer_override": "badHelper"},
                {"filename": "03.flac", "size": 100, "peer_override": "skippedPeer", "skipped": True},
                {"filename": "04.flac", "size": 100, "peer_override": "unassignedPeer", "unassigned": True},
            ],
        },
    }
    services = {
        "slskd_config": lambda: ("http://slskd", "key", {}),
        "download_transfer_files": fetch,
        "monotonic": lambda: 10.0,
        "music_key": str.casefold,
        "progress_snapshots": ProgressSnapshots(),
    }

    progress = live_download_progress(job, services=services)
    assert progress["available"] is True
    assert set(polled) == {"Main", "badHelper"}
    assert progress["percent"] == 16.7
