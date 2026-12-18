"""Local peer reputation memory and cross-job active peer spreading."""
from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from os import PathLike
from typing import Any, NamedTuple

DECAY_HALF_LIFE_SECONDS = 14.0 * 24.0 * 3600.0
EMA_ALPHA = 0.35
FAILURE_COOLDOWN_SECONDS = 30.0 * 60.0
SLOW_COOLDOWN_SECONDS = 10.0 * 60.0
MAX_COOLDOWN_SECONDS = 2.0 * 3600.0


class PeerScore(NamedTuple):
    """Derived peer quality metrics used for candidate ranking."""

    in_cooldown: bool
    effective_speed_bps: float
    reliability: float
    observed: bool
    cooldown_remaining_seconds: float


def _decay_factor(elapsed_seconds: float) -> float:
    if elapsed_seconds <= 0:
        return 1.0
    return math.pow(0.5, elapsed_seconds / DECAY_HALF_LIFE_SECONDS)


def _normalize_peer(username: str) -> str:
    return str(username or "").strip().casefold()


class PeerReputationStore:
    """SQLite-backed, time-decaying peer speed and reliability memory."""

    def __init__(
        self,
        db_path: str | PathLike[str] | Callable[[], str | PathLike[str]],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._db_path = db_path
        self._clock = clock
        self._lock = threading.Lock()

    def _resolve_path(self) -> str | PathLike[str]:
        return self._db_path() if callable(self._db_path) else self._db_path

    def _ensure_schema(self, db: sqlite3.Connection) -> None:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS slskd_peer_reputation (
                peer_key TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                ema_speed_bps REAL NOT NULL DEFAULT 0.0,
                ema_ttfb_seconds REAL NOT NULL DEFAULT 0.0,
                completed_tracks REAL NOT NULL DEFAULT 0.0,
                failed_tracks REAL NOT NULL DEFAULT 0.0,
                slow_switches REAL NOT NULL DEFAULT 0.0,
                cooldown_until REAL NOT NULL DEFAULT 0.0,
                updated_at REAL NOT NULL
            )
            """
        )

    def _read_decayed_row(
        self, db: sqlite3.Connection, peer_key: str, now: float
    ) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT username, ema_speed_bps, ema_ttfb_seconds, completed_tracks, "
            "failed_tracks, slow_switches, cooldown_until, updated_at "
            "FROM slskd_peer_reputation WHERE peer_key = ?",
            (peer_key,),
        ).fetchone()
        if row is None:
            return None
        factor = _decay_factor(max(0.0, now - float(row[7] or 0.0)))
        return {
            "username": row[0],
            "ema_speed_bps": float(row[1] or 0.0),
            "ema_ttfb_seconds": float(row[2] or 0.0),
            "completed_tracks": float(row[3] or 0.0) * factor,
            "failed_tracks": float(row[4] or 0.0) * factor,
            "slow_switches": float(row[5] or 0.0) * factor,
            "cooldown_until": float(row[6] or 0.0),
            "updated_at": float(row[7] or 0.0),
        }

    def _upsert_row(self, db: sqlite3.Connection, peer_key: str, data: dict[str, Any], now: float) -> None:
        db.execute(
            """
            INSERT INTO slskd_peer_reputation (
                peer_key, username, ema_speed_bps, ema_ttfb_seconds,
                completed_tracks, failed_tracks, slow_switches, cooldown_until, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(peer_key) DO UPDATE SET
                username=excluded.username,
                ema_speed_bps=excluded.ema_speed_bps,
                ema_ttfb_seconds=excluded.ema_ttfb_seconds,
                completed_tracks=excluded.completed_tracks,
                failed_tracks=excluded.failed_tracks,
                slow_switches=excluded.slow_switches,
                cooldown_until=excluded.cooldown_until,
                updated_at=excluded.updated_at
            """,
            (
                peer_key,
                data["username"],
                data["ema_speed_bps"],
                data["ema_ttfb_seconds"],
                data["completed_tracks"],
                data["failed_tracks"],
                data["slow_switches"],
                data["cooldown_until"],
                now,
            ),
        )

    def record_completion(
        self,
        username: str,
        *,
        speed_bps: float = 0.0,
        ttfb_seconds: float | None = None,
        now: float | None = None,
    ) -> None:
        """Record a cleanly completed track transfer for a peer."""
        peer_key = _normalize_peer(username)
        if not peer_key:
            return
        ts = self._clock() if now is None else float(now)
        observed_speed = max(0.0, float(speed_bps or 0.0))
        with self._lock:
            with closing(sqlite3.connect(self._resolve_path(), timeout=10)) as db:
                self._ensure_schema(db)
                cur = self._read_decayed_row(db, peer_key, ts) or {
                    "username": username.strip(),
                    "ema_speed_bps": 0.0,
                    "ema_ttfb_seconds": 0.0,
                    "completed_tracks": 0.0,
                    "failed_tracks": 0.0,
                    "slow_switches": 0.0,
                    "cooldown_until": 0.0,
                }
                cur["username"] = username.strip()
                if observed_speed > 0:
                    if cur["ema_speed_bps"] > 0:
                        cur["ema_speed_bps"] = (
                            (1.0 - EMA_ALPHA) * cur["ema_speed_bps"] + EMA_ALPHA * observed_speed
                        )
                    else:
                        cur["ema_speed_bps"] = observed_speed
                if ttfb_seconds is not None and ttfb_seconds >= 0:
                    if cur["ema_ttfb_seconds"] > 0:
                        cur["ema_ttfb_seconds"] = (
                            (1.0 - EMA_ALPHA) * cur["ema_ttfb_seconds"] + EMA_ALPHA * float(ttfb_seconds)
                        )
                    else:
                        cur["ema_ttfb_seconds"] = float(ttfb_seconds)
                cur["completed_tracks"] += 1.0
                # A clean completion clears any stale cooldown.
                cur["cooldown_until"] = 0.0
                self._upsert_row(db, peer_key, cur, ts)
                db.commit()

    def record_failure(self, username: str, *, now: float | None = None) -> None:
        """Record a failed, rejected, or aborted track transfer for a peer."""
        peer_key = _normalize_peer(username)
        if not peer_key:
            return
        ts = self._clock() if now is None else float(now)
        with self._lock:
            with closing(sqlite3.connect(self._resolve_path(), timeout=10)) as db:
                self._ensure_schema(db)
                cur = self._read_decayed_row(db, peer_key, ts) or {
                    "username": username.strip(),
                    "ema_speed_bps": 0.0,
                    "ema_ttfb_seconds": 0.0,
                    "completed_tracks": 0.0,
                    "failed_tracks": 0.0,
                    "slow_switches": 0.0,
                    "cooldown_until": 0.0,
                }
                cur["username"] = username.strip()
                cur["failed_tracks"] += 1.0
                total = cur["completed_tracks"] + cur["failed_tracks"]
                fail_rate = cur["failed_tracks"] / total if total > 0 else 1.0
                if cur["failed_tracks"] >= 1.95 and fail_rate >= 0.5:
                    duration = min(
                        MAX_COOLDOWN_SECONDS,
                        FAILURE_COOLDOWN_SECONDS * max(1.0, min(4.0, cur["failed_tracks"] - 1.0)),
                    )
                    cur["cooldown_until"] = max(cur["cooldown_until"], ts + duration)
                self._upsert_row(db, peer_key, cur, ts)
                db.commit()

    def record_slow_switch(
        self,
        username: str,
        *,
        speed_bps: float = 0.0,
        now: float | None = None,
    ) -> None:
        """Record a slow-track or queue-stall switch away from a peer."""
        peer_key = _normalize_peer(username)
        if not peer_key:
            return
        ts = self._clock() if now is None else float(now)
        observed_speed = max(0.0, float(speed_bps or 0.0))
        with self._lock:
            with closing(sqlite3.connect(self._resolve_path(), timeout=10)) as db:
                self._ensure_schema(db)
                cur = self._read_decayed_row(db, peer_key, ts) or {
                    "username": username.strip(),
                    "ema_speed_bps": 0.0,
                    "ema_ttfb_seconds": 0.0,
                    "completed_tracks": 0.0,
                    "failed_tracks": 0.0,
                    "slow_switches": 0.0,
                    "cooldown_until": 0.0,
                }
                cur["username"] = username.strip()
                cur["slow_switches"] += 1.0
                if observed_speed > 0:
                    if cur["ema_speed_bps"] > 0:
                        cur["ema_speed_bps"] = (
                            (1.0 - EMA_ALPHA) * cur["ema_speed_bps"] + EMA_ALPHA * observed_speed
                        )
                    else:
                        cur["ema_speed_bps"] = observed_speed
                if cur["slow_switches"] >= 1.95:
                    duration = min(
                        MAX_COOLDOWN_SECONDS,
                        SLOW_COOLDOWN_SECONDS * max(1.0, min(4.0, cur["slow_switches"] - 1.0)),
                    )
                    cur["cooldown_until"] = max(cur["cooldown_until"], ts + duration)
                self._upsert_row(db, peer_key, cur, ts)
                db.commit()

    def score_peer(
        self,
        username: str,
        *,
        advertised_speed: float = 0.0,
        now: float | None = None,
    ) -> PeerScore:
        """Return effective speed, reliability, and cooldown state for a peer."""
        peer_key = _normalize_peer(username)
        adv = max(0.0, float(advertised_speed or 0.0))
        if not peer_key:
            return PeerScore(False, adv, 0.5, False, 0.0)
        ts = self._clock() if now is None else float(now)
        try:
            with self._lock:
                with closing(sqlite3.connect(self._resolve_path(), timeout=10)) as db:
                    self._ensure_schema(db)
                    row = self._read_decayed_row(db, peer_key, ts)
        except sqlite3.Error:
            return PeerScore(False, adv, 0.5, False, 0.0)

        if row is None:
            return PeerScore(False, adv, 0.5, False, 0.0)

        completed = row["completed_tracks"]
        failed = row["failed_tracks"]
        slow = row["slow_switches"]
        # Laplace-smoothed reliability in [0, 1]
        reliability = (completed + 1.0) / (completed + failed + 0.5 * slow + 2.0)
        cooldown_rem = max(0.0, row["cooldown_until"] - ts)
        in_cooldown = cooldown_rem > 0.0
        if row["ema_speed_bps"] > 0:
            effective_speed = row["ema_speed_bps"]
        else:
            effective_speed = adv
        return PeerScore(
            in_cooldown=in_cooldown,
            effective_speed_bps=effective_speed,
            reliability=round(reliability, 4),
            observed=True,
            cooldown_remaining_seconds=round(cooldown_rem, 1),
        )

    def list_peers(self, *, limit: int = 100, now: float | None = None) -> list[dict[str, Any]]:
        """Return observed peer reputation records for diagnostics."""
        ts = self._clock() if now is None else float(now)
        try:
            with self._lock:
                with closing(sqlite3.connect(self._resolve_path(), timeout=10)) as db:
                    self._ensure_schema(db)
                    rows = db.execute(
                        "SELECT username, ema_speed_bps, ema_ttfb_seconds, completed_tracks, "
                        "failed_tracks, slow_switches, cooldown_until, updated_at "
                        "FROM slskd_peer_reputation ORDER BY updated_at DESC LIMIT ?",
                        (max(1, min(int(limit), 500)),),
                    ).fetchall()
        except sqlite3.Error:
            return []

        items: list[dict[str, Any]] = []
        for row in rows:
            factor = _decay_factor(max(0.0, ts - float(row[7] or 0.0)))
            completed = float(row[3] or 0.0) * factor
            failed = float(row[4] or 0.0) * factor
            slow = float(row[5] or 0.0) * factor
            reliability = (completed + 1.0) / (completed + failed + 0.5 * slow + 2.0)
            cooldown_rem = max(0.0, float(row[6] or 0.0) - ts)
            items.append({
                "username": row[0],
                "ema_speed_bps": int(row[1] or 0.0),
                "ema_ttfb_seconds": round(float(row[2] or 0.0), 2),
                "completed_tracks": round(completed, 2),
                "failed_tracks": round(failed, 2),
                "slow_switches": round(slow, 2),
                "reliability": round(reliability, 3),
                "in_cooldown": cooldown_rem > 0.0,
                "cooldown_remaining_seconds": int(cooldown_rem),
            })
        return items


class ActivePeerRegistry:
    """In-memory map of peers currently serving active acquisition jobs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._peer_jobs: dict[str, set[str]] = {}

    def acquire_peer(self, job_id: str, username: str) -> None:
        peer_key = _normalize_peer(username)
        if not peer_key or not job_id:
            return
        with self._lock:
            self._peer_jobs.setdefault(peer_key, set()).add(job_id)

    def release_peer(self, job_id: str, username: str) -> None:
        peer_key = _normalize_peer(username)
        if not peer_key or not job_id:
            return
        with self._lock:
            jobs = self._peer_jobs.get(peer_key)
            if jobs:
                jobs.discard(job_id)
                if not jobs:
                    self._peer_jobs.pop(peer_key, None)

    def release_job(self, job_id: str) -> None:
        if not job_id:
            return
        with self._lock:
            empty = []
            for peer_key, jobs in self._peer_jobs.items():
                jobs.discard(job_id)
                if not jobs:
                    empty.append(peer_key)
            for peer_key in empty:
                self._peer_jobs.pop(peer_key, None)

    def set_job_peers(self, job_id: str, usernames: list[str] | set[str]) -> None:
        """Replace the set of peers currently claimed by a job."""
        if not job_id:
            return
        desired = {_normalize_peer(u) for u in usernames if _normalize_peer(u)}
        with self._lock:
            empty = []
            for peer_key, jobs in self._peer_jobs.items():
                if peer_key not in desired:
                    jobs.discard(job_id)
                    if not jobs:
                        empty.append(peer_key)
            for peer_key in empty:
                self._peer_jobs.pop(peer_key, None)
            for peer_key in desired:
                self._peer_jobs.setdefault(peer_key, set()).add(job_id)

    def active_job_count(self, username: str, *, exclude_job: str | None = None) -> int:
        peer_key = _normalize_peer(username)
        if not peer_key:
            return 0
        with self._lock:
            jobs = self._peer_jobs.get(peer_key)
            if not jobs:
                return 0
            if exclude_job:
                return sum(1 for item in jobs if item != exclude_job)
            return len(jobs)

    def busy_peers(self, *, exclude_job: str | None = None) -> set[str]:
        with self._lock:
            return {
                peer_key
                for peer_key, jobs in self._peer_jobs.items()
                if any(item != exclude_job for item in jobs)
            }


def rank_candidates(
    candidates: list[dict[str, Any]],
    *,
    reputation: PeerReputationStore | None = None,
    active_peers: ActivePeerRegistry | None = None,
    exclude_job: str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Rank album or track candidates using quality, reputation, slots, and cross-job spreading."""
    def sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
        username = str(item.get("username") or "")
        adv_speed = float(item.get("upload_speed") or 0.0)
        score = (
            reputation.score_peer(username, advertised_speed=adv_speed, now=now)
            if reputation is not None
            else PeerScore(False, adv_speed, 0.5, False, 0.0)
        )
        busy_count = (
            active_peers.active_job_count(username, exclude_job=exclude_job)
            if active_peers is not None
            else 0
        )
        has_free_slot = bool(item.get("has_free_upload_slot", True))
        queue_length = max(0, int(item.get("queue_length") or 0))
        clear_match = bool(item.get("clear_match", True))
        quality_rank = float(
            item.get("average_quality_rank")
            if item.get("average_quality_rank") is not None
            else item.get("quality_rank", 99)
        )
        confidence = float(item.get("confidence") or 0.0)
        file_count = int(item.get("file_count") or len(item.get("files") or []))
        return (
            not clear_match,
            score.in_cooldown,
            quality_rank,
            busy_count > 0,
            busy_count,
            not has_free_slot,
            queue_length,
            -round(score.reliability, 2),
            -score.effective_speed_bps,
            -confidence,
            -file_count,
        )

    return sorted(candidates, key=sort_key)
