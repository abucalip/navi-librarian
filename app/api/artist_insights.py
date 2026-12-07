"""Read-only artist listening insights route."""
import sqlite3
from contextlib import closing

from fastapi import APIRouter, Depends, HTTPException

from app.api.dependencies import get_librarian
from app.api.insights import STORE_FILE
from app.api.search import local_owned_view
from intelligence.api.artist_insights import build_artist_insights_body
from intelligence.store import open_readonly

router = APIRouter()


@router.get("/api/insights/artists/recent")
def artist_insights(librarian=Depends(get_librarian)):
    path = librarian.DATA_DIR / STORE_FILE
    if not path.exists():
        return build_artist_insights_body(None, None)

    try:
        with closing(open_readonly(path)) as db:
            return build_artist_insights_body(db, local_owned_view(librarian).data)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=502, detail="Could not read artist insights.") from exc
