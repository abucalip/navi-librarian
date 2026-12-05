"""Scoped provider rows and durable owner artist decisions."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import json
import logging
import sqlite3
import time

from intelligence.store import open_readonly, open_writer

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class CachePart:
    basis: str
    data: dict
    refreshed_at: float
    retry_at: float


def read_parts(db, generation):
    """Read the provider cache for the current Navidrome library."""
    parts = defaultdict(dict)
    for row in db.execute(
        """SELECT artist_id, part, basis, payload, refreshed_at, retry_at
           FROM artist_crosswalk_cache WHERE generation = ?""", (generation,),
    ):
        parts[row["artist_id"]][row["part"]] = CachePart(
            row["basis"], json.loads(row["payload"]), row["refreshed_at"], row["retry_at"],
        )
    return parts


def write_part(db, generation, artist_id, part, item):
    """Save a successful fetch or a retry while retaining any last good data."""
    with db:
        db.execute(
            """INSERT INTO artist_crosswalk_cache VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (generation, artist_id, part) DO UPDATE SET
               basis=excluded.basis, payload=excluded.payload, refreshed_at=excluded.refreshed_at,
               retry_at=excluded.retry_at""",
            (generation, artist_id, part, item.basis, json.dumps(item.data), item.refreshed_at, item.retry_at),
        )


def read_anchors(db, generation):
    return dict(db.execute(
        "SELECT artist_id, discogs_id FROM state.artist_discogs_anchor WHERE generation = ?", (generation,),
    ))


def read_decisions(db, generation):
    return [tuple(row) for row in db.execute(
        """SELECT artist_a, artist_b, action, preferred_id FROM state.artist_identity_decision
           WHERE generation = ? ORDER BY artist_a, artist_b""", (generation,),
    )]


def change_decision(db, generation, left, right, action, preferred=None):
    """Replace a pair decision, or clear it and return the pair to automatic resolution."""
    first, second = sorted((left, right))
    with db:
        if action is None:
            db.execute(
                "DELETE FROM state.artist_identity_decision WHERE generation=? AND artist_a=? AND artist_b=?",
                (generation, first, second),
            )
        else:
            db.execute(
                """INSERT INTO state.artist_identity_decision VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (generation, artist_a, artist_b) DO UPDATE SET
                   action=excluded.action, preferred_id=excluded.preferred_id""",
                (generation, first, second, action, preferred),
            )


def change_anchor(db, generation, artist_id, discogs_id):
    with db:
        if discogs_id is None:
            db.execute("DELETE FROM state.artist_discogs_anchor WHERE generation=? AND artist_id=?",
                       (generation, artist_id))
        else:
            db.execute(
                """INSERT INTO state.artist_discogs_anchor VALUES (?, ?, ?)
                   ON CONFLICT (generation, artist_id) DO UPDATE SET discogs_id=excluded.discogs_id""",
                (generation, artist_id, discogs_id),
            )


def load_crosswalk(path, generation):
    """Read a consistent cached snapshot. A missing store leaves owned results usable."""
    try:
        with closing(open_readonly(path)) as db, db:
            db.execute("BEGIN")
            return read_parts(db, generation), read_anchors(db, generation), read_decisions(db, generation)
    except sqlite3.Error:
        _LOG.debug("Artist crosswalk store is unavailable")
        return {}, {}, []


def write_portrait(db, generation, artist_id, source_url, media_type, image):
    with db:
        db.execute(
            """INSERT INTO artist_crosswalk_portrait VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (generation, artist_id) DO UPDATE SET
               source_url=excluded.source_url, media_type=excluded.media_type, image=excluded.image""",
            (generation, artist_id, source_url, media_type, image),
        )


def read_portrait(path, generation, artist_id, source_url):
    try:
        with closing(open_readonly(path)) as db:
            return db.execute(
                """SELECT media_type, image FROM artist_crosswalk_portrait
                   WHERE generation=? AND artist_id=? AND source_url=?""",
                (generation, artist_id, source_url),
            ).fetchone()
    except sqlite3.Error:
        return None


def request_refresh(path, generation, now=None):
    """Persist a wake-up hint across the web and worker processes."""
    with closing(open_writer(path)) as db, db:
        db.execute(
            """INSERT INTO artist_crosswalk_import VALUES (?, ?) ON CONFLICT (generation)
               DO UPDATE SET requested_at=MAX(requested_at, excluded.requested_at)""", (generation, time.time() if now is None else now),
        )


def pending_refresh(db, generation):
    row = db.execute("SELECT requested_at FROM artist_crosswalk_import WHERE generation=?", (generation,)).fetchone()
    return row[0] if row else None


def finish_refresh(db, generation, requested_at, links, keep):
    """Prune out-of-scope provider rows while preserving newer import hints and all owner state."""
    with db:
        db.execute("DELETE FROM artist_identity_link WHERE generation <= ?", (generation,))
        db.executemany("INSERT INTO artist_identity_link VALUES (?, ?, ?)",
                       ((generation, navidrome_id, canonical_id) for navidrome_id, canonical_id in links.items()))
        db.execute("DELETE FROM artist_crosswalk_cache WHERE generation < ?", (generation,))
        db.execute(
            """DELETE FROM artist_crosswalk_portrait AS portrait WHERE generation < ? OR (
                 generation = ? AND NOT EXISTS (
                     SELECT 1 FROM artist_identity_link AS link WHERE link.generation=portrait.generation
                     AND link.navidrome_id=portrait.artist_id
                 )
               )""", (generation, generation),
        )
        db.execute("DELETE FROM artist_crosswalk_import WHERE generation < ?", (generation,))
        if requested_at is not None:
            db.execute("DELETE FROM artist_crosswalk_import WHERE generation=? AND requested_at=?",
                       (generation, requested_at))
        stale = [(generation, row["artist_id"], row["part"]) for row in db.execute(
            "SELECT artist_id, part FROM artist_crosswalk_cache WHERE generation=?", (generation,),
        ) if row["artist_id"] not in links or row["part"] not in keep.get(row["artist_id"], ())]
        db.executemany("DELETE FROM artist_crosswalk_cache WHERE generation=? AND artist_id=? AND part=?", stale)
