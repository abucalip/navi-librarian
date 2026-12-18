"""Direct tests for dismissal persistence and cleanup refusal."""

import json
import threading
from functools import partial
from unittest.mock import Mock

import pytest

from acquisition.cleanup import clean_acquisition_source
from acquisition.completion import safe_folder_name
from acquisition.dismiss_service import dismiss_acquisition
from acquisition.state import list_jobs, save_job
from discovery.store import init_discovery_db


@pytest.fixture
def dismissal(tmp_path):
    db_path = tmp_path / "discovery.sqlite3"
    download_root = tmp_path / "downloads"
    download_root.mkdir()
    lock = threading.Lock()

    def clean(root, candidate, base_url, headers):
        assert lock.locked()
        return clean_acquisition_source(
            root, candidate, base_url, headers,
            safe_folder_name=safe_folder_name,
            download_transfer_files=lambda *_: [],
            http_client=Mock(),
        )

    services = {
        "init": partial(init_discovery_db, db_path),
        "db_path": db_path,
        "music_key": str.casefold,
        "transition_lock": lock,
        "slskd_config": Mock(return_value=(
            "http://slskd", "test-key", {"slskd_downloads_path": download_root},
        )),
        "settings_defaults": {"slskd_downloads_path": tmp_path / "default"},
        "cancel_and_clean_source": Mock(wraps=clean),
        "clock": Mock(return_value=123.0),
    }
    return download_root, services


def test_dismiss_cleans_verified_files_before_persisting_and_is_idempotent(dismissal):
    root, services = dismissal
    folder = root / "Album"
    folder.mkdir()
    (folder / "01.flac").write_bytes(b"data")
    neighbor = root / "unrelated.flac"
    neighbor.write_bytes(b"keep")
    candidate = {
        "username": "peer",
        "folder": "Album",
        "files": [{"filename": "Album/01.flac", "size": 4}],
    }
    save_job(
        "Artist", "Album", "downloading", {"metadata": {"lens": "deep cuts"}},
        candidate=candidate, settings={"slskd_downloads_path": "old-downloads"}, services=services,
    )

    services["clock"].return_value = 456.0

    result = json.loads(dismiss_acquisition("ARTIST", "Album", services=services))

    assert result["ok"] and result["status"] == "dismissed"
    assert not folder.exists()
    assert neighbor.read_bytes() == b"keep"
    [job] = list_jobs(services=services)
    assert job["status"] == "dismissed"
    assert job["updated_at"] == 456.0
    assert job["details"] == {
        "metadata": {"lens": "deep cuts"},
        "status": "dismissed",
        "updated_at": 123.0,
        "dismissed_at": 456.0,
        "cleanup_confirmed": True,
    }
    assert job["candidate"] == candidate
    services["cancel_and_clean_source"].assert_called_once_with(
        root, candidate, "http://slskd", {"X-API-KEY": "test-key"}
    )

    repeat = json.loads(dismiss_acquisition("Artist", "Album", services=services))
    assert repeat["message"] == "Acquisition is already dismissed."
    assert services["cancel_and_clean_source"].call_count == 1


def test_dismiss_preserves_job_and_outside_files_when_cleanup_refuses(dismissal, tmp_path):
    root, services = dismissal
    outside = tmp_path / "outside"
    outside.mkdir()
    track = outside / "01.flac"
    track.write_bytes(b"keep")
    (root / "Album").symlink_to(outside, target_is_directory=True)
    save_job("Artist", "Album", "downloading", candidate={
        "username": "peer",
        "folder": "Album",
        "files": [{"filename": "Album/01.flac", "size": 4}],
    }, services=services)
    before = list_jobs(services=services)

    result = json.loads(dismiss_acquisition("Artist", "Album", services=services))

    assert result["ok"] is False
    assert "Could not safely cancel" in result["error"]
    assert list_jobs(services=services) == before
    assert track.read_bytes() == b"keep"
    services["cancel_and_clean_source"].assert_called_once()


@pytest.mark.parametrize(("status", "details"), [
    ("downloading", {}),
    ("retry_requested", {"expected_folder": "Album"}),
])
def test_dismiss_refuses_when_cleanup_required_but_inventory_missing(dismissal, status, details):
    _, services = dismissal
    save_job("Artist", "Album", status, details, services=services)
    before = list_jobs(services=services)

    result = json.loads(dismiss_acquisition("Artist", "Album", services=services))

    assert result["ok"] is False
    assert "source file inventory is missing" in result["error"]
    assert list_jobs(services=services) == before
    services["slskd_config"].assert_not_called()
    services["cancel_and_clean_source"].assert_not_called()


def test_dismiss_allows_job_without_inventory_when_cleanup_is_unnecessary(dismissal):
    _, services = dismissal
    save_job("Artist", "Album", "retry_requested", services=services)

    result = json.loads(dismiss_acquisition("Artist", "Album", services=services))

    assert result["ok"] is True
    [job] = list_jobs(services=services)
    assert job["status"] == "dismissed"
    services["slskd_config"].assert_not_called()
    services["cancel_and_clean_source"].assert_not_called()


def test_dismiss_keeps_candidate_inventory_when_details_or_settings_json_corrupt(dismissal):
    import sqlite3

    root, services = dismissal
    folder = root / "Album"
    folder.mkdir()
    (folder / "01.flac").write_bytes(b"data")
    candidate = {
        "username": "peer",
        "folder": "Album",
        "files": [{"filename": "Album/01.flac", "size": 4}],
    }
    save_job("Artist", "Album", "retry_requested", candidate=candidate, services=services)
    with sqlite3.connect(services["db_path"], timeout=10) as db:
        db.execute(
            "UPDATE discovery_acquisitions SET details_json='{bad', settings_json='[1,2]' "
            "WHERE artist_key='artist' AND album_key='album'"
        )
        db.commit()

    result = json.loads(dismiss_acquisition("Artist", "Album", services=services))

    assert result["ok"] is True
    assert not folder.exists()
    services["cancel_and_clean_source"].assert_called_once_with(
        root, candidate, "http://slskd", {"X-API-KEY": "test-key"}
    )
