"""Project cover-color releases against the current owned album index."""

import re

from discovery.search.normalize import normalize_key, normalize_mbid

_HEX = re.compile(r"[0-9a-f]{6}")


def normalize_color(color: str) -> str:
    """Accept RGB hex with optional leading hash and surrounding whitespace."""
    color = color.strip().removeprefix("#").lower()
    if not _HEX.fullmatch(color):
        raise ValueError("Color must be six hexadecimal digits.")
    return color


def cover_color_items(rows, owned):
    """Join exact release IDs first, then unique artist/title pairs without conflicting IDs."""
    if not rows:
        return []
    by_release, by_name = {}, {}
    for album in owned.albums if owned is not None else ():
        if not album.get("id"):
            continue
        release = normalize_mbid(album.get("release_mbid"))
        if release and (release not in by_release or album["id"] < by_release[release]["id"]):
            by_release[release] = album
        key = normalize_key(album.get("artist")), normalize_key(album.get("name"))
        if all(key):
            by_name.setdefault(key, []).append(album)

    items = []
    for row in rows:
        owner = by_release.get(row["release_mbid"])
        artist_key, album_key = normalize_key(row["artist"]), normalize_key(row["album"])
        if owner is None:
            matches = by_name.get((artist_key, album_key), ())
            if len(matches) == 1 and not normalize_mbid(matches[0].get("release_mbid")):
                owner = matches[0]
        items.append({
            **row,
            "owned": None if owned is None else owner is not None,
            "album_id": owner["id"] if owner else None,
            "artist_key": owner.get("artist_key", artist_key) if owner else artist_key,
            "album_key": owner.get("name_key", album_key) if owner else album_key,
        })
    return items
