"""Library shuffle route: random owned songs, ready to play. HTTP adapter only."""
import random

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.dependencies import get_librarian
from app.api.library import iso_timestamp
from app.api.search import owned_view
from discovery.search.library_shuffle import shuffled_songs
from discovery.search.normalize import normalize_tag

router = APIRouter()
_RNG = random.Random()


@router.get("/api/library/shuffle")
def get_library_shuffle(
    count: int = Query(200, ge=1, le=500), genre: str | None = Query(None, max_length=100), librarian=Depends(get_librarian),
):
    """``items`` is empty while there is no index; ``index_state`` then says why, so it is not an empty library.

    ``genre`` repeats the tag the draw was kept to, so a client can tell it from a server that does not know the parameter.
    """
    tag = None if genre is None else normalize_tag(genre)
    if tag == "":
        raise HTTPException(status_code=422, detail="genre must not be blank.")
    view = owned_view(librarian)
    return {
        "items": [] if view.data is None else shuffled_songs(view.data, count, _RNG, tag or ""),
        "genre": tag,
        "index_state": view.state,
        "snapshot_at": None if view.data is None else iso_timestamp(view.data.built_at),
    }
