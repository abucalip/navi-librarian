"""Authenticated personal and upcoming Fresh Releases (LB-23)."""

from datetime import date
import os
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response

from app.api.dependencies import get_librarian
from app.api.search import owned_view
from app.services.similar_precompute import cache_reader
from discovery.fresh_release_view import release_view
from discovery.search.network import LIMITER
from integrations.listenbrainz.fresh_releases import FreshReleasesError, fresh_releases
from settings.service import listenbrainz_username

router = APIRouter()


@router.get("/api/discovery/fresh-releases")
def personal_releases(
    response: Response,
    view: Literal["personal", "upcoming"] = "personal",
    release_type: Literal["Album", "EP", "Single"] | None = None,
    count: int = Query(default=30, ge=1, le=150),
    librarian=Depends(get_librarian),
):
    """Unavailable personal data leaves the separate MusicBrainz list usable."""
    response.headers["Cache-Control"] = "no-store"
    today = date.today()  # Server's local calendar day, recalculated even on cache hits.
    body = {"state": "unconfigured", "view": view, "release_type": release_type,
            "as_of": today.isoformat(), "index_state": None, "total_count": 0, "items": [],
            "fallback": "/api/discovery/new_releases"}
    settings = librarian._discovery_settings_read()
    token = str(settings.get("listenbrainz_token") or os.environ.get("LISTENBRAINZ_TOKEN", "")).strip()
    try:
        username = listenbrainz_username(lambda: settings)
    except ValueError:
        return body
    if not token:
        return body
    try:
        rows = fresh_releases(username, token=token, read=cache_reader(librarian),
                              write=librarian._discovery_write_list, limiter=LIMITER)
    except FreshReleasesError:
        return {**body, "state": "unavailable"}
    if rows is None:
        return body
    owned = owned_view(librarian)
    result = release_view(rows, owned.data, today=today, view=view,
                          release_type=release_type, count=count)
    return {**body, **result, "state": "ready" if result["total_count"] else "empty",
            "index_state": owned.state}
