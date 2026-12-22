"""A random draw of owned songs, for "Shuffle everything". Pure: the caller gives the random source."""
from __future__ import annotations

import random
from typing import Any

from discovery.search.index import OwnedData
from discovery.search.query import library_song_item


def shuffled_songs(data: OwnedData, count: int, rng: random.Random) -> list[dict[str, Any]]:
    """Up to ``count`` different songs in random order, each in the shape of ``GET /api/library/songs``."""
    albums = {album["id"]: album for album in data.albums}
    drawn = rng.sample(data.songs, min(count, len(data.songs)))
    return [library_song_item(song, data, albums.get(song["album_id"])) for song in drawn]
