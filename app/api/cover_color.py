"""Authenticated cover-color discovery API (LB-32)."""

import os

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.api.dependencies import get_librarian
from app.api.search import owned_view
from app.services.layered_cache import LayeredCache, Loaded
from discovery.cover_color import cover_color_items, normalize_color
from discovery.search.cache import NEGATIVE_TTL_SECONDS, POSITIVE_TTL_SECONDS
from discovery.search.network import LIMITER
from integrations.listenbrainz.cover_color import MAX_RELEASES, REQUEST_BUDGET, cover_releases
from settings.service import listenbrainz_username

router = APIRouter()
_CACHE = LayeredCache("cover_color", max_entries=256, wait_seconds=REQUEST_BUDGET)


def _load(color):
    rows = cover_releases(color, limiter=LIMITER)
    if rows is None:
        return Loaded(None)
    return Loaded(rows, POSITIVE_TTL_SECONDS if rows else NEGATIVE_TTL_SECONDS)


@router.get("/api/discovery/cover-color")
def cover_color(
    response: Response,
    color: str = Query(max_length=32),
    count: int = Query(default=MAX_RELEASES, ge=1, le=MAX_RELEASES),
    librarian=Depends(get_librarian),
):
    """Return similar covers with current library ownership."""
    try:
        color = normalize_color(color)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    body = {"state": "unconfigured", "color": color, "index_state": None, "total_count": 0, "items": []}
    settings = librarian._discovery_settings_read()
    try:
        listenbrainz_username(lambda: settings)
    except ValueError:
        return body
    token = str(settings.get("listenbrainz_token") or os.environ.get("LISTENBRAINZ_TOKEN", "")).strip()
    if not token:
        return body

    rows = _CACHE.get_or_load(color, lambda: _load(color))
    if rows is None:
        return {**body, "state": "unavailable"}
    view = owned_view(librarian)
    return {**body, "state": "ready" if rows else "empty", "index_state": view.state,
            "total_count": len(rows), "items": cover_color_items(rows[:count], view.data)}
