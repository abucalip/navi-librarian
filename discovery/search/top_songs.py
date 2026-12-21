"""The ``top_songs`` section of the artist page (contract section 14.3).

Try ListenBrainz by MBID, then Deezer and YouTube Music by artist name.
Missing Essentials can supplement these results.
"""

from __future__ import annotations

import time
from collections import defaultdict
from typing import Any

from discovery.search.cache import provider_cache_key, read_or_revalidate, write_cached
from discovery.search.index import OwnedData
from discovery.search.normalize import normalize_key
from discovery.search.providers import DEEZER, LISTENBRAINZ, YTMUSIC, ProviderError
from discovery.search.query import playback_fields

TOP_SONGS_LIMIT = 10


def with_missing_essentials(top: dict[str, Any], missing: dict[str, Any]) -> dict[str, Any]:
    """Keep the top-song order and add verified missing recordings in provider order."""
    if not missing["available"] or not missing["items"]:
        return top

    items = list(top["items"])
    titles = {normalize_key(item["name"]): i for i, item in enumerate(items)}
    recordings = {item["recording_mbid"]: i for i, item in enumerate(items) if item.get("recording_mbid")}
    for track in missing["items"]:
        title_key = normalize_key(track["title"])
        recording = track["recording_mbid"]
        matches = [i for i in (recordings.get(recording), titles.get(title_key)) if i is not None]
        if any(items[i]["owned"] for i in matches):
            continue
        if matches:
            position = matches[0]
            existing = items[position]
            items[position] = {
                **existing,
                "album": track["album"] or existing["album"],
                "artist": track["artist"],
                "download_eligible": track["download_eligible"],
            }
            continue

        titles[title_key] = len(items)
        if recording:
            recordings[recording] = len(items)
        items.append({
            "rank": len(items) + 1,
            "name": track["title"],
            "album": track["album"],
            "artist": track["artist"],
            "listen_count": track["listen_count"],
            "source": track["source"],
            "recording_mbid": recording,
            "owned": False,
            "download_eligible": track["download_eligible"],
        })
    if top["reason"] == "source_disabled":
        return {**missing, "section": "top_songs", "items": items}
    return {**top, "available": True, "items": items}


def _dedupe(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One entry per normalized title, keeping the most listened version, in listed order."""
    seen: set[str] = set()
    output = []
    for record in records:
        key = normalize_key(record["name"])
        if key and key not in seen:
            seen.add(key)
            output.append(record)
    return output[:TOP_SONGS_LIMIT]


def _owned_songs(data: OwnedData | None, artist_id: str | None) -> dict[str, list[dict[str, Any]]]:
    if data is None or not artist_id:
        return {}
    members = set(data.artist_identities.groups.get(artist_id, (artist_id,)))
    songs = defaultdict(list)
    for song in data.songs:
        if song["artist_id"] in members:
            songs[song["name_key"]].append(song)
    return songs


def _top_song(record, position, source, songs):
    candidates = songs.get(normalize_key(record["name"]), ())
    item = {
        "rank": position, "name": record["name"], "listen_count": record["listen_count"],
        "source": source, "recording_mbid": record["recording_mbid"],
        "owned": bool(candidates), "album": record["album"],
    }
    if candidates:
        album_key = normalize_key(record["album"] or "")
        choice = min(candidates, key=lambda song: (
            not (record["recording_mbid"] and song.get("recording_mbid") == record["recording_mbid"]),
            normalize_key(song["album"]) != album_key,
            song["id"],
        ))
        item.update(playback_fields(choice))
    return item


def _source_records(network, key: str, fetch, *, remaining, cancelled):
    """Cached or fetched records for one source; None when the fetch failed. Late answers are not cached.

    An expired row under ten times its TTL is served while one background refresh runs (K2).
    """

    def fetch_and_store(remaining, cancelled):
        records = _dedupe(fetch(remaining=remaining, cancelled=cancelled))
        if remaining() > 0 and not cancelled.is_set():
            write_cached(network.cache_write, key, records, time.time())
        return records

    records = read_or_revalidate(
        network.cache_read, key, submit=network.refresh_submit, refetch=fetch_and_store,
    )
    if records is not None:
        return records
    try:
        return fetch_and_store(remaining, cancelled)
    except Exception:
        return None


def _shared_top_recordings(network, mbid: str, *, remaining, cancelled) -> list[dict[str, Any]] | None:
    """Read ListenBrainz top recordings via the shared 30-day cached fetcher (same endpoint as Missing Essentials)."""
    rows = network.top_recordings(mbid, remaining=remaining, cancelled=cancelled)
    if rows is None:
        return None
    mapped = []
    for row in rows:
        title = str(row.get("title") or row.get("name") or "").strip()
        if not title:
            continue
        mapped.append({
            "name": title,
            "listen_count": row.get("listen_count"),
            "recording_mbid": row.get("recording_mbid"),
            "album": row.get("album"),
        })
    return _dedupe(mapped)


def _fetch(network, name: str, mbid: str | None, *, remaining, cancelled, lookup=None):
    """``(source, records)`` from the first source that has songs. Raises when every source failed."""
    attempted = failed = 0
    shared_fetcher = getattr(network, "top_recordings", None)
    if mbid and shared_fetcher is not None:
        attempted += 1
        records = _shared_top_recordings(network, mbid, remaining=remaining, cancelled=cancelled)
        if records is None:
            failed += 1
        if records:
            return LISTENBRAINZ, records
    elif network.listenbrainz is not None and mbid:
        attempted += 1
        records = _source_records(
            network, provider_cache_key("listenbrainz", 0, f"artist-top:{mbid}", "top-recordings"),
            lambda **budget: network.listenbrainz.top_recordings(mbid, **budget),
            remaining=remaining, cancelled=cancelled,
        )
        if records is None:
            failed += 1
        if records:
            return LISTENBRAINZ, records
    if getattr(network, "deezer", None) is not None:
        attempted += 1
        records = _source_records(
            network,
            provider_cache_key("deezer", 0, f"artist-top:{normalize_key(name)}", "top-tracks"),
            lambda **budget: network.deezer.top_tracks(name, **budget),
            remaining=remaining, cancelled=cancelled,
        )
        if records is None:
            failed += 1
        if records:
            return DEEZER, records
    if getattr(network, "ytmusic", None) is not None:
        attempted += 1
        try:
            records = network.ytmusic.fetch(name, "top", lookup=lookup, remaining=remaining, cancelled=cancelled)
            if records:
                return YTMUSIC, records
        except ProviderError:
            failed += 1
    keyed = getattr(network, "keyed", None)
    if keyed and "tidal" in keyed.enabled:
        attempted += 1
        result = keyed.fetch(name, "top", lookup=lookup, remaining=remaining, cancelled=cancelled)
        if result is None:
            failed += 1
        elif result[1]:
            return result
    if attempted == 0:
        return None, None
    if failed == attempted:
        raise ProviderError("failed")
    return None, []


def top_songs(
    network,
    name: str,
    artist_id: str | None,
    owned_data: OwnedData | None,
    *,
    mbid: str | None,
    remaining,
    cancelled,
) -> dict[str, Any]:
    """The ``top_songs`` section object. Raises when every source that was tried failed."""
    source, records = _fetch(network, name, mbid, remaining=remaining, cancelled=cancelled,
                             lookup=getattr(owned_data, "artist_lookup", None))
    if source is None and records is None:
        return {"section": "top_songs", "available": False, "complete": False,
                "reason": "source_disabled", "items": []}
    owned = _owned_songs(owned_data, artist_id)
    items = [_top_song(record, position, source, owned)
             for position, record in enumerate(records or [], start=1)]
    return {"section": "top_songs", "available": True, "complete": True, "reason": None, "items": items}
