"""Immutable radio previews, saved mixes, and durable playlist export intents."""

import json
from uuid import uuid4


def _decode(row):
    result = dict(row)
    result["payload"] = json.loads(result["payload"])
    selection = None if result["save_songs"] is None else json.loads(result["save_songs"])
    result["save_songs"] = tuple(selection["song_ids"]) if selection is not None else None
    result["save_positions"] = tuple(selection["positions"]) if selection is not None else None
    result["saved"] = bool(result["saved"])
    result["pinned"] = bool(result.get("pinned", 0))
    result["auto_export"] = bool(result.get("auto_export", 0))
    return result


def create_preview(db, target_key, payload, now):
    preview_id = uuid4().hex
    with db:
        # Bound unused previews; retain all pinned mixes and uncertain/completed save intents.
        db.execute(
            "DELETE FROM radio_mix_previews WHERE id IN ("
            "SELECT id FROM radio_mix_previews WHERE target_key = ? AND save_songs IS NULL AND pinned = 0 "
            "ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET 49)", (target_key,),
        )
        db.execute(
            "INSERT INTO radio_mix_previews (id, target_key, created_at, payload) VALUES (?, ?, ?, ?)",
            (preview_id, target_key, now, json.dumps(payload, allow_nan=False)),
        )
    return preview_id


def get_preview(db, preview_id, target_key):
    row = db.execute("SELECT * FROM radio_mix_previews WHERE id = ? AND target_key = ?",
                     (preview_id, target_key)).fetchone()
    return _decode(row) if row is not None else None


def record_save(db, preview_id, *, songs=None, positions=None, playlist_id=None, saved=False):
    with db:
        if songs is not None:
            db.execute("UPDATE radio_mix_previews SET save_songs = ? WHERE id = ?",
                       (json.dumps({"song_ids": songs, "positions": positions}), preview_id))
        if playlist_id is not None:
            db.execute("UPDATE radio_mix_previews SET playlist_id = ?, saved = ? WHERE id = ?",
                       (playlist_id, int(saved), preview_id))


def pin_preview(db, preview_id, target_key, now, *, title=None, auto_export=True):
    with db:
        cursor = db.execute(
            "UPDATE radio_mix_previews "
            "SET pinned = 1, pinned_at = COALESCE(pinned_at, ?), "
            "mix_title = COALESCE(?, mix_title), auto_export = ? "
            "WHERE id = ? AND target_key = ?",
            (now, title, int(bool(auto_export)), preview_id, target_key),
        )
        if cursor.rowcount == 0:
            return None
    return get_preview(db, preview_id, target_key)


def unpin_preview(db, preview_id, target_key):
    with db:
        row = db.execute(
            "SELECT save_songs FROM radio_mix_previews WHERE id = ? AND target_key = ?",
            (preview_id, target_key),
        ).fetchone()
        if row is None:
            return False
        if row["save_songs"] is None:
            db.execute("DELETE FROM radio_mix_previews WHERE id = ? AND target_key = ?",
                       (preview_id, target_key))
        else:
            db.execute(
                "UPDATE radio_mix_previews SET pinned = 0, pinned_at = NULL, auto_export = 0 "
                "WHERE id = ? AND target_key = ?",
                (preview_id, target_key),
            )
    return True


def list_pinned_previews(db, target_key):
    rows = db.execute(
        "SELECT * FROM radio_mix_previews WHERE target_key = ? AND pinned = 1 "
        "ORDER BY pinned_at DESC, created_at DESC, rowid DESC",
        (target_key,),
    ).fetchall()
    return [_decode(row) for row in rows]


def list_auto_export_preview_ids(db, target_key):
    rows = db.execute(
        "SELECT id FROM radio_mix_previews "
        "WHERE target_key = ? AND pinned = 1 AND auto_export = 1 AND saved = 0 "
        "ORDER BY pinned_at ASC, created_at ASC, rowid ASC",
        (target_key,),
    ).fetchall()
    return tuple(row["id"] for row in rows)
