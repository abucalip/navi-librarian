"""Library browsing route (contract section 3.2). HTTP adapter only."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from httpx import HTTPError

from app.api.dependencies import get_librarian
from pydantic import BaseModel, Field

from app.api.insights import STORE_FILE
from app.api.search import local_owned_view, owned_index_for, owned_view
from app.services.dashboard_sections import library_genre_counts
from app.services.genre_covers import genre_cover_ids
from discovery.search.album_filters import ALBUM_FILTERS
from discovery.search.normalize import normalize_query
from discovery.search.query import (
    ALBUM_SORTS,
    ARTIST_SORTS,
    LIBRARY_ORDERS,
    SONG_SORTS,
    CursorError,
    decode_cursor,
    encode_cursor,
    library_albums_page,
    library_page,
    library_songs_page,
)

from intelligence.api.artist_insights import load_artist_play_counts
from intelligence.store import open_readonly, open_writer
from intelligence.store.artist_crosswalk import change_anchor, change_decision, read_portrait, request_refresh
from integrations.navidrome.client import NavidromeAPIError

router = APIRouter()
logger = logging.getLogger(__name__)


def iso_timestamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_limit(raw: str | None) -> int:
    if raw is None:
        return 60
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= 200:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 200.")
    return value


def _library_response(sorts, page_fn, q, sort, order, cursor, limit, librarian, filters=(), filter=None):
    """Shared body of the library browsing routes."""
    if sort not in sorts:
        raise HTTPException(status_code=400, detail="sort must be one of: " + ", ".join(sorts) + ".")
    if order is not None and order not in LIBRARY_ORDERS:
        raise HTTPException(status_code=400, detail="order must be asc or desc.")
    if filter and filter not in filters:
        raise HTTPException(status_code=400, detail="filter must be one of: " + ", ".join(filters) + ".")
    extra = {"filter": filter} if filter else {}
    cursor_options = {"collection": "songs"} if page_fn is library_songs_page else extra
    page_size = _parse_limit(limit)
    query = normalize_query(q or "")
    # The effective direction goes into the cursor, so a page request cannot change it midway.
    effective = order or sorts[sort]

    view = owned_view(librarian)
    if view.data is None:
        # building and unavailable are never reported as an empty library.
        return {
            "items": [],
            "next_cursor": None,
            "total": None,
            "index_state": view.state,
            "snapshot_at": None,
        }

    offset = 0
    if cursor:
        try:
            offset = decode_cursor(cursor, query=query, sort=sort, order=effective, **cursor_options)
        except CursorError:
            raise HTTPException(status_code=400, detail="cursor is not valid for this request.")

    page_options = extra
    if page_fn is library_page:
        page_options = {"raw_query": q, "play_counts": _artist_play_counts(librarian, view.data)}
    items, next_offset, total = page_fn(
        view.data, query=query, sort=sort, offset=offset, limit=page_size, order=effective, **page_options,
    )
    return {
        "items": items,
        "next_cursor": None if next_offset is None else encode_cursor(
            offset=next_offset, query=query, sort=sort, order=effective, **cursor_options,
        ),
        "total": total,
        "index_state": view.state,
        "snapshot_at": iso_timestamp(view.data.built_at),
    }


def _artist_play_counts(librarian, data):
    if librarian is None:  # The offline snapshot probe supplies an index without a Librarian.
        return {}
    path = librarian.DATA_DIR / STORE_FILE
    if path.exists():
        try:
            with closing(open_readonly(path)) as db:
                return load_artist_play_counts(db, data)
        except sqlite3.Error:
            logger.warning("Could not read saved artist play counts.")
    return {}


@router.get("/api/library/artists")
def library_artists(
    q: str | None = None,
    sort: str = "name",
    order: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    librarian=Depends(get_librarian),
):
    return _library_response(
        ARTIST_SORTS, library_page, q, sort, order, cursor, limit, librarian,
    )


@router.get("/api/library/albums")
def library_albums(
    q: str | None = None,
    sort: str = "name",
    order: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    filter: str | None = None,
    librarian=Depends(get_librarian),
):
    return _library_response(
        ALBUM_SORTS, library_albums_page, q, sort, order, cursor, limit, librarian,
        filters=ALBUM_FILTERS, filter=filter,
    )


@router.get("/api/library/songs")
def library_songs(
    q: str | None = None,
    sort: str = "title",
    order: str | None = None,
    cursor: str | None = None,
    limit: str | None = None,
    librarian=Depends(get_librarian),
):
    """List owned songs with the metadata needed to play them."""
    return _library_response(
        SONG_SORTS, library_songs_page, q, sort, order, cursor, limit, librarian,
    )


@router.get("/api/library/genres")
def library_genres(librarian=Depends(get_librarian)):
    """List all named genres in the library with their album and song counts."""
    try:
        items = library_genre_counts(librarian.api_call)
    except (HTTPError, NavidromeAPIError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=502, detail="Could not load genres from Navidrome.") from exc

    if items:
        covers = genre_cover_ids(local_owned_view(librarian))
        for item in items:
            item["cover_ids"] = covers.get(item["tag"], [])
    return {"items": items}


class ArtistIdentityDecision(BaseModel):
    action: Literal["same", "different", "automatic"]
    canonical_id: str | None = None


class ArtistDiscogsAnchor(BaseModel):
    discogs_id: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,19}$")


def _artist_generation(librarian, *ids):
    view = owned_view(librarian)
    if view.data is None:
        raise HTTPException(409, "The library index is not ready.")
    artists = view.data.original_artists or view.data.artists_by_id
    if any(ident not in artists for ident in ids):
        raise HTTPException(404, "Unknown owned artist ID.")
    return view.data.generation


@router.put("/api/library/artists/{artist_id}/identity/{other_id}")
def set_artist_identity(
    artist_id: str, other_id: str, body: ArtistIdentityDecision, librarian=Depends(get_librarian),
):
    """Confirm same artist, split and block a pair, or clear its decision."""
    if artist_id == other_id:
        raise HTTPException(400, "Provide two distinct artist IDs.")
    preferred = body.canonical_id
    if body.action == "same":
        preferred = preferred or artist_id
        if preferred not in (artist_id, other_id):
            raise HTTPException(400, "canonical_id must identify one of the two artists.")
    elif preferred is not None:
        raise HTTPException(400, "canonical_id is only allowed for a same-artist decision.")
    generation = _artist_generation(librarian, artist_id, other_id)
    with closing(open_writer(librarian.DATA_DIR / STORE_FILE)) as db:
        action = None if body.action == "automatic" else body.action
        change_decision(db, generation, artist_id, other_id, action, preferred)
    owned_index_for(librarian).refresh(generation)
    return {"artist_id": artist_id, "other_id": other_id, "action": body.action, "canonical_id": preferred}


@router.put("/api/library/artists/{artist_id}/discogs-anchor")
def set_artist_discogs_anchor(artist_id: str, body: ArtistDiscogsAnchor, librarian=Depends(get_librarian)):
    """Set or clear the owner's verified Discogs artist ID."""
    generation = _artist_generation(librarian, artist_id)
    path = librarian.DATA_DIR / STORE_FILE
    with closing(open_writer(path)) as db:
        change_anchor(db, generation, artist_id, body.discogs_id)
    request_refresh(path, generation)
    owned_index_for(librarian).refresh(generation)
    return {"artist_id": artist_id, "discogs_id": body.discogs_id}


@router.get("/api/library/artists/{artist_id}/portrait")
def artist_portrait(artist_id: str, librarian=Depends(get_librarian)):
    """Serve the attributed Commons derivative from the scoped cache."""
    view = owned_view(librarian)
    item = view.data.artist_identities.evidence.get(artist_id) if view.data else None
    portrait = item.get("portrait") if item else None
    if not portrait:
        raise HTTPException(404, "No cached artist portrait.")
    result = read_portrait(librarian.DATA_DIR / STORE_FILE, view.data.generation, artist_id, portrait["source_url"])
    if result is None:
        raise HTTPException(404, "No cached artist portrait.")
    return Response(result["image"], media_type=result["media_type"], headers={"Cache-Control": "private, max-age=300"})
