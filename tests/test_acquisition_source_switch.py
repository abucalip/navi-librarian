"""Direct-import regression tests for acquisition source-switch orchestration."""
import tempfile
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from acquisition.cleanup import clean_acquisition_source
from acquisition.completion import safe_folder_name
from acquisition.import_files import import_matched_album_files
from integrations.slskd.transfers import summarize_transfer_progress, match_expected_transfer_records
from acquisition import lifecycle as acquisition_lifecycle
from acquisition.source_switch import switch_to_next_source_locked


class FakeHTTPError(Exception):
    pass


class AcquisitionSourceSwitchTests(unittest.TestCase):
    def setUp(self):
        self.posts = []
        self.saved_jobs = []
        self.status_updates = []
        self.cleanup_calls = []
        self.cleanup_results = [True]
        self.start_state = True
        self.post_exception = None
        self.jobs = [{
            "artist_key": "artist",
            "album_key": "album",
            "details": {"source_switches": 2},
        }]
        self.http_client = SimpleNamespace(HTTPError=FakeHTTPError, post=self.post)
        self.current = {
            "username": "original-peer",
            "folder": "Album",
            "files": [{"filename": "Album/01.flac", "size": 4}],
            "fallback_candidates": [],
        }

    def post(self, *args, **kwargs):
        self.posts.append((args, kwargs))
        if self.post_exception is not None:
            raise self.post_exception
        return SimpleNamespace(raise_for_status=lambda: None)

    def cleanup(self, root, candidate, base_url, headers, *, retained=None):
        self.cleanup_calls.append((root, candidate, base_url, headers))
        return self.cleanup_results.pop(0) if self.cleanup_results else True

    def start_state_check(self, *args, **kwargs):
        return self.start_state

    def save_job(self, *args, **kwargs):
        self.saved_jobs.append((args, kwargs))

    def update_status(self, *args, **kwargs):
        self.status_updates.append((args, kwargs))
        return True

    def switch(self, candidate=None):
        return switch_to_next_source_locked(
            "Artist", "Album", candidate or self.current, {},
            getattr(self, "root", Path("/downloads")), {"X-API-KEY": "test"}, "stalled",
            get_slskd_config=lambda: ("http://slskd", None, {}),
            lifecycle=acquisition_lifecycle,
            cleanup_source=self.cleanup,
            update_status=self.update_status,
            http_client=self.http_client,
            candidate_start_state=self.start_state_check,
            save_job=self.save_job,
            list_jobs=lambda: self.jobs,
            music_key=lambda value: str(value or "").strip().casefold(),
        )

    @staticmethod
    def fallback(username):
        return {
            "username": username,
            "folder": "Album",
            "files": [{"filename": "Album/01.flac", "size": 4}],
            "quality_summary": ["FLAC"],
        }

    def disk_setup(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "downloads"
        self.root.mkdir()
        folder = self.root / "Album"
        folder.mkdir()
        (folder / "01.flac").write_bytes(b"keep")
        (folder / "02.flac").write_bytes(b"x")
        self.current["files"].append({"filename": "Album/02.flac", "size": 4})
        self.cleanup = partial(clean_acquisition_source, safe_folder_name=safe_folder_name,
                               download_transfer_files=lambda *_: [], http_client=self.http_client)
        return folder

    def test_two_switches_keep_completed_tracks_and_import_combined_album(self):
        folder = self.disk_setup()
        self.current["files"].append({"filename": "Album/03.flac", "size": 4})
        self.current["fallback_candidates"] = [
            {"username": user, "folder": name,
             "files": [{"filename": f"{name}/{number}.mp3", "size": 5} for number in ("01", "02", "03")]}
            for user, name in (("second", "Album"), ("third", "Other edition"))]
        first = self.switch()
        self.assertEqual([f["filename"] for f in self.posts[-1][1]["json"]], ["Album/02.mp3", "Album/03.mp3"])
        self.assertFalse((folder / "02.flac").exists())
        self.assertEqual((folder / "01.flac").read_bytes(), b"keep")
        (folder / "02.mp3").write_bytes(b"music")
        # Reload only the persisted candidate, as after a watcher restart.
        self.assertEqual(first, self.saved_jobs[-1][1]["candidate"])
        second = self.switch(self.saved_jobs[-1][1]["candidate"])
        self.assertEqual(self.posts[-1][1]["json"], [{"filename": "Other edition/03.mp3", "size": 5}])
        progress = summarize_transfer_progress(*match_expected_transfer_records(second["files"], []))
        self.assertEqual((progress["completed_tracks"], progress["transferred_size_bytes"]), (2, 9))
        final = self.root / "Other edition"
        (final / "03.mp3").write_bytes(b"final")
        dest = self.root.parent / "music"
        import_matched_album_files(final, dest, second)
        self.assertEqual({f.name: f.read_bytes() for f in dest.iterdir()},
                         {"01.flac": b"keep", "02.mp3": b"music", "03.mp3": b"final"})

    def test_ambiguous_fallback_preserves_track_and_queues_nothing(self):
        folder = self.disk_setup()
        other = self.fallback("other")
        other["files"].append({"filename": "Album/01.mp3", "size": 8})
        self.current["fallback_candidates"] = [other]
        self.assertIsNone(self.switch())
        self.assertEqual(self.posts, [])
        self.assertEqual((folder / "01.flac").read_bytes(), b"keep")

    def test_prepared_switch_is_durable_before_the_queue_request(self):
        self.disk_setup()
        self.current["fallback_candidates"] = [{"username": "other", "folder": "New",
            "files": [{"filename": f"New/{n}.flac", "size": 4} for n in ("01", "02")]}]
        class Interrupted(BaseException):
            pass
        self.post_exception = Interrupted()
        with self.assertRaises(Interrupted):
            self.switch()
        saved = self.saved_jobs[-1][1]["candidate"]
        self.assertEqual(saved["switch_queue_pending"]["username"], "other")
        self.assertEqual((self.root / "New" / "01.flac").read_bytes(), b"keep")

    def test_skips_occupied_folder_and_queues_only_missing_file_from_next_peer(self):
        original = self.disk_setup()
        (self.root / "Occupied").mkdir()
        self.current["fallback_candidates"] = [
            {"username": user, "folder": name,
             "files": [{"filename": f"{name}/{n}.flac", "size": 4} for n in ("01", "02")]}
            for user, name in (("second", "Occupied"), ("third", "Third"))]
        self.assertEqual(self.switch()["username"], "third")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0][1]["json"], [{"filename": "Third/02.flac", "size": 4}])
        self.assertFalse(original.exists())
        self.assertEqual((self.root / "Third" / "01.flac").read_bytes(), b"keep")

    def test_cross_folder_switch_refuses_existing_symlink(self):
        folder = self.disk_setup()
        (self.root / "New").symlink_to(self.root.parent)
        self.current["fallback_candidates"] = [{"username": "other", "folder": "New",
            "files": [{"filename": f"New/{n}.flac", "size": 4} for n in ("01", "02")]}]
        self.assertIsNone(self.switch())
        self.assertEqual(self.posts, [])
        self.assertEqual((folder / "01.flac").read_bytes(), b"keep")
        self.assertFalse((self.root.parent / "01.flac").exists())

    def test_ambiguous_fallback_queue_is_monitored_without_trying_another_peer(self):
        self.post_exception = FakeHTTPError("connection dropped after request")
        self.start_state = None
        first = self.fallback("peer-one")
        second = self.fallback("peer-two")
        self.current["fallback_candidates"] = [first, second]

        result = self.switch()

        self.assertEqual(result["username"], "peer-one")
        self.assertEqual(len(self.posts), 1, "must not queue peer-two after an ambiguous response")
        self.assertEqual(len(self.saved_jobs), 2)
        args, kwargs = self.saved_jobs[-1]
        self.assertEqual(args[2], "downloading")
        self.assertEqual(kwargs["candidate"]["username"], "peer-one")
        self.assertEqual(args[3]["queue_error"], "FakeHTTPError")
        self.assertEqual(kwargs["candidate"]["fallback_candidates"], [second])

    def test_cleanup_failure_stops_before_any_fallback_is_queued(self):
        self.cleanup_results = [False]
        self.current["fallback_candidates"] = [self.fallback("peer-one")]

        result = self.switch()

        self.assertIsNone(result)
        self.assertEqual(self.posts, [])
        self.assertEqual(len(self.cleanup_calls), 1)
        self.assertEqual(self.status_updates[-1][0][2], "source_switch_failed")

    def test_no_fallback_reports_terminal_state_without_cleanup(self):
        result = self.switch()

        self.assertIsNone(result)
        self.assertEqual(self.cleanup_calls, [])
        self.assertEqual(self.posts, [])
        self.assertEqual(self.status_updates[-1][0][2], "download_stalled_no_fallback")

    def test_failed_fallback_cleanup_prevents_trying_another_peer(self):
        first = self.fallback("peer-one")
        second = self.fallback("peer-two")
        self.current["fallback_candidates"] = [first, second]
        self.cleanup_results = [True, False]
        self.start_state = False

        result = self.switch()

        self.assertIsNone(result)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.cleanup_calls), 2)
        self.assertEqual(self.status_updates[-1][0][2], "source_switch_failed")

    def test_confirmed_fallback_increments_switch_count_and_keeps_remaining_candidates(self):
        first = self.fallback("peer-one")
        second = self.fallback("peer-two")
        self.current["fallback_candidates"] = [first, second]

        result = self.switch()

        self.assertEqual(result["username"], "peer-one")
        self.assertEqual(result["fallback_candidates"], [second])
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.saved_jobs), 2)
        args, kwargs = self.saved_jobs[-1]
        self.assertEqual(args[2], "downloading")
        self.assertEqual(args[3]["source_switches"], 3)
        self.assertEqual(kwargs["candidate"]["username"], "peer-one")


