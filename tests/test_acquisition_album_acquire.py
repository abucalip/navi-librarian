"""Direct coverage of album search and queue orchestration without the server."""

import json
from functools import partial
from threading import Lock
from unittest.mock import Mock, call

import httpx
import pytest

from acquisition import album_acquire
from acquisition.cleanup import clean_acquisition_source
from acquisition.completion import safe_folder_name
from acquisition.lifecycle import queue_failure_action
from acquisition.orchestration import queue_candidate_unless_dismissed


@pytest.fixture
def services(monkeypatch, tmp_path):
    monkeypatch.setattr(album_acquire.search_polling, "collect_search_responses", Mock(return_value={
        "search_id": "search-1",
        "search_attempts": [{"query": "Artist Album"}],
        "reported_response_count": 2,
        "reported_file_count": 2,
        "payload_by_peer": {"first": {"files": [{"filename": "Album/01.flac"}]}},
    }))
    candidates = [
        {
            "username": peer, "folder": folder, "clear_match": True,
            "files": [{"filename": f"{folder}/01.flac", "size": 4, "bitrate": 900}],
            "quality_summary": ["FLAC"], "upload_speed": 1000,
        }
        for peer, folder in (("first", "Album"), ("second", "Alternate"))
    ]
    return {
        "slskd_config": Mock(return_value=("http://slskd", "test", {})),
        "settings_defaults": {
            "quality_priority": "lossless", "slskd_downloads_path": tmp_path / "downloads",
        },
        "http_client": Mock(),
        "monotonic": Mock(),
        "sleep": Mock(),
        "new_search_id": Mock(return_value="search-1"),
        "extract_candidates": Mock(return_value=candidates),
        "path_match_diagnostics": Mock(return_value={"paths": 1}),
        "queue_candidate_unless_dismissed": Mock(),
        "queue_failure_action": queue_failure_action,
        "candidate_start_state": Mock(return_value=True),
        "cancel_and_clean_source": Mock(),
        "start_import_watcher": Mock(),
        "update_status": Mock(),
    }


def _acquire(services, *, auto_queue=True):
    return json.loads(album_acquire.acquire_album_impl(
        "Artist", "Album", '{"track_count": 1}', auto_queue, services=services,
    ))


def test_review_returns_candidates_without_queueing(services):
    result = _acquire(services, auto_queue=False)

    assert result["status"] == "review_required"
    assert result["search_id"] == "search-1"
    assert result["candidates"] == services["extract_candidates"].return_value
    assert services["extract_candidates"].call_args.kwargs["expected_track_count"] == 1
    services["queue_candidate_unless_dismissed"].assert_not_called()
    services["start_import_watcher"].assert_not_called()
    services["update_status"].assert_not_called()


def test_empty_search_persists_and_returns_match_diagnostics(services):
    services["extract_candidates"].return_value = []

    result = _acquire(services)

    assert result["status"] == "no_matches"
    assert result["peer_responses_seen"] == result["audio_files_seen"] == 1
    assert result["slskd_reported_response_count"] == result["slskd_reported_file_count"] == 2
    assert result["search_queries_attempted"] == [{"query": "Artist Album"}]
    assert result["path_diagnostics"] == {"paths": 1}
    persisted = services["update_status"].call_args.args
    assert persisted[:3] == ("Artist", "Album", "no_matches")
    assert persisted[3]["path_diagnostics"] == result["path_diagnostics"]
    services["queue_candidate_unless_dismissed"].assert_not_called()


def test_dismissed_album_never_enqueues_download(services):
    queue_source = Mock()
    transition_lock = Lock()

    def guarded_queue(artist, album, *_request):
        return queue_candidate_unless_dismissed(
            artist, album, transition_lock=transition_lock,
            is_dismissed=lambda *_: True, queue_source=queue_source,
        )

    services["queue_candidate_unless_dismissed"].side_effect = guarded_queue

    assert _acquire(services)["status"] == "dismissed"
    services["queue_candidate_unless_dismissed"].assert_called_once()
    queue_source.assert_not_called()
    services["candidate_start_state"].assert_not_called()
    services["start_import_watcher"].assert_not_called()


@pytest.mark.parametrize("queue_times_out", [False, True], ids=["unknown-start", "queue-timeout"])
def test_uncertain_queue_monitors_first_peer_without_queueing_fallback(services, queue_times_out):
    if queue_times_out:
        services["queue_candidate_unless_dismissed"].side_effect = httpx.ReadTimeout("queue timed out")
    else:
        services["candidate_start_state"].return_value = None

    result = _acquire(services)

    assert result["status"] == "queued_unconfirmed"
    assert result["source_username"] == "first"
    services["queue_candidate_unless_dismissed"].assert_called_once()
    services["cancel_and_clean_source"].assert_not_called()
    services["start_import_watcher"].assert_called_once()
    artist, album, candidate, settings, metadata = services["start_import_watcher"].call_args.args
    assert (artist, album, settings, metadata) == ("Artist", "Album", {}, {"track_count": 1})
    assert candidate["files"] == [{"filename": "Album/01.flac", "size": 4}]
    assert [peer["username"] for peer in candidate["fallback_candidates"]] == ["second"]


@pytest.mark.parametrize("status_code", [401, 403])
def test_fatal_queue_rejection_aborts_without_trying_another_peer(services, status_code):
    request = httpx.Request("POST", "http://slskd")
    response = httpx.Response(status_code, request=request)
    services["queue_candidate_unless_dismissed"].side_effect = httpx.HTTPStatusError(
        "queue denied", request=request, response=response,
    )

    result = _acquire(services)

    assert (result["ok"], result["status"], result["http_status"]) == (False, "slskd_error", status_code)
    assert services["update_status"].call_args.args[:3] == ("Artist", "Album", "slskd_error")
    services["queue_candidate_unless_dismissed"].assert_called_once()
    services["start_import_watcher"].assert_not_called()


@pytest.mark.parametrize("symlinked", [False, True], ids=["verified-folder", "symlink-escape"])
def test_source_switch_requires_safe_cleanup_before_second_queue(services, tmp_path, symlinked):
    root = services["settings_defaults"]["slskd_downloads_path"]
    root.mkdir()
    album_folder = root / "Album"
    if symlinked:
        outside = tmp_path / "outside"
        outside.mkdir()
        album_folder.symlink_to(outside, target_is_directory=True)
    else:
        album_folder.mkdir()
    track = album_folder / "01.flac"
    track.write_bytes(b"1234")

    services["candidate_start_state"].side_effect = [False, True]
    services["cancel_and_clean_source"].side_effect = partial(
        clean_acquisition_source, safe_folder_name=safe_folder_name,
        download_transfer_files=Mock(return_value=[]), http_client=services["http_client"],
    )
    events = Mock()
    events.attach_mock(services["queue_candidate_unless_dismissed"], "queue")
    events.attach_mock(services["cancel_and_clean_source"], "clean")
    events.attach_mock(services["start_import_watcher"], "watch")

    result = _acquire(services)

    assert events.mock_calls[0] == call.queue(
        "Artist", "Album", "http://slskd", {"X-API-KEY": "test"},
        "first", [{"filename": "Album/01.flac", "size": 4}],
    )
    assert events.mock_calls[1].args[0] == root
    if symlinked:
        assert result["status"] == "source_switch_failed"
        assert [entry[0] for entry in events.mock_calls] == ["queue", "clean"]
        assert services["update_status"].call_args.args[:3] == ("Artist", "Album", "source_switch_failed")
        assert track.read_bytes() == b"1234"
    else:
        assert result["status"] == "queued"
        assert result["source_username"] == "second"
        assert result["fallback_attempts"][0]["error"] == "download_did_not_start"
        assert [entry[0] for entry in events.mock_calls] == ["queue", "clean", "queue", "watch"]
        assert events.mock_calls[2].args[4] == events.mock_calls[3].args[2]["username"] == "second"
        assert not track.exists()


def test_seventy_percent_match_is_review_only(services):
    candidate = services["extract_candidates"].return_value[0]
    candidate["files"] = [{"filename": f"Album/{i} Song {i}.flac", "size": 4} for i in range(1, 8)]
    services["extract_candidates"].return_value = [candidate]
    result = json.loads(album_acquire.acquire_album_impl(
        "Artist", "Album", '{"track_count": 10}', True, services=services))
    assert result["status"] == "no_matches"
    services["queue_candidate_unless_dismissed"].assert_not_called()


def test_catalog_rejects_wrong_title_at_correct_position(services):
    for peer in services["extract_candidates"].return_value:
        peer["files"][0]["filename"] = "Album/01 Love.flac"
    result = json.loads(album_acquire.acquire_album_impl(
        "Artist", "Album", '{"release":{"tracks":[{"title":"Love Again"}]}}', True, services=services))
    assert result["status"] == "no_matches"
    services["queue_candidate_unless_dismissed"].assert_not_called()
