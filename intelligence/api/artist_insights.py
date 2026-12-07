"""Project saved listening stats onto the current owned artist index."""
from __future__ import annotations

import sqlite3
from collections import Counter
from itertools import islice
from typing import Any

from discovery.search.index import OwnedData
from discovery.search.normalize import normalize_key

from ..store import generations
from ..taste.artist_stats import load_artist_stats
from ..taste.persistence import load_saved_profiles


def _owned_artists(data: OwnedData) -> dict[str, dict[str, Any]]:
    # A name alone cannot disambiguate two distinct owned artists with the same key.
    occurrences = Counter(artist["key"] for artist in data.artists)
    return {artist["key"]: artist for artist in data.artists if occurrences[artist["key"]] == 1}


def build_artist_insights_body(db: sqlite3.Connection | None, data: OwnedData | None) -> dict[str, Any]:
    """Select owned artists from the saved rankings without rebuilding them."""
    stats = load_artist_stats(db) if db is not None else None
    if stats is None or data is None:
        return {"recent": [], "rediscover": [], "data_version": None}

    owned = _owned_artists(data)

    def shelf(name: str, count_field: str, limit: int) -> list[dict[str, Any]]:
        return [
            {"artist": owned[key]["name"], "artist_id": owned[key]["id"],
             "last_listened_at": stats["artists"][key]["last_listened_at"],
             count_field: stats["artists"][key][count_field]}
            for key in islice((key for key in stats[name] if key in owned), limit)
        ]

    return {
        "recent": shelf("recent", "listens_7d", 20),
        "rediscover": shelf("rediscover", "all_time_count", 8),
        "data_version": str(generations.data_versions(db).get("insights", 0)),
    }


def load_artist_play_counts(db: sqlite3.Connection, data: OwnedData) -> dict[str, int]:
    """Return saved all-time taste counts keyed by owned artist ID."""
    profile = load_saved_profiles(db)
    if profile is None:
        return {}
    owned = _owned_artists(data)
    counts: Counter[str] = Counter()
    for entry in profile["windows"]["all_time"]["dimensions"].get("artist", ()):
        artist = owned.get(normalize_key(entry["value"]))
        if artist is not None:
            counts[artist["id"]] += entry["count"]
    return dict(counts)
