"""Artwork IDs ranked from the existing owned search index."""

from collections import defaultdict
from heapq import nsmallest
from typing import Any

from discovery.search.events import owned_type_available
from discovery.search.index import IndexView, timestamp_epoch
from discovery.search.normalize import normalize_tag

COVERS_PER_GENRE = 9


def cover_rank(album: dict[str, Any]) -> tuple[int, float, str]:
    """Sort by descending plays and library addition date, with stable ID ties."""
    added = timestamp_epoch(album.get("added"))
    return -album.get("plays", 0), -added if added is not None else float("inf"), album["id"]


def genre_cover_ids(view: IndexView) -> dict[str, list[str]]:
    """Map normalized tags to up to nine owned album IDs each."""
    if not owned_type_available(view) or view.data is None:
        return {}
    by_tag = defaultdict(list)
    for album in view.data.albums:
        tag = normalize_tag(album.get("genre") or "")
        if tag:
            by_tag[tag].append(album)
    return {
        tag: [album["id"] for album in nsmallest(COVERS_PER_GENRE, albums, key=cover_rank)]
        for tag, albums in by_tag.items()
    }
