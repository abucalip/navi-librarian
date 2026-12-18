"""Dependency-injected persistence for acquisition job state.

The legacy server supplies its existing schema initializer, database path,
identity normalization, clock, and shared transition lock.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import NamedTuple


class TrackStatus(NamedTuple):
    artist: str
    job_album: str
    album: str
    title: str
    status: str
    inbox_source: str | None
    recording_mbid: str | None


def save_job(artist, album, status, details=None, *, candidate=None, settings=None, services):
    """Insert/update one acquisition row while preserving saved metadata semantics."""
    init = services["init"]
    db_path = services["db_path"]
    music_key = services["music_key"]
    clock = services["clock"]
    init()
    now = clock()
    artist_key, album_key = music_key(artist), music_key(album)
    if not artist_key or not album_key:
        raise ValueError("artist and album are required")
    details = details or {}
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        # A write that omits "metadata" keeps the request metadata already stored (for example
        # the lens of a Get); a write that includes it, even {}, replaces it.
        if not details.get("quality_summary") or "metadata" not in details:
            previous = db.execute(
                "SELECT details_json FROM discovery_acquisitions "
                "WHERE artist_key=? AND album_key=?",
                (artist_key, album_key),
            ).fetchone()
            if previous:
                try:
                    previous_details = json.loads(previous[0] or "{}")
                except (ValueError, TypeError):
                    previous_details = {}
                if not isinstance(previous_details, dict):
                    previous_details = {}
                previous_quality = previous_details.get("quality_summary")
                if previous_quality and not details.get("quality_summary"):
                    details = {**details, "quality_summary": previous_quality}
                if "metadata" not in details and isinstance(previous_details.get("metadata"), dict):
                    details = {**details, "metadata": previous_details["metadata"]}
        db.execute(
            "INSERT INTO discovery_acquisitions "
            "(artist_key, album_key, artist, album, status, details_json, candidate_json, "
            "settings_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(artist_key, album_key) DO UPDATE SET "
            "artist=excluded.artist, album=excluded.album, status=excluded.status, "
            "details_json=excluded.details_json, "
            "candidate_json=CASE WHEN excluded.candidate_json='{}' THEN discovery_acquisitions.candidate_json ELSE excluded.candidate_json END, "
            "settings_json=CASE WHEN excluded.settings_json='{}' THEN discovery_acquisitions.settings_json ELSE excluded.settings_json END, "
            "updated_at=excluded.updated_at",
            (
                artist_key, album_key, artist.strip(), album.strip(), status,
                json.dumps({**details, "status": status, "updated_at": now}, ensure_ascii=False),
                json.dumps(candidate or {}, ensure_ascii=False),
                json.dumps(settings or {}, ensure_ascii=False), now, now,
            ),
        )
        db.commit()


def update_status(artist, album, status, details=None, *, services):
    """Persist acquisition state and best-effort mirror it to For Me.

    Return True only when the authoritative acquisition row was persisted.
    Feedback metadata is a secondary projection and must not turn a successful
    acquisition-state write into a reported persistence failure.
    """
    details = details or {}
    try:
        with services["transition_lock"]:
            if status != "dismissed" and services["is_dismissed"](artist, album):
                return False
            services["save_job"](artist, album, status, details)

            try:
                music_key = services["music_key"]
                identity = (music_key(artist), music_key(album))
                row = next((
                    item for item in services["feedback_rows"]()
                    if item["scope"] == "album" and item["status"] == "for_me"
                    and item["artist_key"] == identity[0] and item["album_key"] == identity[1]
                ), None)
                if row:
                    metadata = row.get("metadata") or {}
                    metadata["auto_acquisition"] = {
                        **details, "status": status, "updated_at": services["clock"](),
                    }
                    services["save_feedback"]("album", artist, album, "for_me", metadata)
            except Exception:
                # Feedback is a secondary view; the acquisition row is authoritative.
                pass
            return True
    except Exception:
        # Callers that are about to mutate files can now stop if persistence failed.
        return False


def list_jobs(*, services):
    """Return decoded acquisition rows in most-recently-updated order."""
    services["init"]()
    with closing(sqlite3.connect(services["db_path"], timeout=10)) as db:
        rows = db.execute(
            "SELECT artist_key, album_key, artist, album, status, details_json, "
            "candidate_json, settings_json, created_at, updated_at "
            "FROM discovery_acquisitions ORDER BY updated_at DESC"
        ).fetchall()
    jobs = []
    for row in rows:
        try:
            details = json.loads(row[5] or "{}")
        except (ValueError, TypeError):
            details = {"status": row[4]}
        try:
            candidate = json.loads(row[6] or "{}")
        except (ValueError, TypeError):
            candidate = {}
        try:
            settings = json.loads(row[7] or "{}")
        except (ValueError, TypeError):
            settings = {}
        jobs.append({
            "artist_key": row[0], "album_key": row[1], "artist": row[2],
            "album": row[3], "status": row[4], "details": details,
            "candidate": candidate, "settings": settings,
            "created_at": row[8], "updated_at": row[9],
        })
    return jobs


def read_track_statuses(database_path):
    """Read only the identity and status needed by the Inbox, without initializing the store."""
    path = Path(database_path).resolve()
    if not path.exists():
        return {}
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10)) as db:
        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='discovery_acquisitions'"
        ).fetchone()
        if table is None:
            return {}
        rows = db.execute(
            """SELECT artist_key, album_key, artist, album,
                      json_extract(details_json, '$.album_name'), json_extract(details_json, '$.track_title'),
                      status, json_extract(details_json, '$.inbox_source'),
                      json_extract(details_json, '$.recording_mbid')
               FROM discovery_acquisitions
               WHERE CASE WHEN json_valid(details_json) THEN json_extract(details_json, '$.kind') END = 'track'
            """
        )
        return {
            (row[0], row[1]): TrackStatus(*row[2:])
            for row in rows
            if isinstance(row[4], str) and isinstance(row[5], str)
        }


def reactivate_dismissed_job(artist, album, metadata=None, *, services):
    """Conditionally reopen a dismissed row and discard its stale source inventory.

    The caller owns transition-lock coordination. The conditional UPDATE is the
    authoritative guard: a missing or non-dismissed row is never reactivated.
    """
    init = services["init"]
    db_path = services["db_path"]
    music_key = services["music_key"]
    clock = services["clock"]
    init()
    artist_key, album_key = music_key(artist), music_key(album)
    now = clock()
    details = {
        "status": "retry_requested",
        "message": "Retry requested; searching for available sources.",
        "retry_requested_at": now,
        "metadata": metadata if isinstance(metadata, dict) else {},
    }
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        cursor = db.execute(
            "UPDATE discovery_acquisitions SET status=?, details_json=?, "
            "candidate_json='{}', settings_json='{}', updated_at=? "
            "WHERE artist_key=? AND album_key=? AND status='dismissed'",
            (
                "retry_requested", json.dumps(details, ensure_ascii=False), now,
                artist_key, album_key,
            ),
        )
        db.commit()
        return cursor.rowcount == 1
