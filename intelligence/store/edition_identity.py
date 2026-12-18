"""Store owned edition decisions and the work links of separately identified songs."""

from contextlib import closing
import hashlib
import json
import sqlite3

from intelligence.store.db import open_readonly

_VOCAL_ROLES = frozenset({"lyricist", "poet"})


def album_basis(album):
    """Common version marker for the library snapshot and its owned-index representation."""
    return json.dumps([album.get("release_mbid") or None, album.get("song_count"),
                       (album.get("album", album.get("name")) or "").strip(), (album.get("artist") or "").strip()])


def schedule(db, generation):
    return {row["album_id"]: row for row in db.execute(
        """SELECT album_id, basis, checked_at, retry_at,
                  json_extract(payload, '$.status') = 'confirmed'
                  AND json_type(payload, '$.complete') IS NULL AS needs_complete
           FROM owned_edition_identity WHERE generation = ?""",
        (generation,),
    )}


def defer(db, key, basis, checked, retry):
    with db:
        db.execute(
            """INSERT INTO owned_edition_identity VALUES (?, ?, ?, ?, ?, '{}')
               ON CONFLICT (generation, album_id) DO UPDATE SET
                 checked_at = excluded.checked_at, retry_at = excluded.retry_at,
                 payload = CASE WHEN basis = excluded.basis THEN payload ELSE '{}' END,
                 basis = excluded.basis""", (*key, basis, checked, retry),
        )


def fingerprint_cache(db, key, now):
    return {row["song_id"]: (row["basis"], json.loads(row["hits"])) for row in db.execute(
        """SELECT song_id, basis, hits FROM owned_fingerprint_match
           WHERE generation = ? AND album_id = ? AND checked_at >= ?""", (*key, now - 30 * 86400),
    )}


def save_fingerprint(db, key, song_id, basis, checked, hits):
    with db:
        db.execute(
            """INSERT INTO owned_fingerprint_match VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT (generation, album_id, song_id) DO UPDATE SET
                 basis = excluded.basis, checked_at = excluded.checked_at, hits = excluded.hits""",
            (*key, song_id, basis, checked, json.dumps(hits)),
        )


def save_album(db, key, basis, times, decision, recordings, *, preserve_sleeve=False):
    """Publish an album's decision and work edges in one transaction."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT payload, basis FROM owned_edition_identity WHERE generation = ? AND album_id = ?", key,
        ).fetchone()
        current = json.loads(previous["payload"]) if previous and previous["basis"] == basis else {}
        same_edition = (current.get("release_mbid") == decision.get("release_mbid")
                        and current.get("candidates") == decision.get("candidates"))
        if recordings is None and not same_edition:
            recordings = {}
        if preserve_sleeve and decision.get("release_mbid") == current.get("release_mbid"):
            sleeve = current.get("fields", {}).get("sleeve")
            if sleeve and "sleeve" not in decision["fields"]:
                decision = {**decision, "fields": {**decision["fields"], "sleeve": sleeve}}
        db.execute(
            """INSERT INTO owned_edition_identity VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT (generation, album_id) DO UPDATE SET
                 basis = excluded.basis, checked_at = excluded.checked_at,
                 retry_at = excluded.retry_at, payload = excluded.payload""",
            (*key, basis, *times, json.dumps(decision)),
        )
        if recordings is None:
            return
        db.execute("DELETE FROM owned_recording_identity WHERE generation = ? AND album_id = ?", key)
        for song_id, (recording, evidence, release, works) in recordings.items():
            db.execute("INSERT INTO owned_recording_identity VALUES (?, ?, ?, ?, ?, ?)",
                       (*key, song_id, recording, evidence, release))
            for work in {work["mbid"]: work for work in works}.values():
                instrumental = int(bool(work.get("instrumental")))
                payload = {k: v for k, v in work.items() if k != "instrumental"}
                db.execute(
                    """INSERT INTO music_work VALUES (?, ?, ?)
                       ON CONFLICT (generation, work_mbid) DO UPDATE SET payload = excluded.payload""",
                    (key[0], work["mbid"], json.dumps(payload)),
                )
                db.execute("INSERT INTO recording_work VALUES (?, ?, ?, ?, ?)",
                           (*key, song_id, work["mbid"], instrumental))


def prune(db, generation, active):
    with db:
        for table in ("owned_edition_identity", "owned_fingerprint_match"):
            db.execute(f"DELETE FROM {table} WHERE generation != ?", (generation,))
            rows = db.execute(f"SELECT DISTINCT album_id FROM {table} WHERE generation = ?", (generation,))
            keys = [(generation, row["album_id"]) for row in rows if row["album_id"] not in active]
            db.executemany(f"DELETE FROM {table} WHERE generation = ? AND album_id = ?", keys)
        db.execute(
            """DELETE FROM music_work WHERE NOT EXISTS (
                   SELECT 1 FROM recording_work WHERE generation = music_work.generation
                     AND work_mbid = music_work.work_mbid)""",
        )


def pending_poems(db, generation, now):
    """Yield Arabic-title owned works whose poem check is due, oldest first."""
    return db.execute(
        """SELECT work.work_mbid, work.payload FROM music_work AS work
           LEFT JOIN work_poem AS poem USING (generation, work_mbid)
           WHERE work.generation = ?
             AND json_extract(work.payload, '$.title') GLOB '*[ء-ي]*'
             AND (poem.retry_at IS NULL OR poem.retry_at <= ? OR poem.basis != work.payload)
           ORDER BY COALESCE(poem.retry_at, 0), work.work_mbid""", (generation, now),
    )


def save_poem(db, key, basis, retry_at, poem):
    """Keep successful evidence on a transient failure if the source work is unchanged."""
    with db:
        db.execute(
            """INSERT INTO work_poem
               SELECT generation, work_mbid, payload, ?, ? FROM music_work
               WHERE generation = ? AND work_mbid = ? AND payload = ?
               ON CONFLICT (generation, work_mbid) DO UPDATE SET
                 payload = CASE WHEN ? IS NULL AND basis = excluded.basis THEN payload ELSE excluded.payload END,
                 basis = excluded.basis, retry_at = excluded.retry_at""",
            (retry_at, json.dumps(poem or {}), *key, basis, None if poem is None else 1),
        )


def work_poem(db, generation, work):
    row = db.execute(
        """SELECT poem.payload FROM work_poem AS poem
           JOIN music_work AS work USING (generation, work_mbid)
           WHERE generation = ? AND work_mbid = ? AND poem.basis = work.payload""", (generation, work),
    ).fetchone()
    return json.loads(row["payload"]) if row else {}


def _recordings(db, key):
    tracks = {row["song_id"]: {
        "recording_mbid": row["recording_mbid"], "edition_mbid": row["release_mbid"], "evidence": row["evidence"],
        "source_url": f"https://musicbrainz.org/recording/{row['recording_mbid']}", "works": [],
    } for row in db.execute(
        "SELECT * FROM owned_recording_identity WHERE generation = ? AND album_id = ? ORDER BY song_id", key,
    )}
    for row in db.execute(
        """SELECT link.song_id, link.instrumental, work.payload FROM recording_work AS link
           JOIN music_work AS work USING (generation, work_mbid)
           WHERE link.generation = ? AND link.album_id = ? ORDER BY link.song_id, link.work_mbid""", key,
    ):
        work = json.loads(row["payload"])
        if row["instrumental"]:
            work["credits"] = [
                credit for credit in work.get("credits", ())
                if credit.get("role") not in _VOCAL_ROLES
            ]
        tracks[row["song_id"]]["works"].append(work)
    return tracks


def track_basis(songs):
    """Bind completeness to the indexed files and layout, even across same-count edits."""
    rows = sorted((s["id"], s.get("disc_number") or 1, s["track_number"], s["name"],
                   s["duration"], s.get("recording_mbid")) for s in songs)
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def load_decision(db, generation, album, songs):
    row = db.execute(
        "SELECT payload FROM owned_edition_identity WHERE generation = ? AND album_id = ? AND basis = ?",
        (generation, album["id"], album_basis(album)),
    ).fetchone()
    if not row or not (payload := json.loads(row["payload"])):
        return None
    basis = payload.pop("track_basis", None)
    if payload.get("complete"):
        payload["complete"] = basis == track_basis(s for s in songs if s["album_id"] == album["id"])
    return payload


def load_album(path, generation, album, songs=()):
    if not album or generation is None:
        return None
    key = generation, album["id"]
    try:
        with closing(open_readonly(path)) as db:
            db.execute("BEGIN")
            if payload := load_decision(db, generation, album, songs):
                return {**payload, "recordings": _recordings(db, key)}
    except sqlite3.Error:
        return None
    return None
