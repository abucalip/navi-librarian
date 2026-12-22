"""Matching, ranking and result shaping over one owned index build (contract sections 3.1 to 3.3, 4.2)."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from discovery.search.album_filters import apply_filter
from discovery.search.index import OwnedData
from discovery.search.box_sets import box_set_sub_albums
from discovery.search.normalize import album_match_key, normalize_key
from discovery.search.quality_label import quality_label

ARTWORK_PATH = "/api/owned/artwork/"
SEARCH_TYPES = ("artist", "album", "song", "genre")
OWNED_TYPES = ("artist", "album", "song")
SOURCE_NAME = "navidrome"
DEFAULT_LIMIT = 10


class CursorError(ValueError):
    """Raised for a library cursor that is malformed or does not match its query."""


def artwork_url(cover_id: str | None) -> str | None:
    """Return the app route that serves this item's Navidrome cover, or None without an ID."""
    return f"{ARTWORK_PATH}{cover_id}" if cover_id else None


def _tier(key: str, query: str) -> int | None:
    """Ranking tier for an entry key: exact, prefix, contains, or no match."""
    if key == query:
        return 0
    if key.startswith(query):
        return 1
    if query in key:
        return 2
    return None


def _matches_artist_title(entry: dict[str, Any], words: set[str]) -> bool:
    """Require the query to draw words from both fields of the same entry."""
    artist_words = words.intersection(entry["artist_key"].split())
    if not artist_words or artist_words == words:
        return False
    title_words = words.intersection(entry["name_key"].split())
    return title_words != words and words <= artist_words | title_words


def _artist_result(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "artist",
        "owned": True,
        "id": entry["id"],
        "key": entry["key"],
        "name": entry["name"],
        "mbid": entry.get("mbid"),
        "album_count": entry["album_count"],
        "genre": entry["genre"],
        "sources": [SOURCE_NAME],
        "artwork_url": artwork_url(entry["id"]),
    }


def _album_result(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "album",
        "owned": True,
        "id": entry["id"],
        "key": entry["key"],
        "name": entry["name"],
        "mbid": None,
        "artist": entry["artist"],
        "artist_key": entry["artist_key"],
        "year": entry["year"],
        "release_group_mbid": entry.get("release_group_mbid"),
        "sources": [SOURCE_NAME],
        "artwork_url": artwork_url(entry["id"]),
    }


def playback_fields(song: dict[str, Any]) -> dict[str, Any]:
    """Local metadata and the handle clients can pass directly to Navidrome playback."""
    return {
        "navidrome_id": song["id"],
        "duration": song.get("duration"),
        "bit_rate": song.get("bit_rate"),
        "suffix": song.get("suffix"),
        "sampling_rate": song.get("sampling_rate"),
        "bit_depth": song.get("bit_depth"),
        "track_number": song.get("track_number"),
        "disc_number": song.get("disc_number") or 1,
        "artwork_url": artwork_url(song.get("album_id") or None),
    }


def _song_result(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "song",
        "owned": True,
        "id": entry["id"],
        "key": entry["key"],
        "name": entry["name"],
        "mbid": None,
        "album": entry["album"],
        "album_id": entry["album_id"] or None,
        "artist": entry["artist"],
        "artist_key": entry["artist_key"],
        "duration": entry["duration"],
        "track_number": entry["track_number"],
        # The file's details, so a player can show them without asking the library again.
        "year": entry.get("year"),
        "suffix": entry.get("suffix"),
        "bit_rate": entry.get("bit_rate"),
        "bit_depth": entry.get("bit_depth"),
        "sampling_rate": entry.get("sampling_rate"),
        "quality": quality_label(entry.get("suffix"), entry.get("bit_rate"), entry.get("bit_depth"), entry.get("sampling_rate")),
        "sources": [SOURCE_NAME],
        "artwork_url": artwork_url(entry["album_id"] or None),
    }


def owned_genres(data: OwnedData) -> list[dict[str, Any]]:
    """Distinct album genres of the library, one entry per normalized key (first spelling kept)."""
    found: dict[str, dict[str, Any]] = {}
    for album in data.albums:
        name = str(album.get("genre") or "").strip()
        key = normalize_key(name)
        if key and key not in found:
            found[key] = {"id": key, "key": key, "name": name, "name_key": key}
    return list(found.values())


def _genre_result(entry: dict[str, Any]) -> dict[str, Any]:
    # An owned genre has no provider of its own, so its tag source is the library (section 3.8 amendment).
    return {
        "type": "genre",
        "owned": True,
        "id": entry["id"],
        "key": entry["key"],
        "name": entry["name"],
        "mbid": None,
        "tag": entry["key"],
        "tag_source": SOURCE_NAME,
        "sources": [SOURCE_NAME],
        "artwork_url": None,
    }


_SHAPERS = {"genre": _genre_result, "artist": _artist_result, "album": _album_result, "song": _song_result}


def _rank_artists(data: OwnedData, query: str, text: str) -> list[tuple[int, str, str, dict]]:
    lookup = data.artist_lookup
    exact, aliases, skeletons = lookup.match(text) if lookup else ((), (), ())
    matches = {}
    for entry in data.artists:
        tier = _tier(entry["key"], query)
        if tier is not None:
            matches[entry["id"]] = (1 if tier == 0 else tier + 2, entry)

    for rank, ids in ((0, exact), (2, aliases)):
        for artist_id in ids:
            if artist_id not in matches or rank < matches[artist_id][0]:
                matches[artist_id] = (rank, data.artists_by_id[artist_id])
    if not matches:
        for artist_id in skeletons:
            matches[artist_id] = (5, data.artists_by_id[artist_id])

    return [(tier, entry["name"].casefold(), ident, entry) for ident, (tier, entry) in matches.items()]


def search_owned(
    data: OwnedData,
    query: str,
    types: Iterable[str],
    limit: int = DEFAULT_LIMIT,
    *,
    raw_query: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return up to ``limit`` owned results per requested type, best match first."""
    types = list(types)
    pools = {
        "album": (data.albums, "name_key"),
        "song": (data.songs, "name_key"),
        "genre": (owned_genres(data) if "genre" in types else (), "name_key"),
    }
    results: dict[str, list[dict[str, Any]]] = {}
    words = set(query.split())
    for kind in types:
        if kind == "artist":
            ranked = _rank_artists(data, query, raw_query if raw_query is not None else query)
        elif kind in pools:
            entries, field = pools[kind]
            ranked = []
            for entry in entries:
                tier = _tier(entry[field], query)
                if tier is None and kind in ("album", "song") and len(words) > 1 and _matches_artist_title(entry, words):
                    tier = 3
                if tier is not None:
                    ranked.append((tier, entry["name"].casefold(), entry["id"], entry))
        else:
            continue
        ranked.sort(key=lambda row: row[:3])
        results[kind] = [_SHAPERS[kind](row[3]) for row in ranked[:limit]]
    return results


# The direction each sort starts in; the caller's ``order`` overrides it.
ARTIST_SORTS = {"name": "asc", "album_count": "desc", "added": "desc", "play_count": "desc"}
ALBUM_SORTS = {"name": "asc", "artist": "asc", "year": "desc", "added": "desc", "song_count": "desc"}
SONG_SORTS = {"title": "asc", "artist": "asc", "album": "asc", "added": "desc", "year": "desc"}
LIBRARY_ORDERS = ("asc", "desc")


def _sorted(entries: list[dict[str, Any]], field: str, order: str, tie: tuple[str, ...]) -> list[dict[str, Any]]:
    """Sort by ``field`` in ``order``; entries without a value go last in either direction."""
    reverse = order == "desc"
    present = [e for e in entries if e.get(field) is not None]
    missing = [e for e in entries if e.get(field) is None]
    present.sort(key=lambda e: tuple(e[name] for name in tie))
    present.sort(key=lambda e: e[field], reverse=reverse)
    missing.sort(key=lambda e: tuple(e[name] for name in tie))
    return present + missing


def library_page(
    data: OwnedData,
    *,
    query: str,
    sort: str,
    offset: int,
    limit: int,
    order: str | None = None,
    raw_query: str | None = None,
    play_counts: Mapping[str, int] | None = None,
) -> tuple[list[dict[str, Any]], int | None, int]:
    """Return one page of artists, the next offset (or None), and the filtered total."""
    order = order or ARTIST_SORTS[sort]
    if query:
        exact, aliases, skeleton = data.artist_lookup.match(raw_query or query) if data.artist_lookup else ((), (), ())
        variants = {data.artist_identities.canonical.get(a["id"], a["id"])
                    for a in data.original_artists.values() if query in a["key"]}
        matched = set(exact) | set(aliases) | variants
        matching = [a for a in data.artists if query in a["key"] or a["id"] in (matched or skeleton)]
    else:
        matching = list(data.artists)
    counts = play_counts or {}
    if sort == "play_count":
        matching = [{**artist, "play_count": counts.get(artist["id"], 0)} for artist in matching]
    matching = _sorted(matching, "key" if sort == "name" else sort, order, ("key", "id"))
    total = len(matching)
    page = matching[offset:offset + limit]
    next_offset = offset + limit if offset + limit < total else None
    items = [
        {
            "id": a["id"],
            "key": a["key"],
            "name": a["name"],
            "album_count": a["album_count"],
            "plays": a.get("plays", 0),
            "play_count": counts.get(a["id"], 0),
            "added": a.get("added"),
            "artwork_url": artwork_url(a["id"]),
        }
        for a in page
    ]
    return items, next_offset, total


def library_albums_page(
    data: OwnedData,
    *,
    query: str,
    sort: str,
    offset: int,
    limit: int,
    order: str | None = None,
    filter: str = "",
) -> tuple[list[dict[str, Any]], int | None, int]:
    """Return one page of albums, the next offset (or None), and the filtered total.

    The query matches the album name, its artist's name or a combination of both; ``filter`` (``album_filters``) keeps
    only unplayed or lossless albums, and the total counts the filtered albums.
    """
    order = order or ALBUM_SORTS[sort]
    words = set(query.split())
    matching = [
        a for a in data.albums
        if not query or query in a["name_key"] or query in a["artist_key"]
        or (len(words) > 1 and _matches_artist_title(a, words))
    ]
    matching = apply_filter(matching, filter)
    field = {"name": "name_key", "artist": "artist_key"}.get(sort, sort)
    tie = ("name_key", "id") if sort == "artist" else ("artist_key", "name_key", "id")
    matching = _sorted(matching, field, order, tie)
    total = len(matching)
    page = matching[offset:offset + limit]
    next_offset = offset + limit if offset + limit < total else None
    items = [
        {
            "id": a["id"],
            "key": a["key"],
            "name": a["name"],
            "artist": a["artist"],
            "artist_key": a["artist_key"],
            "year": a["year"],
            "added": a["added"],
            "release_group_mbid": a["release_group_mbid"],
            "song_count": a["song_count"],
            "artwork_url": artwork_url(a["id"]),
        }
        for a in page
    ]
    return items, next_offset, total


def library_songs_page(
    data: OwnedData, *, query: str, sort: str, offset: int, limit: int, order: str,
) -> tuple[list[dict[str, Any]], int | None, int]:
    """Browse the owned track inventory without fetching playback metadata."""
    fields = {"title": "name_key", "artist": "artist_key", "album": "album_key"}
    words = set(query.split())
    matching = [
        song for song in data.songs
        if not query or any(query in song[key] for key in fields.values())
        or (len(words) > 1 and _matches_artist_title(song, words))
    ]
    matching = _sorted(matching, fields.get(sort, sort), order, ("name_key", "artist_key", "album_key", "id"))
    total = len(matching)
    end = offset + limit
    albums = {album["id"]: album for album in data.albums}
    items = [library_song_item(song, data, albums.get(song["album_id"])) for song in matching[offset:end]]
    return items, end if end < total else None, total


def library_song_item(song: dict, data: OwnedData, album: dict | None) -> dict[str, Any]:
    """One owned song as the library routes serve it, with its playback fields."""
    artist_id = data.artist_identities.canonical.get(song["artist_id"], song["artist_id"])
    artist = data.artists_by_id.get(artist_id)
    added = song.get("added")
    return {
        **playback_fields(song),
        "id": song["id"],
        "title": song["name"],
        "artist": song["artist"],
        "artist_key": artist["key"] if artist else song["artist_key"],
        "album": song["album"],
        "album_id": song["album_id"] or None,
        "album_key": (album["name_key"] if album else song["album_key"]) or None,
        "album_artist_key": album["key"].partition("/")[0] if album else None,
        "year": song["year"],
        "added": datetime.fromtimestamp(added, tz=timezone.utc).isoformat() if added is not None else None,
    }


def encode_cursor(*, offset: int, query: str, sort: str, order: str = "", filter: str = "", collection: str = "") -> str:
    payload = {"o": offset, "q": query, "s": sort, "r": order}
    if filter:
        payload["f"] = filter
    if collection:
        payload["c"] = collection
    raw = json.dumps(payload, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(
    cursor: str, *, query: str, sort: str, order: str = "", filter: str = "", collection: str = "",
) -> int:
    """Return the offset stored in ``cursor`` when it matches the request."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True))
        offset = payload["o"]
        matches = (
            payload["q"] == query and payload["s"] == sort and payload.get("r", "") == order
            and payload.get("f", "") == filter and payload.get("c", "") == collection
        )
    except (ValueError, KeyError, TypeError):
        raise CursorError("cursor is not valid")
    if type(offset) is not int or offset < 0 or not matches:
        raise CursorError("cursor does not match this query")
    return offset


def find_artist(
    data: OwnedData,
    key: str,
    artist_id: str | None,
) -> tuple[str, dict[str, Any] | None, list[dict[str, Any]]]:
    """Resolve an artist route key, returning ``(status, artist, candidates)``.

    ``status`` is ``ok``, ``unknown`` or ``ambiguous``. The optional Navidrome ID
    selects one artist exactly when two artists share a key (contract section 3.3).
    """
    links = data.artist_identities.canonical
    originals = data.original_artists
    if artist_id and artist_id in originals:
        canonical = data.artists_by_id[links.get(artist_id, artist_id)]
        if key in (originals[artist_id]["key"], canonical["key"]):
            return "ok", canonical, []
    matching_ids = {links.get(a["id"], a["id"]) for a in originals.values() if a["key"] == key}
    matches = [a for a in data.artists if (not artist_id or a["id"] == artist_id)
               and (a["key"] == key or (artist_id is None and a["id"] in matching_ids))]
    if not matches:
        return "unknown", None, []
    if len(matches) > 1:
        candidates = [
            {"id": a["id"], "name": a["name"], "album_count": a["album_count"]}
            for a in matches
        ]
        return "ambiguous", None, candidates
    return "ok", matches[0], []


def owned_albums(data: OwnedData, artist_id: str) -> list[dict[str, Any]]:
    """Albums of one artist (including titled box-set sub-discs), year ascending then by name."""
    members = data.artist_identities.groups.get(artist_id, (artist_id,))
    by_id = {album["id"]: album for member in members for album in data.by_artist_id.get(member, ())}
    artist = data.artists_by_id.get(artist_id)
    artist_key = artist["key"] if artist else ""
    existing_keys = {album_match_key(a["name"]) for a in by_id.values() if a.get("name")}
    items = [
        {"name": a["name"], "year": a["year"], "song_count": a["song_count"], "key": a["key"],
         "id": a["id"], "artwork_url": artwork_url(a["id"]),
         "release_group_mbid": a.get("release_group_mbid") or None}
        for a in by_id.values()
    ]
    items.extend(box_set_sub_albums(data, artist_id, artist_key, existing_keys, artwork_url))
    items.sort(key=lambda a: (a["year"] is None, a["year"] or 0, a["name"].casefold(), a["id"] or a["key"]))
    return items
