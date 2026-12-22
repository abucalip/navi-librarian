"""Library shuffle route: random owned songs, ready to play. HTTP adapter only."""
import random

from fastapi import APIRouter, Depends, Query

from app.api.dependencies import get_librarian
from app.api.library import iso_timestamp
from app.api.search import owned_view
from discovery.search.library_shuffle import shuffled_songs

router = APIRouter()
_RNG = random.Random()


@router.get("/api/library/shuffle")
def get_library_shuffle(count: int = Query(200, ge=1, le=500), librarian=Depends(get_librarian)):
    """``items`` is empty while there is no index; ``index_state`` then says why, so it is not an empty library."""
    view = owned_view(librarian)
    return {
        "items": [] if view.data is None else shuffled_songs(view.data, count, _RNG),
        "index_state": view.state,
        "snapshot_at": None if view.data is None else iso_timestamp(view.data.built_at),
    }
