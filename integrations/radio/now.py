"""The live "now" holder: the current song of each relayed station, held in memory.

The relay feeds it (``ListenTracker``); the ``/now`` routes read it. Nothing here calls a provider or
opens an upstream connection, so reading a station's title costs no network traffic.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import threading
import time
from typing import Callable

from integrations.radio import safe_fetch
from integrations.radio.icy import split_artist_title

# A connection that has not reported for this long is treated as gone (for example a client that
# was switched off before its stream body ever started, so nothing ever withdrew it).
STALE_SECONDS = 20.0
# An unreachable mark is shown for this long, then the station goes back to idle.
UNREACHABLE_SECONDS = 20.0
LIVE_COVER_MAX_ENTRIES = 16
LIVE_COVER_TTL_SECONDS = 10 * 60.0

STATES = ("ok", "no_metadata", "unparsed", "not_proxied", "unavailable", "idle")


class NowHolder:
    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 stale_seconds: float = STALE_SECONDS):
        self.clock = clock
        self.stale_seconds = stale_seconds
        self._lock = threading.Lock()
        self._connections: dict[str, dict[object, dict]] = {}
        self._unreachable: dict[str, float] = {}
        self._library: dict[str, tuple[str, dict]] = {}
        self._resolved_albums: dict[str, tuple[str, str | None]] = {}
        self._resolving_albums: set[tuple[str, str]] = set()

    def publish(self, station_id: str, key: object, snapshot: dict) -> None:
        """Record what one listener's connection currently hears. ``snapshot`` holds has_metadata,
        raw (the current title or None) and play_id (the logged play, or None)."""
        with self._lock:
            entry = dict(snapshot, updated=self.clock())
            self._connections.setdefault(station_id, {})[key] = entry

    def withdraw(self, station_id: str, key: object) -> None:
        with self._lock:
            connections = self._connections.get(station_id, {})
            connections.pop(key, None)
            if not connections:
                self._connections.pop(station_id, None)

    def mark_unreachable(self, station_id: str) -> None:
        with self._lock:
            self._unreachable[station_id] = self.clock()

    def unreachable(self, station_id: str) -> bool:
        with self._lock:
            when = self._unreachable.get(station_id)
            return when is not None and self.clock() - when <= UNREACHABLE_SECONDS

    def live(self, station_id: str) -> dict | None:
        """The most recently reporting fresh connection of a station, or None when nobody listens."""
        with self._lock:
            connections = self._connections.get(station_id, {})
            now = self.clock()
            fresh = [entry for entry in connections.values() if now - entry["updated"] <= self.stale_seconds]
            return dict(max(fresh, key=lambda entry: entry["updated"])) if fresh else None

    def library(self, station_id: str, raw: str) -> dict | None:
        """The library lookup already made for this exact title, so each song is looked up once."""
        with self._lock:
            cached = self._library.get(station_id)
        return dict(cached[1]) if cached and cached[0] == raw else None

    def remember_library(self, station_id: str, raw: str, result: dict) -> None:
        with self._lock:
            self._library[station_id] = (raw, dict(result))

    def resolved_album(self, station_id: str, raw: str) -> tuple[bool, str | None]:
        """Return (known, album) for a previously resolved ICY-only song."""
        with self._lock:
            cached = self._resolved_albums.get(station_id)
        if cached and cached[0] == raw:
            return True, cached[1]
        return False, None

    def claim_album_lookup(self, station_id: str, raw: str) -> bool:
        """Claim a one-time background album lookup for (station_id, raw)."""
        with self._lock:
            cached = self._resolved_albums.get(station_id)
            if cached and cached[0] == raw:
                return False
            key = (station_id, raw)
            if key in self._resolving_albums:
                return False
            self._resolving_albums.add(key)
            return True

    def remember_resolved_album(self, station_id: str, raw: str, album: str | None) -> None:
        with self._lock:
            self._resolved_albums[station_id] = (raw, album)
            self._resolving_albums.discard((station_id, raw))

    def release_album_lookup(self, station_id: str, raw: str) -> None:
        """Release an in-flight lookup after a transient error so a later poll can retry."""
        with self._lock:
            self._resolving_albums.discard((station_id, raw))


class LiveCoverCache:
    """Bounded in-memory LRU for proxied live track cover images (never exposes upstream URLs)."""

    def __init__(
        self,
        *,
        max_entries: int = LIVE_COVER_MAX_ENTRIES,
        ttl_seconds: float = LIVE_COVER_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._urls: dict[str, tuple[str, str]] = {}
        self._cache: OrderedDict[tuple[str, str], tuple[bytes, str, float]] = OrderedDict()

    @staticmethod
    def short_hash(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]

    def register(self, station_id: str, upstream_url: str) -> str:
        version = self.short_hash(upstream_url)
        with self._lock:
            self._urls[station_id] = (version, upstream_url)
        return f"/api/radio/stations/{station_id}/now-cover?v={version}"

    def get(
        self,
        station_id: str,
        version: str | None = None,
        *,
        fetch_fn: Callable[[str], tuple[bytes, str]] | None = None,
    ) -> tuple[bytes, str] | None:
        now = self.clock()
        with self._lock:
            if version is not None:
                cached = self._cache.get((station_id, version))
                if cached is not None:
                    if now < cached[2]:
                        self._cache.move_to_end((station_id, version))
                        return cached[0], cached[1]
                    self._cache.pop((station_id, version), None)
            entry = self._urls.get(station_id)
            if entry is None:
                return None
            current_version, upstream_url = entry
            if version is not None and version != current_version:
                return None
            key = (station_id, current_version)
            cached = self._cache.get(key)
            if cached is not None:
                if now < cached[2]:
                    self._cache.move_to_end(key)
                    return cached[0], cached[1]
                self._cache.pop(key, None)

        body, media_type = (fetch_fn or safe_fetch.fetch_image)(upstream_url)
        with self._lock:
            self._cache[key] = (body, media_type, self.clock() + self.ttl_seconds)
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_entries:
                self._cache.popitem(last=False)
        return body, media_type

    def clear(self, station_id: str) -> None:
        with self._lock:
            self._urls.pop(station_id, None)
            for key in [k for k in self._cache if k[0] == station_id]:
                self._cache.pop(key, None)


NOW = NowHolder()
LIVE_COVERS = LiveCoverCache()


def view(snapshot: dict | None, lookup: Callable[[str, str, str], dict | None] | None = None, *,
         proxied: bool = True, unreachable: bool = False,
         station_id: str | None = None, cover_cache: LiveCoverCache | None = None) -> dict:
    """The contract shape of ``GET /api/radio/stations/{id}/now`` for one station.

    ``lookup(raw, artist, title)`` gives ``{"in_library", "cover_url"}`` for a parsed song, or None
    when the library could not be asked. Only a song in state ``ok`` is looked up.
    """
    result = {"state": "idle", "raw_title": None, "artist": None, "title": None,
              "album": None, "play_id": None, "in_library": False, "cover_url": None,
              "metadata_source": None}
    if not proxied:
        return {**result, "state": "not_proxied"}
    if snapshot is None:
        return {**result, "state": "unavailable" if unreachable else "idle"}
    raw = snapshot.get("raw")
    result["play_id"] = snapshot.get("play_id")
    if not snapshot.get("has_metadata") or not raw:
        return {**result, "state": "no_metadata", "play_id": None}
    result["raw_title"] = raw
    source = snapshot.get("source")
    upstream_cover = snapshot.get("cover_url")
    feed_cover_url = (
        (cover_cache or LIVE_COVERS).register(station_id, upstream_cover)
        if station_id and upstream_cover
        else None
    )
    artist, title = split_artist_title(raw)
    if artist is None:
        return {**result, "state": "unparsed", "cover_url": feed_cover_url, "metadata_source": source}
    found = (lookup(raw, artist, title) if lookup else None) or {}
    return {**result, "state": "ok", "artist": artist, "title": title,
            "album": found.get("album") or snapshot.get("album"),
            "in_library": bool(found.get("in_library")),
            "cover_url": found.get("cover_url") or feed_cover_url,
            "metadata_source": source}
