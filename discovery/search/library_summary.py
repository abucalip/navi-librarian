"""Counts for the "Your library" card: sizes, recent additions and albums left unplayed.

Pure, over the owned index. Plays are Navidrome's own (counts and last-played times of the album's songs).
"""
from __future__ import annotations

from typing import Any

from .album_filters import matches
from .index import OwnedData, timestamp_epoch

DAY_SECONDS = 86400
ADDED_DAYS = 30
QUIET_DAYS = 365


def library_summary(data: OwnedData, *, now: float) -> dict[str, Any]:
    """Count the owned library.

    ``not_played_for_year`` covers albums that were played, the last time more than a year ago.
    ``never_played`` is the ``unplayed`` album filter, so the two never overlap. An album with plays
    but no last-played time is in neither; ``last_played_unknown`` says how many there are.
    """
    last_played: dict[str, float] = {}
    for song in data.songs:
        played = song["last_played"]
        if played is not None:
            last_played[song["album_id"]] = max(played, last_played.get(song["album_id"], played))

    added = never = quiet = unknown = 0
    for album in data.albums:
        added_at = timestamp_epoch(album["added"])
        if added_at is not None and added_at >= now - ADDED_DAYS * DAY_SECONDS:
            added += 1
        if matches(album, "unplayed"):
            never += 1
        elif album["id"] not in last_played:
            unknown += 1
        elif last_played[album["id"]] < now - QUIET_DAYS * DAY_SECONDS:
            quiet += 1
    return {
        "albums": len(data.albums),
        "artists": len(data.artists),
        "added_30_days": added,
        "not_played_for_year": quiet,
        "never_played": never,
        "last_played_unknown": unknown,
    }
