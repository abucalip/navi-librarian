"""Multi-disc metadata normalization and box-set sub-disc ownership matching."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from discovery.search.disc_layout import disc_of
from discovery.search.normalize import album_match_key, normalize_key

if TYPE_CHECKING:
    from discovery.search.index import OwnedData

_DISC_TITLE_SPLIT_RE = re.compile(r"\s+/\s+")


def normalize_disc_titles(raw: Any) -> list[dict[str, Any]]:
    """Normalize OpenSubsonic ``discTitles`` entries into ``{disc, title, cover_art}`` dicts."""
    if not isinstance(raw, (list, tuple)):
        return []
    by_disc: dict[int, dict[str, Any]] = {}
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        disc = entry.get("disc")
        if not isinstance(disc, int) or isinstance(disc, bool) or disc < 1:
            continue
        title = str(entry.get("title") or "").strip()
        cover_art = str(entry.get("cover_art") or entry.get("coverArt") or "").strip() or None
        by_disc[disc] = {
            "disc": disc,
            "title": title,
            "cover_art": cover_art,
        }
    return [by_disc[n] for n in sorted(by_disc)]


def split_disc_title(title: str) -> list[str]:
    """Return the full disc subtitle plus any slash-delimited album titles inside it.

    Box-set discs frequently pair two original albums on one CD, e.g.
    ``"Shakara / Fela's London Scene"`` or ``"VIP / Authority Stealing"``.
    """
    cleaned = str(title or "").strip()
    if not cleaned:
        return []
    parts = [cleaned]
    for piece in _DISC_TITLE_SPLIT_RE.split(cleaned):
        piece = piece.strip()
        if piece and piece not in parts:
            parts.append(piece)
    return parts


def _artist_member_ids(data: OwnedData, artist_id: str | None) -> set[str]:
    if not artist_id:
        return set()
    return set(data.artist_identities.groups.get(artist_id, (artist_id,)))


def _discs_for_artist(
    data: OwnedData,
    album: Mapping[str, Any],
    member_ids: set[str],
    artist_key: str,
) -> set[int]:
    """Disc numbers in ``album`` that contain at least one track by the artist."""
    album_id = album.get("id")
    if not album_id:
        return set()
    album_matches_artist = (
        (member_ids and (
            album.get("artist_id") in member_ids
            or any(aid in member_ids for aid in album.get("artist_ids") or ())
        ))
        or (artist_key and album.get("artist_key") == artist_key)
    )
    discs: set[int] = set()
    for song in data.songs:
        if song.get("album_id") != album_id:
            continue
        if album_matches_artist:
            discs.add(disc_of(song))
            continue
        if member_ids and song.get("artist_id") in member_ids:
            discs.add(disc_of(song))
            continue
        if artist_key and song.get("artist_key") == artist_key:
            discs.add(disc_of(song))
    return discs


def box_set_ownership_index(
    data: OwnedData | None,
    artist_id: str | None,
    artist_key: str,
) -> dict[str, dict[str, Any]]:
    """Map normalized sub-disc album titles to their owning box-set disc for one artist."""
    if data is None:
        return {}
    norm_artist = normalize_key(artist_key)
    member_ids = _artist_member_ids(data, artist_id)
    index: dict[str, dict[str, Any]] = {}
    for album in data.albums:
        disc_titles = album.get("disc_titles") or ()
        if not disc_titles:
            continue
        owned_discs = _discs_for_artist(data, album, member_ids, norm_artist)
        if not owned_discs:
            continue
        for entry in disc_titles:
            disc_num = entry.get("disc")
            disc_title = str(entry.get("title") or "").strip()
            if not disc_title or disc_num not in owned_discs:
                continue
            via = {
                "album_id": album["id"],
                "album_key": album["key"],
                "album_title": album["name"],
                "disc_number": disc_num,
                "disc_title": disc_title,
            }
            for part in split_disc_title(disc_title):
                key = album_match_key(part)
                if key and key not in index:
                    index[key] = via
    return index


def find_box_set_ownership(
    data: OwnedData | None,
    artist_id: str | None,
    artist_key: str,
    album_name: str,
) -> dict[str, Any] | None:
    """Return ``owned_via`` metadata if ``album_name`` is owned as a sub-disc in a box set."""
    target = album_match_key(album_name)
    if not target or data is None:
        return None
    return box_set_ownership_index(data, artist_id, artist_key).get(target)


def box_set_disc_songs(
    data: OwnedData | None,
    owned_via: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return owned library songs belonging to the referenced box-set disc."""
    if data is None or not owned_via:
        return []
    album_id = owned_via.get("album_id")
    disc_number = owned_via.get("disc_number")
    if not album_id or not isinstance(disc_number, int):
        return []
    return sorted(
        (
            song for song in data.songs
            if song.get("album_id") == album_id and disc_of(song) == disc_number
        ),
        key=lambda song: song.get("track_number") or 0,
    )


def box_set_sub_albums(
    data: OwnedData | None,
    artist_id: str,
    artist_key: str,
    existing_match_keys: set[str],
    artwork_for: Any,
) -> list[dict[str, Any]]:
    """Return titled box-set discs as virtual owned albums for an artist page."""
    if data is None:
        return []
    norm_artist = normalize_key(artist_key)
    member_ids = _artist_member_ids(data, artist_id)
    seen_keys = set(existing_match_keys)
    sub_albums: list[dict[str, Any]] = []
    for album in data.albums:
        disc_titles = album.get("disc_titles") or ()
        if len(disc_titles) < 2:
            continue
        owned_discs = _discs_for_artist(data, album, member_ids, norm_artist)
        if not owned_discs:
            continue
        for entry in disc_titles:
            disc_num = entry.get("disc")
            disc_title = str(entry.get("title") or "").strip()
            if not disc_title or disc_num not in owned_discs:
                continue
            match_key = album_match_key(disc_title)
            if not match_key or match_key in seen_keys:
                continue
            seen_keys.add(match_key)
            via = {
                "album_id": album["id"],
                "album_key": album["key"],
                "album_title": album["name"],
                "disc_number": disc_num,
                "disc_title": disc_title,
            }
            disc_songs = box_set_disc_songs(data, via)
            years = [s["year"] for s in disc_songs if isinstance(s.get("year"), int)]
            disc_year = min(years) if years else album.get("year")
            cover_id = entry.get("cover_art") or album["id"]
            sub_albums.append({
                "name": disc_title,
                "year": disc_year,
                "song_count": len(disc_songs),
                "key": f"{norm_artist}/{normalize_key(disc_title)}",
                "id": None,
                "artwork_url": artwork_for(cover_id) if cover_id else None,
                "release_group_mbid": None,
                "owned_via": via,
            })
    return sub_albums
