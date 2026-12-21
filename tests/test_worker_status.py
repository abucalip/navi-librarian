"""Live worker status: run reporting, persistence, write cadence and the route's answer. No provider or real job runs."""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

import app.worker as worker
from app import worker_schedule as ws
from app.api import diagnostics
from app.services import artist_crosswalk_refresh, library_enrich, runtime_metrics as rm
from app.services import worker_heartbeat, worker_status
from intelligence.store import ensure_store

HOUR = 3600.0


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.store = self.dir / "store.sqlite3"
        ensure_store(self.store)
        self.clock = Clock(1_000_000.0)
        self.stop = threading.Event()
        self.status = worker_status.WorkerStatus(self.dir, clock=self.clock)

    def scheduler(self, *entries, queue="main"):
        return ws.Scheduler(entries, self.store, clock=self.clock, status=self.status, queue=queue)

    def job(self, name):
        return next(job for job in self.status.snapshot()["jobs"] if job["name"] == name)


class Runs(Case):
    def test_a_running_job_shows_its_progress_and_then_its_result(self):
        seen = []

        def run():
            worker_status.progress(item="Alune Wade", step="Checking sources", done=3, total=12)
            seen.append(self.status.snapshot()["queues"])
            self.clock.now += 41
            worker_status.outcome("partial", "Checked 12 artists.")
        self.scheduler(ws.Entry("a", ws.interval(300), run, every_seconds=300), queue="discovery").run_due(self.stop)
        self.assertEqual(seen, [[{"name": "discovery", "running": {
            "job": "a", "started_at": 1_000_000.0, "item": "Alune Wade", "step": "Checking sources",
            "done": 3, "total": 12}}]])
        self.assertEqual(self.status.snapshot()["queues"], [{"name": "discovery", "running": None}])
        job = self.job("a")
        self.assertEqual(job["runs"], [{"finished_at": 1_000_041.0, "seconds": 41.0, "result": "partial",
                                        "detail": "Checked 12 artists."}])
        self.assertEqual((job["last_run_at"], job["next_run_at"]), (1_000_041.0, 1_000_341.0))

    def test_a_failure_is_told_apart_from_success_without_its_message(self):
        def broken():
            raise ValueError("https://example.invalid/?token=SECRET")
        with self.assertLogs(ws.logger, "ERROR"):
            self.scheduler(ws.Entry("a", ws.daily(), broken), ws.Entry("b", ws.daily(), lambda: None)).run_due(self.stop)
        self.assertEqual([self.job(n)["runs"][0]["result"] for n in "ab"], ["failed", "done"])
        self.assertEqual(self.job("a")["runs"][0]["detail"], "ValueError")
        self.assertNotIn("SECRET", json.dumps(self.status.snapshot()))

    def test_not_ready_shows_when_it_is_tried_again_and_keeps_the_last_run(self):
        def run():
            worker_status.outcome("done", "Checked 4 playlists.")
            return ws.NOT_READY
        self.scheduler(ws.Entry("a", ws.interval(HOUR), run, retry_seconds=60, every_seconds=HOUR)).run_due(self.stop)
        job = self.job("a")
        self.assertEqual((job["runs"][0]["result"], job["runs"][0]["detail"]), ("retry", ""))
        self.assertIsNone(job["last_run_at"])
        self.assertEqual(job["next_run_at"], 1_000_060.0)

    def test_shutdown_marks_the_run_interrupted(self):
        self.scheduler(ws.Entry("a", ws.daily(), self.stop.set)).run_due(self.stop)
        self.assertEqual(self.job("a")["runs"][0]["result"], "interrupted")

    def test_daily_jobs_are_next_due_at_local_midnight_and_disabled_jobs_never(self):
        self.scheduler(ws.Entry("a", ws.daily(), lambda: None),
                       ws.Entry("off", lambda now, last: False, None, enabled=lambda: False)).run_due(self.stop)
        due = datetime.fromtimestamp(self.job("a")["next_run_at"])
        self.assertEqual((due.hour, due.minute), (0, 0))
        self.assertGreater(due, datetime.fromtimestamp(self.clock.now))
        self.assertIsNone(self.job("off")["next_run_at"])

    def test_idle_runs_stay_out_of_the_activity_list(self):
        self.scheduler(ws.Entry("quiet", ws.daily(), lambda: worker_status.outcome("idle", "Nothing.")),
                       ws.Entry("busy", ws.daily(), lambda: None)).run_due(self.stop)
        self.assertEqual([line["job"] for line in self.status.snapshot()["activity"]], ["busy"])
        self.assertEqual(self.job("quiet")["runs"][0]["result"], "idle")

    def test_reports_outside_a_run_do_nothing(self):
        worker_status.progress(item="x")
        worker_status.outcome("done", "x")
        with self.assertRaises(ValueError):
            worker_status.outcome("fine")

    def test_history_is_bounded(self):
        scheduler = self.scheduler(ws.Entry("a", ws.interval(1), lambda: None, every_seconds=1))
        for _ in range(worker_status.ACTIVITY_KEPT + 5):
            scheduler.run_due(self.stop)
            self.clock.now += 1
        self.assertEqual(len(self.job("a")["runs"]), worker_status.RUNS_KEPT)
        self.assertEqual(len(self.status.snapshot()["activity"]), worker_status.ACTIVITY_KEPT)


class File(Case):
    def test_history_survives_a_restart_and_a_killed_run_is_interrupted(self):
        self.scheduler(ws.Entry("a", ws.daily(), lambda: None)).run_due(self.stop)
        self.status.begin("main", "b")
        self.clock.now += 30
        self.status.write()
        restarted = worker_status.WorkerStatus(self.dir, clock=self.clock)
        restarted.register("main", (ws.Entry("a", ws.daily(), None), ws.Entry("b", ws.daily(), None)), {})
        jobs = {job["name"]: job["runs"] for job in restarted.snapshot()["jobs"]}
        self.assertEqual([run["result"] for run in jobs["a"]], ["done"])
        self.assertEqual([(run["result"], run["seconds"]) for run in jobs["b"]], [("interrupted", 30.0)])

    def test_a_damaged_file_is_ignored(self):
        for text in ("junk", "[]", '{"jobs": 3, "queues": [1], "activity": {}}'):
            (self.dir / worker_status.STATUS_FILE).write_text(text)
            self.assertEqual(worker_status.WorkerStatus(self.dir).snapshot()["activity"], [])

    def test_writes_often_only_while_somebody_reads(self):
        def writes():
            stop = threading.Event()
            with mock.patch.object(self.status, "write") as write:
                thread = threading.Thread(target=self.status.run_forever, args=(stop, 0.01, 60), daemon=True)
                thread.start()
                time.sleep(0.2)
                stop.set()
                thread.join(5)
            return write.call_count
        self.assertEqual(writes(), 1)
        worker_status.mark_watched(self.dir)
        self.assertGreater(writes(), 2)
        old = time.time() - worker_status.WATCHED_SECONDS - 5
        os.utime(self.dir / worker_status.WATCHED_FILE, (old, old))
        self.assertEqual(writes(), 1)

    def test_a_failed_write_does_not_raise(self):
        with mock.patch.object(worker_status.os, "replace", side_effect=OSError("full")), \
                self.assertLogs(worker_status.logger, "WARNING"):
            self.status.write()


class Report(Case):
    def fresh(self):
        worker_heartbeat.write_stamp(self.dir, now=self.clock.now)
        self.status.write()

    def report(self, **kwargs):
        return worker_status.report(self.dir, now=self.clock.now, **kwargs)

    def test_responding_needs_a_fresh_file_a_heartbeat_and_no_clean_stop(self):
        self.assertFalse(self.report()["responding"])                      # nothing written yet
        self.fresh()
        self.assertTrue(self.report()["responding"])
        self.clock.now += worker_status.RESPONDING_SECONDS + 1
        self.assertFalse(self.report()["responding"])
        self.fresh()
        worker_heartbeat.write_stamp(self.dir, now=self.clock.now - worker_status.HEARTBEAT_SECONDS - 1)
        self.assertFalse(self.report()["responding"])                      # a scheduler thread died
        self.fresh()
        self.status.write(stopped=True)
        self.assertFalse(self.report()["responding"])

    def test_providers_join_requests_waits_blocks_and_sites(self):
        rm.reset()
        self.addCleanup(rm.reset)
        rm.record_request("musicbrainz", "ok", 0.5)
        rm.record_gate("musicbrainz", 1.5, True)
        for _ in range(2):
            rm.record_request("reference_sites", "error", 0.1, url="https://www.britannica.com/x", status=403)
        self.fresh()
        gate = {"musicbrainz": {"blocked_until": self.clock.now + 60}, "reference_sites": {"blocked_until": 5}}
        rows = self.report(gate=gate)["providers"]
        self.assertEqual([row["name"] for row in rows], ["reference_sites", "musicbrainz"])
        self.assertEqual(rows[0]["sites"], [{"host": "britannica.com", "count": 2, "refused": 2, "outcomes": {"error": 2}}])
        self.assertIsNone(rows[0]["blocked_until"])
        self.assertEqual((rows[1]["wait_seconds"], rows[1]["blocked_until"]), (1.5, self.clock.now + 60))

    def test_route_answers_without_a_store_and_marks_the_file_watched(self):
        (self.dir / "empty").mkdir()
        body = diagnostics.worker_diagnostics(SimpleNamespace(DATA_DIR=self.dir / "empty"))
        self.assertFalse(body["responding"])
        self.assertIsNone(body["prefetch"])
        self.assertTrue((self.dir / "empty" / worker_status.WATCHED_FILE).exists())


class Sites(unittest.TestCase):
    def setUp(self):
        rm.reset()
        self.addCleanup(rm.reset)

    def test_reference_sites_have_a_name_and_only_table_hosts_are_kept(self):
        self.assertEqual(rm.provider_for_url("https://genius.com/artists/x"), "reference_sites")
        self.assertEqual(rm.provider_for_url("https://thequietus.com/artist/x"), "reviews")     # its own label stays
        self.assertEqual(rm.provider_for_url("https://viaf.org/viaf/1"), "viaf")
        client = rm.MeteredClient(transport=httpx.MockTransport(lambda request: httpx.Response(403)))
        client.head("https://www.rollingstone.com/t/SECRET/?q=SECRET")
        client.get("https://musicbrainz.org/SECRET")
        snap = rm.snapshot()
        self.assertEqual(snap["sites"], {"reference_sites": {"rollingstone.com": {
            "count": 1, "refused": 1, "outcomes": {"error": 1}}}})
        self.assertNotIn("SECRET", json.dumps(snap))


class Jobs(Case):
    def test_every_scheduled_job_declares_the_interval_its_rule_uses(self):
        lib = SimpleNamespace(DATA_DIR=self.dir)
        entries = (*worker.schedule_entries(lib, self.stop), *worker.discovery_schedule.entries(lib))
        for entry in entries:
            if entry.every_seconds is None or entry.name == "insights_refresh":
                continue        # daily, or due only with a lens on (its own tests)
            with self.subTest(entry.name):
                self.assertFalse(entry.due(1000.0 + entry.every_seconds - 1, 1000.0))
                self.assertTrue(entry.due(1000.0 + entry.every_seconds, 1000.0))
        self.assertEqual([e.name for e in entries if e.every_seconds is None],
                         ["daily_maintenance", "owned_prefetch", "similar_precompute"])

    def test_link_checks_count_refusals_but_not_missing_pages(self):
        answers = iter([200, 404, 403, 500])

        def handler(request):
            code = next(answers, None)
            if code is None:
                raise httpx.ConnectError("x", request=request)
            return httpx.Response(code)
        run = artist_crosswalk_refresh._Run.__new__(artist_crosswalk_refresh._Run)
        run.stop, run.requests, run.refused = self.stop, 0, 0
        client = artist_crosswalk_refresh._BoundedClient(run, httpx.Client(transport=httpx.MockTransport(handler)))
        for _ in range(4):
            client.head("https://genius.com/artists/x")
        with self.assertRaises(httpx.ConnectError):
            client.head("https://genius.com/artists/x")
        self.assertEqual((run.requests, run.refused), (5, 3))

    def test_new_music_watch_reports_the_check_the_queue_and_the_latest_album(self):
        summaries = iter([{"idle": True}, {"ingested": 2, "latest": {"album": "Sultan", "artist": "Alune Wade"}}])

        def poll(*_args):
            summary = next(summaries, None)
            if summary is None:
                self.stop.set()
                raise RuntimeError("down")
            return summary
        lib = SimpleNamespace(DATA_DIR=self.dir)
        with mock.patch.object(library_enrich, "poll_once", poll), \
                mock.patch.object(library_enrich, "handle_requests"), \
                mock.patch.object(library_enrich, "poll_seconds", return_value=0.001), \
                mock.patch.object(library_enrich.auto_fill, "waiting", return_value=3), \
                self.assertLogs(library_enrich.logger, "ERROR"):
            library_enrich.run_forever(lib, self.stop, None, self.status)
        snap = self.status.snapshot()
        self.assertEqual((snap["watch"]["waiting"], snap["watch"]["latest"]["album"], snap["watch"]["failing"]),
                         (3, "Sultan", True))
        self.assertEqual(snap["activity"][0]["detail"], "Read 2 new albums.")


if __name__ == "__main__":
    unittest.main()
