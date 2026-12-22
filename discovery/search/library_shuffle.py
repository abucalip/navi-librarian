"""A random draw of owned songs, for "Shuffle everything" and a genre's Shuffle. Pure: the caller gives the random source."""
from __future__ import annotations

import random
from typing import Any

from discovery.search.index import OwnedData
from discovery.search.normalize import normalize_tag
from discovery.search.query import library_song_item


def shuffled_songs(data: OwnedData, count: int, rng: random.Random, tag: str = "") -> list[dict[str, Any]]:
    """Up to ``count`` different songs in random order, each in the shape of ``GET /api/library/songs``.

    With a normalized ``tag``, only songs of albums whose genre it is: the albums the genre page lists as owned.
    """
    albums = {album["id"]: album for album in data.albums}
    songs = data.songs
    if tag:
        inside = {album["id"] for album in data.albums if normalize_tag(album.get("genre") or "") == tag}
        songs = [song for song in songs if song["album_id"] in inside]
    drawn = rng.sample(songs, min(count, len(songs)))
    return [library_song_item(song, data, albums.get(song["album_id"])) for song in drawn]
