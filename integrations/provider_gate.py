"""Shared provider gate: one reservation point for provider request slots.

Every process (web, worker) reserves a slot here before calling a provider, so the
spacing a provider's terms require holds for the whole host. State lives in its own
SQLite file (``provider_gate.sqlite3``) so a reservation never queues behind a long
knowledge-store write. See docs/plans/efficiency.md section 6.1.

Wall-clock time is used because monotonic clocks are not comparable across processes.
If the gate file cannot be used, an in-process pacer at twice the interval takes over;
a provider is never called unpaced.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

GATE_FILE = "provider_gate.sqlite3"
_QUOTAS = {"musicatlas": (100, 86400), "tastedive": (300, 3600)}
INTERVALS = {"tidal": 0.4, "musicatlas": 1.0, "tastedive": 1.0,
             "musicbrainz": 1.1, "acoustid": 1.0, "coverartarchive": 1.0, "discogs": 1.0, "itunes": 1.0, "apple_music": 1.0, "amar": 0.5,
             "fanart": 1.0, "theaudiodb": 1.0, "ytmusic": 0.4, "marefa": 0.4, "ar_wikisource": 0.3, "diarmaqar": 0.3,
             "arab_music_mag": 0.5, "elcinema": 0.5, "7iber": 0.35}
MAX_FUTURE_SLOT = 60.0  # a next_at further ahead than this is a clock step, not a queue
MAX_PENALTY = 3600.0  # also the furthest a block can legitimately sit ahead of now
FALLBACK_FACTOR = 2.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS gate (
  provider TEXT PRIMARY KEY,
  next_at REAL NOT NULL,
  blocked_until REAL NOT NULL DEFAULT 0,
  day TEXT NOT NULL DEFAULT '',
  day_count INTEGER NOT NULL DEFAULT 0
)
"""


_observer = None


def set_observer(fn) -> None:
    """Report each reservation as ``fn(provider, waited_seconds, granted)`` (runtime metrics)."""
    global _observer
    _observer = fn


class ProviderGate:
    def __init__(self, path, *, clock=time.time, sleep=time.sleep, intervals=None):
        self.path = Path(path)
        self._clock = clock
        self._sleep = sleep
        self._intervals = dict(INTERVALS if intervals is None else intervals)
        self._local = threading.local()
        self._memory = {}  # provider -> [next_at, blocked_until], used only on fallback
        self._memory_lock = threading.Lock()
        self._warned = False

    def interval(self, provider: str) -> float:
        return float(self._intervals.get(provider, 0.0))

    def reserve(self, provider: str, max_wait: float) -> bool:
        """Take the next slot. Sleeps until it starts; returns False if that is beyond max_wait."""
        try:
            wait = self._reserve_shared(provider, max_wait)
        except (sqlite3.Error, OSError) as exc:
            self._warn(exc)
            # Per-process counters cannot enforce a shared quota. Fail closed.
            wait = None if provider in _QUOTAS else self._reserve_memory(provider, max_wait)
        if wait is None:
            self._observe(provider, 0.0, False)
            return False
        if wait > 0:
            self._sleep(wait)
        self._observe(provider, wait, True)
        return True

    @staticmethod
    def _observe(provider, waited, granted):
        if _observer is not None:
            try:
                _observer(provider, waited, granted)
            except Exception:  # metrics must never break a request
                pass

    def penalize(self, provider: str, seconds: float) -> None:
        """Block the provider for ``seconds`` (after a 429 or 503; use Retry-After when sent)."""
        seconds = max(0.0, min(float(seconds), MAX_PENALTY))
        now = self._clock()
        try:
            conn = self._conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(conn, provider, now)
                next_at, blocked = _clamp(now, row[0], row[1])
                blocked = max(blocked, now + seconds)
                conn.execute("UPDATE gate SET next_at=?, blocked_until=? WHERE provider=?",
                             (next_at, blocked, provider))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except (sqlite3.Error, OSError) as exc:
            self._warn(exc)
            with self._memory_lock:
                state = self._memory.setdefault(provider, [now, 0.0])
                state[0], state[1] = _clamp(now, state[0], state[1])
                state[1] = max(state[1], now + seconds)

    def snapshot(self) -> dict:
        """Per-provider state for diagnostics."""
        try:
            rows = self._conn().execute(
                "SELECT provider, next_at, blocked_until, day, day_count FROM gate").fetchall()
        except (sqlite3.Error, OSError):
            return {}
        return {r[0]: {"next_at": r[1], "blocked_until": r[2], "day": r[3], "day_count": r[4]}
                for r in rows}

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
        self._local.conn = None

    # -- shared (SQLite) path ------------------------------------------------

    def _conn(self):
        pid = os.getpid()
        conn = getattr(self._local, "conn", None)
        if conn is not None and self._local.pid == pid:
            return conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            # Two processes opening a new file at once can collide on the WAL switch,
            # which SQLite does not wait for; retry briefly (real time, not the injected clock).
            for attempt in range(20):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute(_SCHEMA)
                    break
                except sqlite3.OperationalError:
                    if attempt == 19:
                        raise
                    time.sleep(0.05)
            conn.execute("PRAGMA synchronous=NORMAL")
        except BaseException:
            conn.close()
            raise
        self._local.conn, self._local.pid = conn, pid
        return conn

    @staticmethod
    def _row(conn, provider, now):
        conn.execute(
            "INSERT OR IGNORE INTO gate (provider, next_at) VALUES (?, ?)", (provider, now))
        return conn.execute(
            "SELECT next_at, blocked_until, day, day_count FROM gate WHERE provider=?",
            (provider,)).fetchone()

    @staticmethod
    def _take_quota(conn, provider, start):
        """Reserve inside the spacing transaction, across midnight and process restarts."""
        limit, window = _QUOTAS[provider]
        conn.execute("CREATE TABLE IF NOT EXISTS quota (provider TEXT, starts REAL)")
        conn.execute("DELETE FROM quota WHERE provider=? AND starts<=?", (provider, start - window))
        used = conn.execute("SELECT COUNT(*) FROM quota WHERE provider=?", (provider,)).fetchone()[0]
        if used >= limit:
            return False
        conn.execute("INSERT INTO quota VALUES (?, ?)", (provider, start))
        return True

    def _reserve_shared(self, provider, max_wait):
        interval = self.interval(provider)
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = self._clock()  # read after the lock, so waiting for it cannot make it stale
            next_at, blocked, day, count = self._row(conn, provider, now)
            next_at, blocked = _clamp(now, next_at, blocked)
            start = max(now, next_at, blocked)
            if start - now > max_wait or (
                    provider in _QUOTAS and not self._take_quota(conn, provider, start)):
                conn.execute("ROLLBACK")
                return None
            today = time.strftime("%Y-%m-%d", time.localtime(now))
            count = count + 1 if day == today else 1
            conn.execute(
                "UPDATE gate SET next_at=?, blocked_until=?, day=?, day_count=? WHERE provider=?",
                (start + interval, blocked, today, count, provider))
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return start - now

    # -- fallback (in-process) path ------------------------------------------

    def _reserve_memory(self, provider, max_wait):
        interval = self.interval(provider) * FALLBACK_FACTOR
        with self._memory_lock:
            now = self._clock()
            state = self._memory.setdefault(provider, [now, 0.0])
            state[0], state[1] = _clamp(now, state[0], state[1])
            start = max(now, state[0], state[1])
            if start - now > max_wait:
                return None
            state[0] = start + interval
            return start - now

    def _warn(self, exc):
        if not self._warned:
            self._warned = True
            logger.warning("Provider gate %s unavailable (%s); pacing in-process at %gx",
                           self.path, exc, FALLBACK_FACTOR)


def _clamp(now, next_at, blocked):
    """Bound what a wall-clock step back can do to a provider.

    A block is set at most MAX_PENALTY ahead, so one further ahead means the clock moved
    back. It is capped at MAX_PENALTY, not cleared: a penalty's real remaining time is
    never more than that, so a step back can delay a provider by at most MAX_PENALTY
    but never lifts a penalty early. A queued slot more than MAX_FUTURE_SLOT past the
    block is a clock step too and is reset to now.
    """
    blocked = min(blocked, now + MAX_PENALTY)
    if next_at - max(now, blocked) > MAX_FUTURE_SLOT:
        next_at = now
    return next_at, blocked


_default: ProviderGate | None = None
_default_lock = threading.Lock()


def default_gate(data_dir) -> ProviderGate:
    """Process-wide gate for the configured data directory."""
    global _default
    path = Path(data_dir) / GATE_FILE
    with _default_lock:
        if _default is None or _default.path != path:
            _default = ProviderGate(path)
        return _default


WORKER_MAX_WAIT = 600.0  # background callers queue for a slot; they never refuse in practice


class Lane:
    """One provider's view of a gate: what a caller holds instead of a private pacer."""

    def __init__(self, gate: ProviderGate, provider: str, max_wait: float = WORKER_MAX_WAIT):
        self.gate, self.provider, self.max_wait = gate, provider, max_wait

    def acquire(self, max_wait: float | None = None) -> bool:
        """Wait for the next slot; False only when it is further off than ``max_wait``
        (this lane's own limit unless the caller, say with a request deadline, passes one)."""
        return self.gate.reserve(self.provider, self.max_wait if max_wait is None else max_wait)

    def penalize(self, seconds: float | None, default: float = 60.0) -> None:
        """Block the provider after a 429 or 503 (``seconds`` is Retry-After when it was sent)."""
        self.gate.penalize(self.provider, seconds if seconds and seconds > 0 else default)

    def penalize_response(self, response, default: float = 60.0) -> bool:
        """Penalize after an HTTP 429 or 503 response (honouring Retry-After); True if it was one."""
        if getattr(response, "status_code", None) not in (429, 503):
            return False
        try:
            retry = float((getattr(response, "headers", None) or {}).get("Retry-After"))
        except (TypeError, ValueError):
            retry = None
        self.penalize(retry, default)
        return True


def shared_gate() -> ProviderGate:
    """The gate for the configured data directory (same resolution as the server's DATA_DIR)."""
    from settings.data_directory import resolve_data_dir
    return default_gate(resolve_data_dir(os.environ, Path(__file__).resolve().parent.parent / "navidrome_server.py"))


def musicbrainz_lane(max_wait: float = WORKER_MAX_WAIT) -> Lane:
    return Lane(shared_gate(), "musicbrainz", max_wait)


def apple_music_lane(max_wait: float = WORKER_MAX_WAIT) -> Lane:
    return Lane(shared_gate(), "apple_music", max_wait)


def amar_lane(max_wait: float = WORKER_MAX_WAIT) -> Lane:
    return Lane(shared_gate(), "amar", max_wait)
