"""One owned song's favourite, for the players' heart. HTTP adapter only.

Navidrome keeps the star. It is read live and never from the owned index, so a change shows at once.
"""
import logging

from fastapi import APIRouter, Body, Depends, HTTPException

from app.api.dependencies import get_librarian
from integrations.navidrome.client import NavidromeAPIError

router = APIRouter()
logger = logging.getLogger(__name__)
NOT_FOUND = 70  # Subsonic: the requested data was not found


def _navidrome(librarian, method: str, song_id: str):
    try:
        return librarian.api_call(method, id=song_id)
    except NavidromeAPIError as exc:
        if str(exc.code) == str(NOT_FOUND):
            raise HTTPException(status_code=404, detail="That song is not in the library.") from exc
        logger.warning("Navidrome refused %s for a song favourite", method)
        raise HTTPException(status_code=502, detail="Navidrome did not accept that.") from exc
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("Navidrome did not answer %s for a song favourite", method, exc_info=True)
        raise HTTPException(status_code=502, detail="Navidrome did not answer.") from exc


def _song(librarian, song_id: str) -> dict:
    song = (_navidrome(librarian, "getSong", song_id) or {}).get("song") or {}
    if not song.get("id"):
        raise HTTPException(status_code=404, detail="That song is not in the library.")
    return song


@router.get("/api/library/songs/{song_id}/favourite")
def get_song_favourite(song_id: str, librarian=Depends(get_librarian)):
    return {"id": song_id, "favourite": bool(_song(librarian, song_id).get("starred"))}


@router.put("/api/library/songs/{song_id}/favourite")
def put_song_favourite(song_id: str, body: dict = Body(...), librarian=Depends(get_librarian)):
    """Sets or clears the song's star in Navidrome. Repeating a call is safe; success is only what Navidrome confirmed."""
    choice = body.get("favourite")
    if not isinstance(choice, bool):
        raise HTTPException(status_code=400, detail="favourite must be true or false")
    _song(librarian, song_id)  # star answers ok for an id that is no song
    _navidrome(librarian, "star" if choice else "unstar", song_id)
    return {"id": song_id, "favourite": choice}
