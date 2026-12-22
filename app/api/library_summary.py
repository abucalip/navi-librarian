"""Library summary route: the counts behind the clients' "Your library" card. HTTP adapter only."""
import time

from fastapi import APIRouter, Depends

from app.api.dependencies import get_librarian
from app.api.library import iso_timestamp
from app.api.search import owned_view
from discovery.search.library_summary import library_summary

router = APIRouter()


@router.get("/api/library/summary")
def get_library_summary(librarian=Depends(get_librarian)):
    """``summary`` is null while there is no index: building or unavailable is never reported as zero."""
    view = owned_view(librarian)
    return {
        "summary": None if view.data is None else library_summary(view.data, now=time.time()),
        "index_state": view.state,
        "snapshot_at": None if view.data is None else iso_timestamp(view.data.built_at),
    }
