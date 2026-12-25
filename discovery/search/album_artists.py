"""Resolve individual artists credited on a multi-artist album page.

Only returns 2+ artists so single artists and real bands/duos containing ``&`` or ``and``
(e.g. Amadou & Mariam, Earth, Wind & Fire) are never falsely split.
"""

from __future__ import annotations

import re
import time
from typing import Any

from app.services.album_links import musicbrainz_group
from discovery.recommendations import is_various_artists
from discovery.search.artist_identity import _VARIOUS_ARTISTS, compound_credit
from discovery.search.artist_sections import ArtistNetwork
from discovery.search.cache import SIMILAR_TTL_SECONDS, provider_cache_key, read_or_revalidate, write_cached
from discovery.search.disc_layout import track_order
from discovery.search.index import OwnedData
from discovery.search.normalize import normalize_key, normalize_mbid
from discovery.search.query import artwork_url

_COMPOUND_SPLIT = re.compile(
    r"\s*(?:[&+×]|\b(?:and|et|with|feat\.?|ft\.?|featuring|meets)\b)\s*",
    re.IGNORECASE,
)


def _artist_item(owned: dict[str, Any] | None, name: str, mbid: str | None = None) -> dict[str, Any]:
    if owned is not None:
        return {
            "id": owned["id"],
            "name": owned["name"],
            "key": owned["key"],
            "owned": True,
            "mbid": owned.get("mbid") or mbid,
            "artwork_url": owned.get("artwork_url") or (artwork_url(owned["id"]) if owned.get("id") else None),
        }
    return {
        "id": None,
        "name": name,
        "key": normalize_key(name),
        "owned": False,
        "mbid": mbid,
        "artwork_url": None,
    }


def _find_owned_artist(data: OwnedData | None, name: str, mbid: str | None = None) -> dict[str, Any] | None:
    if data is None:
        return None
    if mbid:
        for artist in data.artists:
            if artist.get("mbid") == mbid:
                return artist
    key = normalize_key(name)
    if not key:
        return None
    for artist in data.artists:
        if artist["key"] == key:
            return artist
    canonical = data.artist_identities.canonical
    for orig in data.original_artists.values():
        if orig["key"] == key:
            target = canonical.get(orig["id"], orig["id"])
            found = data.artists_by_id.get(target)
            if found is not None:
                return found
    return None


def _is_verified_single_artist(data: OwnedData | None, name: str) -> bool:
    """True when the full compound string is a known single artist with an MBID or Discogs anchor."""
    owned = _find_owned_artist(data, name)
    if owned is None:
        return False
    if owned.get("mbid"):
        return True
    evidence = data.artist_identities.evidence.get(owned["id"]) if data else None
    return bool(evidence and (evidence.get("mbid") or evidence.get("discogs")))


def _split_compound_names(name: str) -> list[str]:
    """Split a compound credit into candidate artist names, handling Oxford/list commas."""
    parts = _COMPOUND_SPLIT.split(name)
    if len(parts) < 2:
        return []
    candidates: list[str] = []
    for index, part in enumerate(parts):
        # Only split on commas before the final separator (e.g. "A, B & C" -> ["A", "B", "C"]).
        subparts = part.split(",") if index < len(parts) - 1 else [part]
        for sub in subparts:
            cleaned = sub.strip(" ,;:/-")
            if cleaned:
                candidates.append(cleaned)
    return candidates


def _track_artists(data: OwnedData, album_id: str) -> list[dict[str, Any]]:
    songs = sorted((song for song in data.songs if song["album_id"] == album_id), key=track_order)
    artists: dict[str, dict[str, Any]] = {}
    for song in songs:
        name = song.get("artist")
        if not name or is_various_artists(name):
            continue
        owned = _find_owned_artist(data, name)
        if owned is not None and not is_various_artists(owned["name"]):
            artists[owned["id"]] = owned
    return [_artist_item(artist, artist["name"]) for artist in artists.values()] if len(artists) >= 2 else []


def local_album_artists(
    data: OwnedData | None, album: dict[str, Any] | None, shown_artist: str,
) -> list[dict[str, Any]]:
    """Resolve 2+ artists from compilation tracks, structured artist IDs, or a guarded local split."""
    if is_various_artists(shown_artist):
        return _track_artists(data, album["id"]) if data is not None and album is not None else []
    if data is not None and album is not None:
        canonical = data.artist_identities.canonical
        resolved: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for aid in album.get("artist_ids") or ():
            target = canonical.get(aid, aid)
            if target in seen_ids:
                continue
            entry = data.artists_by_id.get(target)
            if entry is None or is_various_artists(entry["name"]):
                continue
            seen_ids.add(target)
            key = entry.get("key") or normalize_key(entry["name"])
            if key and key in seen_keys:
                continue
            if key:
                seen_keys.add(key)
            resolved.append(_artist_item(entry, entry["name"]))
        if len(resolved) >= 2:
            return resolved

    if not compound_credit(shown_artist) or _is_verified_single_artist(data, shown_artist):
        return []

    candidates = _split_compound_names(shown_artist)
    if len(candidates) < 2:
        return []

    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    any_owned = False
    for candidate in candidates:
        if is_various_artists(candidate):
            continue
        owned = _find_owned_artist(data, candidate)
        item = _artist_item(owned, candidate)
        if item["key"] and item["key"] not in seen_keys:
            seen_keys.add(item["key"])
            items.append(item)
            if owned is not None:
                any_owned = True
    return items if len(items) >= 2 and any_owned else []


def _extract_mb_credits(credits: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    extracted: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for row in credits:
        if not isinstance(row, dict):
            continue
        artist = row.get("artist") if isinstance(row.get("artist"), dict) else {}
        mbid = normalize_mbid(artist.get("id"))
        if mbid == _VARIOUS_ARTISTS:
            continue
        name = str(artist.get("name") or row.get("name") or "").strip()
        if not name or is_various_artists(name):
            continue
        dedupe_key = mbid or normalize_key(name)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        extracted.append((name, mbid))
    return extracted


def credit_rows(credits):
    parsed = _extract_mb_credits(credits)
    return [{"name": n, "mbid": m} for n, m in parsed] if len(parsed) >= 2 else []


def network_album_artists(
    network: ArtistNetwork,
    data: OwnedData | None,
    shown_artist: str,
    shown_name: str,
    release_group_mbid: str | None,
    *,
    remaining,
    cancelled,
) -> list[dict[str, Any]]:
    """Resolve 2+ artists from MusicBrainz artist-credit (cached), enriched with owned state."""
    if is_various_artists(shown_artist) or not compound_credit(shown_artist):
        return []
    mb = getattr(network, "musicbrainz", None)
    if mb is None:
        return []

    cache_id = release_group_mbid or f"{normalize_key(shown_artist)}/{normalize_key(shown_name)}"
    key = provider_cache_key("album-artists", 0, cache_id, "credits")

    def fetch(rem, canc) -> list[dict[str, Any]]:
        raw_credits: list[dict[str, Any]] = []
        if release_group_mbid and hasattr(mb, "release_group_credits"):
            raw_credits = mb.release_group_credits(release_group_mbid, remaining=rem, cancelled=canc)
        elif hasattr(mb, "release_groups_named"):
            groups = mb.release_groups_named(shown_artist, shown_name, remaining=rem, cancelled=canc)
            group = musicbrainz_group(groups, shown_artist, shown_name)
            raw_credits = (group or {}).get("artist-credit") or []
        result = credit_rows(raw_credits)
        write_cached(network.cache_write, key, result, time.time())
        return result

    hit = read_or_revalidate(
        network.cache_read, key, submit=network.refresh_submit,
        positive_ttl=SIMILAR_TTL_SECONDS, refetch=fetch,
    )
    rows = hit if hit is not None else fetch(remaining, cancelled)
    return credited_artists(data, rows)


def credited_artists(data, rows):
    """Apply current library ownership to cached MusicBrainz credits."""
    if not isinstance(rows, list) or len(rows) < 2:
        return []

    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for row in rows:
        name = str(row.get("name") or "").strip()
        mbid = normalize_mbid(row.get("mbid"))
        if not name:
            continue
        owned = _find_owned_artist(data, name, mbid)
        item = _artist_item(owned, name, mbid)
        if item["key"] and item["key"] not in seen_keys:
            seen_keys.add(item["key"])
            items.append(item)
    return items if len(items) >= 2 else []
