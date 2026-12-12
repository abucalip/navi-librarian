"""Direct tests for reviewed slskd candidate validation and queueing."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from acquisition.candidate_queue import normalize_reviewed_candidate_files, queue_reviewed_candidate


class ReviewedCandidateNormalizationTests(unittest.TestCase):
    def test_normalizes_file_names_and_sizes_and_preserves_quality_summary(self):
        files, quality, error = normalize_reviewed_candidate_files(
            [{"filename": "Artist/Album/01.flac", "size": "2048"}, {"filename": "02.flac"}],
            '[{"tier":"FLAC CD"}]',
        )
        self.assertIsNone(error)
        self.assertEqual(files, [
            {"filename": "Artist/Album/01.flac", "size": 2048},
            {"filename": "02.flac", "size": 0},
        ])
        self.assertEqual(quality, [{"tier": "FLAC CD"}])

    def test_rejects_missing_or_empty_file_list(self):
        for value in (None, {}, [], "not a list"):
            with self.subTest(value=value):
                files, quality, error = normalize_reviewed_candidate_files(value)
                self.assertIsNone(files)
                self.assertEqual(quality, [])
                self.assertEqual(error, "files_json must be a non-empty JSON list.")

    def test_rejects_items_without_a_filename(self):
        for value in ([{}], ["track.flac"], [{"filename": ""}]):
            with self.subTest(value=value):
                files, quality, error = normalize_reviewed_candidate_files(value)
                self.assertIsNone(files)
                self.assertEqual(error, "Each file requires a filename.")

    def test_invalid_quality_summary_falls_back_to_empty_list(self):
        files, quality, error = normalize_reviewed_candidate_files(
            [{"filename": "track.flac"}], "invalid json"
        )
        self.assertIsNone(error)
        self.assertEqual(files, [{"filename": "track.flac", "size": 0}])
        self.assertEqual(quality, [])

    def test_invalid_file_size_keeps_raising_for_compatibility_adapter(self):
        with self.assertRaises(ValueError):
            normalize_reviewed_candidate_files([{"filename": "track.flac", "size": "bad"}])


@pytest.fixture
def queue_services():
    return {
        "slskd_config": Mock(return_value=("http://slskd", "test-key", {"setting": "value"})),
        "http_client": SimpleNamespace(post=Mock(), HTTPError=httpx.HTTPError),
        "start_import_watcher": Mock(),
    }


def test_reviewed_candidate_queues_normalized_files_then_starts_watcher(queue_services):
    filename = r"Artist\Album\01.flac"
    files = [{"filename": filename, "size": 21}]
    post = queue_services["http_client"].post
    watcher = queue_services["start_import_watcher"]
    post.return_value.raise_for_status.side_effect = lambda: watcher.assert_not_called()

    result = json.loads(queue_reviewed_candidate(
        "peer", json.dumps([{"filename": filename, "size": "21"}]), " Artist ", " Album ",
        quality_summary_json='[{"tier":"FLAC"}]', services=queue_services,
    ))

    assert result["ok"] and result["status"] == "queued"
    assert result["file_count"] == 1
    assert result["import_monitor_started"] is True
    post.assert_called_once_with(
        "http://slskd/api/v0/transfers/downloads/peer",
        headers={"X-API-KEY": "test-key"}, json=files, timeout=12,
    )
    watcher.assert_called_once_with("Artist", "Album", {
        "username": "peer", "folder": "Album", "files": files, "intended_tracks": ["1|"],
        "quality_summary": [{"tier": "FLAC"}],
    }, {"setting": "value"})


def test_reviewed_candidate_can_queue_without_starting_a_watcher(queue_services):
    result = json.loads(queue_reviewed_candidate(
        "peer", '[{"filename":"Album/01.flac"}]', artist="Artist", services=queue_services,
    ))

    assert result["ok"] is True
    assert result["import_monitor_started"] is False
    queue_services["http_client"].post.assert_called_once()
    queue_services["start_import_watcher"].assert_not_called()


@pytest.mark.parametrize(("files_json", "error"), [
    ("[]", "files_json must be a non-empty JSON list."),
    ("[{}]", "Each file requires a filename."),
    ('[{"filename":"01.flac","size":"bad"}]', "Could not queue candidate (ValueError)."),
])
def test_reviewed_candidate_refuses_invalid_inventory_before_io(queue_services, files_json, error):
    result = json.loads(queue_reviewed_candidate("peer", files_json, services=queue_services))

    assert result["ok"] is False
    assert result["error"] == error
    queue_services["slskd_config"].assert_not_called()
    queue_services["http_client"].post.assert_not_called()
    queue_services["start_import_watcher"].assert_not_called()


def test_reviewed_candidate_refuses_to_start_watcher_after_slskd_rejection(queue_services):
    response = httpx.Response(403, request=httpx.Request("POST", "http://slskd"))
    queue_services["http_client"].post.return_value = response

    result = json.loads(queue_reviewed_candidate(
        "peer", '[{"filename":"Album/01.flac"}]', "Artist", "Album", services=queue_services,
    ))

    assert result["ok"] is False
    assert result["error"] == "Could not queue candidate (HTTPStatusError)."
    queue_services["start_import_watcher"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
