"""Aggregate and save artist listening stats during the existing taste refresh."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from discovery.search.normalize import normalize_key

from ..store import generations
from .profiles import DAY, Listen

KIND = "taste_artist_stats"


def build_artist_stats(listens: Iterable[Listen], now: float) -> dict[str, Any]:
    """Rank all credits before applying the current library's ownership filter."""
    stats: dict[str, dict[str, Any]] = {}
    for listen in listens:
        if listen.ts > now:
            continue
        keys = {normalize_key(credit) for credit in listen.attrs.get("artist", ())}
        keys.discard("")
        for key in keys:
            row = stats.setdefault(key, {"last": 0, "all_time_count": 0, "listens_7d": 0})
            row["last"] = max(row["last"], listen.ts)
            row["all_time_count"] += 1
            row["listens_7d"] += int(listen.ts > now - 7 * DAY)

    recent = sorted(stats, key=lambda key: (-stats[key]["last"], key))
    rediscover = sorted(
        (key for key in stats if stats[key]["last"] < now - 180 * DAY),
        key=lambda key: (-stats[key]["all_time_count"], key),
    )
    for row in stats.values():
        row["last_listened_at"] = datetime.fromtimestamp(row.pop("last"), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"kind": KIND, "artists": stats, "recent": recent, "rediscover": rediscover}


def save_artist_stats(db: sqlite3.Connection, stats: dict[str, Any], now: float) -> bool:
    """Replace the saved snapshot only when the results change."""
    payload = json.dumps(stats, sort_keys=True)
    row = db.execute("SELECT payload FROM insights WHERE kind = ?", (KIND,)).fetchone()
    if (row is None and not stats["artists"]) or (row is not None and row["payload"] == payload):
        return False
    with db:
        db.execute("DELETE FROM insights WHERE kind = ?", (KIND,))
        if stats["artists"]:
            db.execute(
                "INSERT INTO insights (kind, payload, generation, computed_at) VALUES (?, ?, ?, ?)",
                (KIND, payload, generations.current_generation(db), now),
            )
    generations.bump_data_version(db, "insights")
    return True


def load_artist_stats(db: sqlite3.Connection) -> dict[str, Any] | None:
    """The last saved artist snapshot, if any."""
    row = db.execute("SELECT payload FROM insights WHERE kind = ?", (KIND,)).fetchone()
    return json.loads(row["payload"]) if row is not None else None
