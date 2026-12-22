"""What the owner marked on an owned album: its favourite, and the stars on its songs. HTTP adapter only.

Navidrome keeps both. They are read from it live and never from the owned index, so a change shows at once.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, StrictBool

from app.api.dependencies import get_librarian
from integrations.navidrome.client import NavidromeAPIError, items

router = APIRouter()
logger = logging.getLogger(__name__)
NOT_FOUND = 70  # Subsonic: the requested data was not found


class FavouriteChoice(BaseModel):
    favourite: StrictBool


def _navidrome(librarian, method: str, **params):
    try:
        return librarian.api_call(method, **params)
    except NavidromeAPIError as exc:
        if str(exc.code) == str(NOT_FOUND):
            raise HTTPException(status_code=404, detail="That album is not in the library.") from exc
        logger.warning("Navidrome refused %s for album marks", method)
        raise HTTPException(status_code=502, detail="Navidrome did not accept that.") from exc
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("Navidrome did not answer %s for album marks", method, exc_info=True)
        raise HTTPException(status_code=502, detail="Navidrome did not answer.") from exc


def _album(librarian, album_id: str) -> dict:
    album = _navidrome(librarian, "getAlbum", id=album_id).get("album")
    if not album:
        raise HTTPException(status_code=404, detail="That album is not in the library.")
    return album


@router.get("/api/library/albums/{album_id}/marks")
def get_album_marks(album_id: str, librarian=Depends(get_librarian)):
    """``ratings`` maps a song id to 1-5; a song that has no rating is left out."""
    album = _album(librarian, album_id)
    return {
        "id": album_id,
        "favourite": bool(album.get("starred")),
        "ratings": {song["id"]: song["userRating"] for song in items(album.get("song")) if song.get("id") and song.get("userRating")},
    }


@router.put("/api/library/albums/{album_id}/favourite")
def put_album_favourite(album_id: str, choice: FavouriteChoice, librarian=Depends(get_librarian)):
    """Sets or clears the album's star in Navidrome. Repeating a call is safe; success is only what Navidrome confirmed."""
    _album(librarian, album_id)  # star answers ok for an id that is no album
    _navidrome(librarian, "star" if choice.favourite else "unstar", albumId=album_id)
    return {"id": album_id, "favourite": choice.favourite}
