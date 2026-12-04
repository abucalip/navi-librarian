"""SQLite persistence for discovery lists and feedback.

This module deliberately knows nothing about Navidrome, recommendation logic, or
server initialization, so its storage behavior can be tested through normal imports.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from collections.abc import Callable, Mapping
from os import PathLike
from typing import Any


def _ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_lists (
            name TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            generated_at REAL NOT NULL
        )
        """
    )


def init_discovery_db(database_path: str | PathLike[str]) -> None:
    """Initialize the shared feedback, list, and acquisition tables."""
    with sqlite3.connect(database_path, timeout=10) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS discovery_feedback (
                scope TEXT NOT NULL,
                artist_key TEXT NOT NULL,
                album_key TEXT NOT NULL DEFAULT '',
                artist TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope, artist_key, album_key)
            )
        """)
        _ensure_schema(db)
        db.execute("""
            CREATE TABLE IF NOT EXISTS discovery_acquisitions (
                artist_key TEXT NOT NULL,
                album_key TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT NOT NULL,
                status TEXT NOT NULL,
                details_json TEXT NOT NULL DEFAULT '{}',
                candidate_json TEXT NOT NULL DEFAULT '{}',
                settings_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (artist_key, album_key)
            )
        """)
        db.commit()


def read_feedback_rows(database_path: str | PathLike[str]) -> list[dict[str, Any]]:
    """Read discovery feedback with its stored metadata decoded."""
    init_discovery_db(database_path)
    with sqlite3.connect(database_path, timeout=10) as db:
        rows = db.execute(
            "SELECT scope, artist_key, album_key, artist, album, status, metadata_json, created_at, updated_at "
            "FROM discovery_feedback"
        ).fetchall()
    return [
        {
            "scope": row[0], "artist_key": row[1], "album_key": row[2],
            "artist": row[3], "album": row[4], "status": row[5],
            "metadata": json.loads(row[6] or "{}"),
            "created_at": row[7], "updated_at": row[8],
        }
        for row in rows
    ]


def save_feedback(
    database_path: str | PathLike[str],
    scope: str,
    artist: str,
    album: str,
    status: str,
    metadata: dict[str, Any] | None = None,
    *,
    music_key: Callable[[str], str],
    now_fn: Callable[[], float] = time.time,
) -> None:
    """Upsert a row in an initialized store, preserving its creation time."""
    now = now_fn()
    artist_key = music_key(artist)
    album_key = music_key(album) if album else ""
    if not artist_key:
        raise ValueError("artist is required")
    if scope == "album" and not album_key:
        raise ValueError("album is required for album feedback")
    with sqlite3.connect(database_path, timeout=10) as db:
        db.execute(
            "INSERT INTO discovery_feedback "
            "(scope, artist_key, album_key, artist, album, status, metadata_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(scope, artist_key, album_key) DO UPDATE SET "
            "artist=excluded.artist, album=excluded.album, status=excluded.status, "
            "metadata_json=excluded.metadata_json, updated_at=excluded.updated_at",
            (
                scope, artist_key, album_key, artist.strip(), (album or "").strip(),
                status, json.dumps(metadata or {}, ensure_ascii=False), now, now,
            ),
        )
        db.commit()


def delete_for_me_feedback(
    database_path: str | PathLike[str],
    artist: str,
    album: str,
    *,
    music_key: Callable[[str], str],
) -> None:
    """Remove a bookmark for one album."""
    init_discovery_db(database_path)
    with sqlite3.connect(database_path, timeout=10) as db:
        db.execute(
            "DELETE FROM discovery_feedback "
            "WHERE scope='album' AND artist_key=? AND album_key=? AND status='for_me'",
            (music_key(artist), music_key(album)),
        )


def set_feedback(
    database_path: str | PathLike[str],
    artist: str,
    album: str,
    action: str,
    metadata_json: str = "{}",
    *,
    music_key: Callable[[str], str],
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Apply a discovery feedback action and return the result for the caller."""
    if action not in {"save", "dismiss", "dismiss_artist", "remove_for_me"}:
        return {
            "ok": False,
            "error": "action must be save, dismiss, dismiss_artist, or remove_for_me",
        }
    if not artist.strip() or not album.strip():
        return {"ok": False, "error": "artist and album are required"}
    try:
        metadata = json.loads(metadata_json or "{}")
        if not isinstance(metadata, dict):
            metadata = {}
    except (ValueError, TypeError):
        metadata = {}

    try:
        if action == "remove_for_me":
            delete_for_me_feedback(database_path, artist, album, music_key=music_key)
        else:
            status = "for_me" if action == "save" else "not_for_me"
            save_feedback(
                database_path, "album", artist, album, status, metadata,
                music_key=music_key, now_fn=now_fn,
            )
            if action == "dismiss_artist":
                save_feedback(
                    database_path, "artist", artist, "", "not_for_me_artist", {},
                    music_key=music_key, now_fn=now_fn,
                )
        return {"ok": True, "action": action, "artist": artist.strip(), "album": album.strip()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def read_list(database_path: str | PathLike[str], name: str) -> dict[str, Any] | None:
    """Read one cached list, returning None when absent or malformed."""
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        row = db.execute(
            "SELECT payload_json, generated_at FROM discovery_lists WHERE name = ?",
            (name,),
        ).fetchone()

    if row is None:
        return None
    try:
        payload = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    return {"payload": payload, "generated_at": row[1]}



def delete_numbered_below(
    database_path: str | PathLike[str],
    namespace: str,
    generation: int,
) -> int:
    """Delete cached lists named ``{namespace}{n}:...`` where ``n`` is an integer below ``generation``.

    The number is compared as an integer, so ``identity:navidrome10:...`` is not treated as
    generation 1. Names that do not follow the pattern are left alone. Read and delete run in
    one transaction, so the rows removed are exactly those selected.
    """
    removed = 0
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        rows = db.execute(
            "SELECT name FROM discovery_lists WHERE substr(name, 1, ?) = ?",
            (len(namespace), namespace),
        ).fetchall()
        stale = []
        for (name,) in rows:
            number, separator, _ = name[len(namespace):].partition(":")
            if separator and number.isdigit() and int(number) < generation:
                stale.append(name)
        for name in stale:
            removed += db.execute("DELETE FROM discovery_lists WHERE name = ?", (name,)).rowcount
    return removed


def delete_list(database_path: str | PathLike[str], name: str) -> int:
    """Delete one cached list. Returns the number of rows removed (0 or 1)."""
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        return db.execute("DELETE FROM discovery_lists WHERE name = ?", (name,)).rowcount


def read_prefix(database_path: str | PathLike[str], prefix: str) -> dict[str, Any]:
    """Return every cached list whose name starts with ``prefix``, keyed by full name.

    Prefixes are compared as plain text. Malformed payloads are left out.
    """
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        rows = db.execute(
            "SELECT name, payload_json FROM discovery_lists WHERE substr(name, 1, ?) = ?",
            (len(prefix), prefix),
        ).fetchall()
    found: dict[str, Any] = {}
    for name, payload_json in rows:
        try:
            found[name] = json.loads(payload_json)
        except (ValueError, TypeError):
            continue
    return found


def write_many(database_path: str | PathLike[str], lists: Mapping[str, Any]) -> None:
    """Store several lists in one transaction, so a batch is either all written or none."""
    if not lists:
        return
    now = time.time()
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        db.executemany(
            "INSERT INTO discovery_lists(name, payload_json, generated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET payload_json = excluded.payload_json, "
            "generated_at = excluded.generated_at",
            [(name, json.dumps(payload, ensure_ascii=False), now) for name, payload in lists.items()],
        )


def delete_prefix_except(
    database_path: str | PathLike[str],
    prefix: str,
    keep_prefix: str,
) -> int:
    """Delete cached lists whose name starts with ``prefix`` but not with ``keep_prefix``.

    Prefixes are compared as plain text, not LIKE patterns, so names with ``%`` or ``_`` are
    matched exactly. ``keep_prefix`` must start with ``prefix``. Returns the number of rows removed.
    """
    if not keep_prefix.startswith(prefix):
        raise ValueError("keep_prefix must start with prefix")
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        cursor = db.execute(
            "DELETE FROM discovery_lists "
            "WHERE substr(name, 1, ?) = ? AND substr(name, 1, ?) <> ?",
            (len(prefix), prefix, len(keep_prefix), keep_prefix),
        )
        return cursor.rowcount


_RECOMMENDATION_HISTORY_RETENTION_SECONDS = 30 * 24 * 60 * 60
_RECOMMENDATION_HISTORY_MAX_ROWS = 2000


def recommendation_identity_hash(recommendation: dict[str, Any]) -> str | None:
    """Return a SHA-256 hash of normalized artist/album identity."""
    import hashlib
    import unicodedata

    artist = " ".join(
        unicodedata.normalize("NFKC", str(recommendation.get("artist") or ""))
        .casefold().split()
    )
    album = " ".join(
        unicodedata.normalize("NFKC", str(recommendation.get("album") or ""))
        .casefold().split()
    )
    if not artist or not album:
        return None
    return hashlib.sha256(f"{artist}\0{album}".encode("utf-8")).hexdigest()


def _recommendation_identity_hash(recommendation: dict[str, Any]) -> str | None:
    """Compatibility alias for the persisted-history identity contract."""
    return recommendation_identity_hash(recommendation)


def _ensure_recommendation_history_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS recommendation_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            generated_at REAL NOT NULL,
            identity_hash TEXT NOT NULL,
            rank INTEGER NOT NULL CHECK (rank >= 1)
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_recommendation_history_identity_time "
        "ON recommendation_history(identity_hash, generated_at DESC)"
    )


def _record_recommendation_batch_db(
    db: sqlite3.Connection,
    recommendations: list[Any],
    *,
    generated_at: float,
) -> int:
    """Append a bounded, identity-hashed snapshot of a successfully stored list."""
    _ensure_recommendation_history_schema(db)
    rows = []
    for rank, recommendation in enumerate(recommendations[:20], start=1):
        if not isinstance(recommendation, dict):
            continue
        identity_hash = _recommendation_identity_hash(recommendation)
        if identity_hash:
            rows.append((generated_at, identity_hash, rank))
    if rows:
        db.executemany(
            "INSERT INTO recommendation_history(generated_at, identity_hash, rank) VALUES (?, ?, ?)",
            rows,
        )
    db.execute(
        "DELETE FROM recommendation_history WHERE generated_at < ?",
        (generated_at - _RECOMMENDATION_HISTORY_RETENTION_SECONDS,),
    )
    db.execute(
        "DELETE FROM recommendation_history WHERE id NOT IN "
        "(SELECT id FROM recommendation_history ORDER BY generated_at DESC, id DESC LIMIT ?)",
        (_RECOMMENDATION_HISTORY_MAX_ROWS,),
    )
    return len(rows)


def recent_recommendation_history(
    database_path: str | PathLike[str],
    *,
    now: float | None = None,
    within_seconds: float = _RECOMMENDATION_HISTORY_RETENTION_SECONDS,
) -> list[dict[str, Any]]:
    """Return recent hashed identities and rank/timestamp, newest occurrence first."""
    timestamp = time.time() if now is None else float(now)
    if within_seconds < 0 or not math.isfinite(float(within_seconds)):
        raise ValueError("within_seconds must be finite and non-negative")
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_recommendation_history_schema(db)
        rows = db.execute(
            "SELECT identity_hash, generated_at, rank FROM recommendation_history "
            "WHERE generated_at >= ? AND generated_at <= ? "
            "ORDER BY generated_at DESC, id DESC LIMIT ?",
            (timestamp - float(within_seconds), timestamp, _RECOMMENDATION_HISTORY_MAX_ROWS),
        ).fetchall()
    return [
        {"identity_hash": row[0], "generated_at": row[1], "rank": row[2]}
        for row in rows
    ]


def write_list(
    database_path: str | PathLike[str],
    name: str,
    payload: Any,
    *,
    generated_at: float | None = None,
) -> None:
    """Atomically replace a cached list payload and its generation timestamp."""
    timestamp = time.time() if generated_at is None else float(generated_at)
    encoded = json.dumps(payload, ensure_ascii=False)
    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        db.execute(
            "INSERT OR REPLACE INTO discovery_lists "
            "(name, payload_json, generated_at) VALUES (?, ?, ?)",
            (name, encoded, timestamp),
        )
        if name == "personal" and isinstance(payload, dict):
            recommendations = payload.get("recommendations")
            if isinstance(recommendations, list):
                _record_recommendation_batch_db(db, recommendations, generated_at=timestamp)
        db.commit()


def record_discovery_refresh_outcome(
    database_path: str | PathLike[str],
    *,
    list_name: str,
    origin: str,
    status: str,
    generated_at: float | None = None,
    item_count: int | None = None,
    error_type: str | None = None,
) -> dict[str, Any]:
    """Persist only the latest bounded refresh outcome per list and trigger."""
    import re

    if list_name != "personal":
        raise ValueError("unsupported discovery list for refresh diagnostics")
    if origin not in {"manual", "scheduler", "read"}:
        raise ValueError("unsupported discovery refresh origin")
    if status not in {"success", "error", "already_running", "rejected"}:
        raise ValueError("unsupported discovery refresh status")
    if item_count is not None and (type(item_count) is not int or item_count < 0):
        raise ValueError("item_count must be a non-negative integer")
    if error_type is not None and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", error_type):
        error_type = "OtherError"

    timestamp = time.time() if generated_at is None else float(generated_at)
    outcome = {
        "list_name": list_name,
        "origin": origin,
        "status": status,
        "generated_at": timestamp,
        "item_count": item_count,
        "error_type": error_type,
    }
    with sqlite3.connect(database_path, timeout=10) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS discovery_refresh_outcomes (
                list_name TEXT NOT NULL,
                origin TEXT NOT NULL,
                status TEXT NOT NULL,
                generated_at REAL NOT NULL,
                item_count INTEGER,
                error_type TEXT,
                PRIMARY KEY (list_name, origin)
            )"""
        )
        db.execute(
            """INSERT OR REPLACE INTO discovery_refresh_outcomes
            (list_name, origin, status, generated_at, item_count, error_type)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (list_name, origin, status, timestamp, item_count, error_type),
        )
        db.commit()
    return outcome


def record_recommendation_pool_diagnostic(
    database_path: str | PathLike[str],
    recording_mbids: list[str],
    recommendation_keys: list[str],
    metrics: dict[str, Any],
    *,
    generated_at: float | None = None,
) -> dict[str, Any]:
    """Persist one bounded, privacy-conscious recommendation-pool snapshot.

    Raw recording MBIDs and album identities are never stored. SHA-256 hashes
    allow set-overlap comparisons with the preceding refresh; only the latest
    snapshot is retained.
    """
    import hashlib

    def digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    timestamp = time.time() if generated_at is None else float(generated_at)
    recording_hashes = sorted({digest(str(value)) for value in recording_mbids if value})[:100]
    recommendation_hashes = sorted({digest(str(value)) for value in recommendation_keys if value})[:20]
    pool_fingerprint = digest("\n".join(recording_hashes))
    recommendation_fingerprint = digest("\n".join(recommendation_hashes))

    with sqlite3.connect(database_path, timeout=10) as db:
        _ensure_schema(db)
        db.execute(
            """CREATE TABLE IF NOT EXISTS recommendation_pool_diagnostics (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                generated_at REAL NOT NULL,
                pool_fingerprint TEXT NOT NULL,
                recording_hashes_json TEXT NOT NULL,
                recommendation_fingerprint TEXT NOT NULL,
                recommendation_hashes_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL
            )"""
        )
        previous = db.execute(
            "SELECT recording_hashes_json, recommendation_hashes_json "
            "FROM recommendation_pool_diagnostics WHERE id = 1"
        ).fetchone()
        previous_recordings = set(json.loads(previous[0])) if previous else set()
        previous_recommendations = set(json.loads(previous[1])) if previous else set()
        current_recordings = set(recording_hashes)
        current_recommendations = set(recommendation_hashes)

        def jaccard(left: set[str], right: set[str]) -> float | None:
            if not left and not right:
                return None
            union = left | right
            return round(len(left & right) / len(union), 6) if union else None

        diagnostic = {
            "generated_at": timestamp,
            "refresh_origin": (
                metrics.get("refresh_origin")
                if metrics.get("refresh_origin") in {"direct_api", "manual", "scheduler", "read"}
                else "unspecified"
            ),
            "cf_pool_fingerprint": pool_fingerprint,
            "cf_recordings_returned": int(metrics.get("cf_recordings_returned", len(recording_mbids))),
            "cf_recordings_with_metadata": int(metrics.get("cf_recordings_resolved", 0)),
            "resolved_album_count": int(metrics.get("resolved_album_count", 0)),
            "cf_recording_jaccard_previous": jaccard(previous_recordings, current_recordings) if previous else None,
            "final_list_fingerprint": recommendation_fingerprint,
            "final_list_jaccard_previous": jaccard(previous_recommendations, current_recommendations) if previous else None,
            "supplementary_cache_hits": int(metrics.get("supplementary_cache_hits", 0)),
            "supplementary_cache_misses": int(metrics.get("supplementary_cache_misses", 0)),
            "candidate_counts_by_source": dict(metrics.get("candidate_counts_by_source", {})),
            "candidate_diagnostics": metrics.get("candidate_diagnostics", {}),
            "profile_list_generated_at": timestamp,
        }
        db.execute(
            """INSERT OR REPLACE INTO recommendation_pool_diagnostics
            (id, generated_at, pool_fingerprint, recording_hashes_json,
             recommendation_fingerprint, recommendation_hashes_json, metrics_json)
            VALUES (1, ?, ?, ?, ?, ?, ?)""",
            (timestamp, pool_fingerprint, json.dumps(recording_hashes),
             recommendation_fingerprint, json.dumps(recommendation_hashes),
             json.dumps(diagnostic, ensure_ascii=False, sort_keys=True)),
        )
        db.commit()
    # Keep the trigger in persisted metrics only; do not expand the API payload.
    public_diagnostic = dict(diagnostic)
    public_diagnostic.pop("refresh_origin", None)
    public_diagnostic.pop("candidate_diagnostics", None)
    return public_diagnostic

def record_recommendation_diagnostics(
    database_path: str | PathLike[str],
    gathered: dict[str, Any],
    albums: Any,
    recommendations: list[dict[str, Any]],
    *,
    refresh_origin: str = "direct_api",
    candidate_diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist the bounded pool snapshot using the completed gathering result."""
    from collections import Counter
    from discovery.candidate_supply import summarize_candidate_stages
    from recommendation.diagnostics import summarize_candidate_diagnostics

    from recommendation_run_metrics import snapshot_and_reset

    albums = list(albums)
    aggregate = summarize_candidate_diagnostics(gathered, candidate_diagnostics or [])
    aggregate["run_metrics"] = snapshot_and_reset()
    aggregate["candidate_supply"] = {
        **aggregate["candidate_supply"],
        "stages": summarize_candidate_stages(albums, candidate_diagnostics or []),
    }
    return record_recommendation_pool_diagnostic(
        database_path,
        gathered.get("cf_recording_mbids", []),
        [
            f"{item.get('artist', '')}|{item.get('album', '')}"
            for item in recommendations
        ],
        {
            "refresh_origin": refresh_origin,
            "cf_recordings_returned": gathered.get("cf_recordings_returned", 0),
            "cf_recordings_resolved": gathered.get("cf_recordings_resolved", 0),
            "resolved_album_count": len(albums),
            "supplementary_cache_hits": gathered.get("supplementary_cache_hits", 0),
            "supplementary_cache_misses": gathered.get("supplementary_cache_misses", 0),
            "candidate_counts_by_source": dict(Counter(
                item.get("discovery_source", "listenbrainz") for item in albums
            )),
            "candidate_diagnostics": aggregate,
        },
    )

