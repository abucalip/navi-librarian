"""Live status of the background worker, for ``GET /api/diagnostics/worker``.

The worker process keeps one ``WorkerStatus``: what each queue is doing now, how every job's last runs ended, what
the new-music watch last saw, and a short activity list. A thread writes it to ``worker.status.json`` in the data
directory, atomically and beside the heartbeat file, so it never contends with job writes to the SQLite store.
Nobody looking costs one small write per ``IDLE_SECONDS``; while a client reads the route (``mark_watched``) the file
is rewritten every ``LIVE_SECONDS``.

Jobs report through ``progress`` and ``outcome``. Both act on the run bound to the calling thread and do nothing
outside one, so the same job code can run in the web process or a test. Unlike the runtime counters, items here name
artists and albums of the owner's library; they stay in the data directory and behind the app login. Error messages
are never recorded, only their type.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from app.services import runtime_metrics, worker_heartbeat

logger = logging.getLogger(__name__)

STATUS_FILE = "worker.status.json"
WATCHED_FILE = "worker.status.watched"
LIVE_SECONDS = 2.0        # write interval while a client is reading
IDLE_SECONDS = 30.0       # write interval otherwise
WATCHED_SECONDS = 15.0    # a read this recent means somebody is looking
RESPONDING_SECONDS = 90.0
HEARTBEAT_SECONDS = 120.0
RUNS_KEPT = 12
ACTIVITY_KEPT = 40
# done: work finished; idle: nothing needed doing; limited: ended at a budget; partial: finished with problems;
# retry: input not usable yet; failed: raised; interrupted: cut short by a restart.
RESULTS = ("done", "idle", "limited", "partial", "retry", "failed", "interrupted")

_bound = threading.local()


def progress(**fields) -> None:
    """Update the calling thread's run: any of ``item``, ``step``, ``done``, ``total``."""
    run = getattr(_bound, "run", None)
    if run is not None:
        run.update(fields)      # one dict update; the writer copies it


def outcome(result: str, detail: str = "") -> None:
    """Say how the calling thread's run ended, when returning normally does not tell (default: ``done``)."""
    if result not in RESULTS:
        raise ValueError(f"unknown result: {result}")
    run = getattr(_bound, "run", None)
    if run is not None:
        run.update(result=result, detail=detail)


def count(number: int, noun: str, plural: str | None = None) -> str:
    return f"{number:,} {noun if number == 1 else plural or noun + 's'}"


def next_midnight(now: float) -> float:
    tomorrow = datetime.fromtimestamp(now).date() + timedelta(days=1)
    return datetime.combine(tomorrow, datetime.min.time()).timestamp()


def _next_run(job: dict, now: float) -> float | None:
    """When the job is next due; ``now`` when it is due already, None when it is switched off."""
    if not job["enabled"]:
        return None
    if job["retry_at"] is not None:
        return max(now, job["retry_at"])
    last = job["last_run_at"]
    if last is None:
        return now
    due = last + job["every_seconds"] if job["every_seconds"] else next_midnight(last)
    return max(now, due)


class WorkerStatus:
    """The worker's side: updated by its threads, written by one."""

    def __init__(self, data_dir, clock=time.time):
        self.path = Path(data_dir) / STATUS_FILE
        self.watched = Path(data_dir) / WATCHED_FILE
        self._clock = clock
        self._lock = threading.Lock()
        self._started_at = clock()
        self._jobs: dict[str, dict] = {}         # name -> job state, in schedule order
        self._enabled = {}                       # name -> callable
        self._running: dict[str, dict | None] = {}
        self._watch: dict = {"enabled": False}
        saved = _load(self.path) or {}
        self._activity = deque(_dicts(saved.get("activity")), maxlen=ACTIVITY_KEPT)
        self._runs = {job["name"]: _dicts(job.get("runs"))[-RUNS_KEPT:]
                      for job in _dicts(saved.get("jobs")) if isinstance(job.get("name"), str)}
        for queue in _dicts(saved.get("queues")):
            run = queue.get("running")
            if isinstance(run, dict) and isinstance(run.get("job"), str) and run.get("started_at"):
                # Still marked running in the last file: the previous worker was killed during it.
                ended = saved.get("written_at") or run["started_at"]
                self._record(run["job"], {"finished_at": ended, "seconds": max(0.0, ended - run["started_at"]),
                                          "result": "interrupted", "detail": ""})

    # -- scheduler side ------------------------------------------------------

    def register(self, queue: str, entries, last_runs: dict) -> None:
        """Name a queue's jobs, with the last run times the scheduler loaded from the store."""
        with self._lock:
            self._running.setdefault(queue, None)
            for entry in entries:
                self._enabled[entry.name] = entry.enabled
                self._jobs[entry.name] = {"name": entry.name, "queue": queue, "every_seconds": entry.every_seconds,
                                          "last_run_at": last_runs.get(entry.name), "retry_at": None}

    def begin(self, queue: str, name: str) -> None:
        run = {"job": name, "started_at": self._clock(), "item": None, "step": None, "done": None, "total": None,
               "result": None, "detail": ""}
        with self._lock:
            self._running[queue] = run
        _bound.run = run

    def finish(self, queue: str, result: str | None = None, *, detail: str | None = None,
               retry_at: float | None = None) -> None:
        """End the queue's run. ``result`` overrides what the job reported; without either it is ``done``."""
        _bound.run = None
        now = self._clock()
        with self._lock:
            run = self._running.get(queue)
            self._running[queue] = None
            if run is None:
                return
            result = result or run["result"] or "done"
            job = self._jobs.get(run["job"])
            if job is not None:
                job["retry_at"] = retry_at
                if result not in ("retry", "interrupted"):
                    job["last_run_at"] = now
            self._record(run["job"], {"finished_at": now, "seconds": round(max(0.0, now - run["started_at"]), 1),
                                      "result": result, "detail": run["detail"] if detail is None else detail})

    def _record(self, name: str, run: dict) -> None:
        self._runs[name] = [*self._runs.get(name, []), run][-RUNS_KEPT:]
        if run["result"] != "idle":      # "nothing to do" every few minutes would bury everything else
            self._activity.append({"at": run["finished_at"], "job": name, "result": run["result"],
                                   "detail": run["detail"]})

    # -- new-music watch -----------------------------------------------------

    def watch(self, **fields) -> None:
        with self._lock:
            self._watch.update(fields)

    def note(self, job: str, result: str, detail: str) -> None:
        """Add an activity line for work outside the two queues."""
        with self._lock:
            self._activity.append({"at": self._clock(), "job": job, "result": result, "detail": detail})

    # -- file ----------------------------------------------------------------

    def snapshot(self, stopped: bool = False) -> dict:
        now = self._clock()
        with self._lock:
            jobs = []
            for name, job in self._jobs.items():
                row = {**job, "enabled": bool(self._enabled[name]())}
                row["next_run_at"] = _next_run(row, now)
                row["runs"] = list(self._runs.get(name, []))
                jobs.append(row)
            queues = [{"name": name, "running": None if run is None else
                       {key: run[key] for key in ("job", "started_at", "item", "step", "done", "total")}}
                      for name, run in self._running.items()]
            return {"written_at": now, "started_at": self._started_at, "stopped": stopped, "queues": queues,
                    "jobs": jobs, "watch": dict(self._watch), "activity": list(self._activity),
                    "metrics": runtime_metrics.snapshot()}

    def write(self, stopped: bool = False) -> None:
        tmp = self.path.with_name(STATUS_FILE + ".tmp")
        try:
            tmp.write_text(json.dumps(self.snapshot(stopped), ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as exc:       # a status problem must never end the worker or this thread
            logger.warning("Could not write the worker status (%s)", type(exc).__name__)

    def _is_watched(self) -> bool:
        try:
            return 0 <= time.time() - self.watched.stat().st_mtime <= WATCHED_SECONDS
        except OSError:
            return False

    def run_forever(self, stop, live: float = LIVE_SECONDS, idle: float = IDLE_SECONDS) -> None:
        """Write until ``stop``: every ``live`` seconds while a client reads, else every ``idle`` seconds."""
        written = None
        while not stop.is_set():
            if written is None or self._is_watched() or time.monotonic() - written >= idle:
                self.write()
                written = time.monotonic()
            stop.wait(live)


def start(status: WorkerStatus, stop):
    thread = threading.Thread(target=status.run_forever, args=(stop,), name="worker-status", daemon=True)
    thread.start()
    return thread


# ------------------------------------------------------------------ web side

def _dicts(value) -> list:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _load(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def mark_watched(data_dir) -> None:
    """Ask the worker for frequent writes for the next ``WATCHED_SECONDS``."""
    try:
        path = Path(data_dir) / WATCHED_FILE
        path.touch()
        os.utime(path)
    except OSError:
        pass        # a read-only data directory only means slower updates


def _providers(metrics: dict, gate: dict, now: float) -> list:
    requests, waits, sites = (metrics.get(key) or {} for key in ("requests", "gate", "sites"))
    rows = []
    for name in sorted(requests.keys() | waits.keys()):
        row = requests.get(name) or {"count": 0, "seconds": 0.0, "outcomes": {}}
        blocked = (gate.get(name) or {}).get("blocked_until") or 0
        rows.append({"name": name, **row, "wait_seconds": (waits.get(name) or {}).get("wait_seconds", 0.0),
                     "blocked_until": blocked if blocked > now else None,
                     "sites": [{"host": host, **site} for host, site in sorted((sites.get(name) or {}).items())]})
    return sorted(rows, key=lambda row: (-row["count"], row["name"]))


def report(data_dir, *, gate: dict | None = None, prefetch: dict | None = None, now: float | None = None) -> dict:
    """The route's answer. Times are the server's, with ``now`` beside them, so a client's clock does not matter."""
    now = time.time() if now is None else now
    status = _load(Path(data_dir) / STATUS_FILE)
    if status is None:
        return {"now": now, "responding": False, "written_at": None, "started_at": None, "queues": [], "jobs": [],
                "watch": None, "activity": [], "providers": [], "store": {}, "prefetch": prefetch}
    written = status.get("written_at") or 0
    responding = (not status.get("stopped") and 0 <= now - written <= RESPONDING_SECONDS
                  and worker_heartbeat.is_fresh(data_dir, now=now, max_age=HEARTBEAT_SECONDS))
    metrics = status.get("metrics") or {}
    return {"now": now, "responding": responding, "written_at": written, "started_at": status.get("started_at"),
            "queues": _dicts(status.get("queues")), "jobs": _dicts(status.get("jobs")), "watch": status.get("watch"),
            "activity": _dicts(status.get("activity"))[::-1], "providers": _providers(metrics, gate or {}, now),
            "store": metrics.get("store") or {}, "prefetch": prefetch}
