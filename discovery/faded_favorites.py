"""True time-windowed faded favorites from ListenBrainz listens matched to owned albums.

Navidrome's album DTO exposes only lifetime ``playCount`` and last ``played`` timestamp. This module
computes true windowed counts over ``WINDOW_DAYS`` (120 days): owned albums with at least
``MIN_PLAYS`` plays before the ``QUIET_DAYS`` (21-day) quiet tail and 0 plays inside it, along with
their peak calendar month.

Pure apart from the injected window reader and clock; no listen, artist, or album is logged.
"""
from __future__ import annotations

import calendar
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from recommendation.music_key import music_key

WINDOW_DAYS = 120
QUIET_DAYS = 21
MIN_PLAYS = 5
DEFAULT_LIMIT = 4
MAX_LIMIT = 20
CACHE_SECONDS = 600
DAY_SECONDS = 86400

WindowReader = Callable[[int, int], list[dict[str, Any]]]


def _album_key(artist: Any, album: Any) -> tuple[str, str] | None:
    a, b = music_key(artist), music_key(album)
    return (a, b) if a and b else None


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _index_owned(
    owned_albums: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str], Mapping[str, Any]]:
    owned_by_key: dict[tuple[str, str], Mapping[str, Any]] = {}
    for album in owned_albums:
        key = _album_key(album.get("artist"), album.get("name") or album.get("title"))
        if key and key not in owned_by_key and album.get("id"):
            owned_by_key[key] = album
    return owned_by_key


def _tally_listens(
    listens: Sequence[Mapping[str, Any]],
    owned_by_key: Mapping[tuple[str, str], Mapping[str, Any]],
    window_start: float,
    quiet_start: float,
    now: float,
) -> tuple[Counter, Counter, dict, dict]:
    older: Counter[tuple[str, str]] = Counter()
    recent: Counter[tuple[str, str]] = Counter()
    months: dict[tuple[str, str], Counter[tuple[int, int]]] = {}
    last_played: dict[tuple[str, str], float] = {}

    for listen in listens:
        try:
            ts = float(listen.get("listened_at") or 0)
        except (TypeError, ValueError):
            continue
        if ts <= window_start or ts > now:
            continue
        meta = listen.get("track_metadata")
        meta = meta if isinstance(meta, Mapping) else {}
        key = _album_key(meta.get("artist_name"), meta.get("release_name"))
        if key is None or key not in owned_by_key:
            continue
        if ts > quiet_start:
            recent[key] += 1
            continue
        older[key] += 1
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        months.setdefault(key, Counter())[(dt.year, dt.month)] += 1
        if ts > last_played.get(key, 0.0):
            last_played[key] = ts
    return older, recent, months, last_played


def _build_item(
    album: Mapping[str, Any],
    plays: int,
    last_ts: float,
    month_counter: Counter[tuple[int, int]],
    now: float,
) -> tuple[int, float, str, dict[str, Any]]:
    album_id = str(album["id"])
    peak_ym, peak_plays = max(month_counter.items(), key=lambda kv: (kv[1], kv[0]))
    year_val = album.get("year")
    item = {
        "album_id": album_id,
        "artist": str(album.get("artist") or "").strip(),
        "album": str(album.get("name") or album.get("title") or "").strip(),
        "year": year_val if isinstance(year_val, int) and year_val > 0 else None,
        "plays": plays,
        "peak_month": calendar.month_name[peak_ym[1]],
        "peak_month_plays": peak_plays,
        "last_played": _iso_utc(last_ts),
        "days_quiet": max(0, int((now - last_ts) // DAY_SECONDS)),
    }
    return (plays, last_ts, album_id, item)


def build_faded_favorites(
    listens: Sequence[Mapping[str, Any]],
    owned_albums: Iterable[Mapping[str, Any]],
    *,
    now: float,
    limit: int = DEFAULT_LIMIT,
    min_plays: int = MIN_PLAYS,
) -> list[dict[str, Any]]:
    """Rank owned albums with >= ``min_plays`` in (now - 120d, now - 21d] and 0 since."""
    if limit <= 0:
        return []
    owned_by_key = _index_owned(owned_albums)
    if not owned_by_key:
        return []

    older, recent, months, last_played = _tally_listens(
        listens,
        owned_by_key,
        now - WINDOW_DAYS * DAY_SECONDS,
        now - QUIET_DAYS * DAY_SECONDS,
        now,
    )

    candidates = [
        _build_item(owned_by_key[key], plays, last_played[key], months[key], now)
        for key, plays in older.items()
        if recent.get(key, 0) == 0 and plays >= min_plays
    ]
    candidates.sort(key=lambda row: (-row[0], row[1], row[2]))
    return [row[3] for row in candidates[:limit]]


class FadedFavoritesCache:  # pylint: disable=too-few-public-methods
    """Cached 120-day ListenBrainz window for ``GET /api/insights/faded-favorites``."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._cached: tuple[float, list[dict[str, Any]]] | None = None

    def response(
        self,
        reader: WindowReader | None,
        owned_albums: Iterable[Mapping[str, Any]],
        *,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Return cached or freshly fetched faded-favorite albums for the owned library."""
        if reader is None:
            return {
                "items": [],
                "source": "none",
                "window_days": WINDOW_DAYS,
                "quiet_days": QUIET_DAYS,
            }

        with self._lock:
            now = self._clock()
            if self._cached and now - self._cached[0] < CACHE_SECONDS:
                listens = self._cached[1]
            else:
                try:
                    listens = reader(int(now) - WINDOW_DAYS * DAY_SECONDS, int(now))
                except Exception:  # pylint: disable=broad-exception-caught
                    if self._cached is None:
                        return {
                            "items": [],
                            "source": "unavailable",
                            "window_days": WINDOW_DAYS,
                            "quiet_days": QUIET_DAYS,
                        }
                    listens = self._cached[1]
                else:
                    self._cached = (now, listens)

        items = build_faded_favorites(listens, owned_albums, now=now, limit=limit)
        return {
            "items": items,
            "source": "listenbrainz",
            "window_days": WINDOW_DAYS,
            "quiet_days": QUIET_DAYS,
        }
