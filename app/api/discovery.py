"""Discovery API routes.

HTTP adapters only: recommendation and discovery behavior remains in the
existing librarian domain functions. Preserve the API contract while the routes
are separated from app assembly.
"""
import json

from fastapi import APIRouter, Depends, HTTPException

from app.api.dependencies import get_librarian
from app.api.utils import parse_result
from discovery import artist_block, artist_lean, genre_block, lens_service
from discovery.new_count import count_new_items, parse_since
from discovery.pick_why import attach_why
from discovery.taste_families import deep_dive_row

router = APIRouter()

# Registered before the /api/discovery/{list_name} route so its path is not read as a list name.
@router.get("/api/discovery/blocked-genres")
def blocked_genres(librarian=Depends(get_librarian)):
    """Genres the owner blocked from discovery lists (Star Operation S2a)."""
    try:
        librarian._discovery_init()
        return {"genres": genre_block.list_blocked(librarian.DISCOVERY_DB)}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read blocked genres.")


@router.post("/api/discovery/blocked-genres")
def block_genre(payload: dict, librarian=Depends(get_librarian)):
    genre = genre_block.clean_genre(payload.get("genre"))
    if not librarian._music_key(genre):
        raise HTTPException(status_code=400, detail="genre is required")
    try:
        librarian._discovery_init()
        name = genre_block.block_genre(librarian.DISCOVERY_DB, genre, librarian._music_key)
        return {"ok": True, "genre": name}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not block the genre.")


@router.delete("/api/discovery/blocked-genres")
def unblock_genre(payload: dict, librarian=Depends(get_librarian)):
    genre = genre_block.clean_genre(payload.get("genre"))
    if not librarian._music_key(genre):
        raise HTTPException(status_code=400, detail="genre is required")
    try:
        librarian._discovery_init()
        removed = genre_block.unblock_genre(librarian.DISCOVERY_DB, genre, librarian._music_key)
        return {"ok": True, "genre": genre, "removed": removed}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not unblock the genre.")


@router.get("/api/discovery/blocked-artists")
def blocked_artists(librarian=Depends(get_librarian)):
    """Artists hidden by "Not this artist" (Star Operation S2c)."""
    try:
        librarian._discovery_init()
        return {"artists": artist_block.list_blocked(librarian.DISCOVERY_DB)}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read blocked artists.")


@router.delete("/api/discovery/blocked-artists")
def unblock_artist(payload: dict, librarian=Depends(get_librarian)):
    artist = str(payload.get("artist") or "").strip()
    if not librarian._music_key(artist):
        raise HTTPException(status_code=400, detail="artist is required")
    try:
        librarian._discovery_init()
        removed = artist_block.unblock_artist(librarian.DISCOVERY_DB, artist, librarian._music_key)
        return {"ok": True, "artist": artist, "removed": removed}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not unblock the artist.")


@router.get("/api/discovery/artist-lean")
def artist_leans(librarian=Depends(get_librarian)):
    """Artists marked More like this or Less like this (Star Operation S2b)."""
    try:
        librarian._discovery_init()
        return {"artists": artist_lean.list_leans(librarian.DISCOVERY_DB)}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read artist preferences.")


@router.post("/api/discovery/artist-lean")
def set_artist_lean(payload: dict, librarian=Depends(get_librarian)):
    artist = str(payload.get("artist") or "").strip()
    lean = str(payload.get("lean") or "").strip()
    if not librarian._music_key(artist):
        raise HTTPException(status_code=400, detail="artist is required")
    if lean not in artist_lean.LEANS:
        raise HTTPException(status_code=400, detail="lean must be more or less")
    try:
        librarian._discovery_init()
        name = artist_lean.set_lean(
            librarian.DISCOVERY_DB, artist, lean, librarian._music_key, payload.get("metadata"))
        return {"ok": True, "artist": name, "lean": lean}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not save the artist preference.")


@router.delete("/api/discovery/artist-lean")
def clear_artist_lean(payload: dict, librarian=Depends(get_librarian)):
    artist = str(payload.get("artist") or "").strip()
    if not librarian._music_key(artist):
        raise HTTPException(status_code=400, detail="artist is required")
    try:
        librarian._discovery_init()
        removed = artist_lean.clear_lean(librarian.DISCOVERY_DB, artist, librarian._music_key)
        return {"ok": True, "artist": artist, "removed": removed}
    except Exception:
        raise HTTPException(status_code=502, detail="Could not clear the artist preference.")


@router.get("/api/recommendations")
def recommendations(count: int = 10, librarian=Depends(get_librarian)):
    if not 1 <= count <= 30:
        raise HTTPException(
            status_code=400,
            detail="count must be between 1 and 30",
        )

    try:
        data = parse_result(librarian.recommend_new_music(count=count))
        if isinstance(data, dict):
            for key in ("recommendations", "items"):
                if isinstance(data.get(key), list):
                    data[key] = attach_why([
                        item for item in data[key]
                        if librarian._discovery_is_album_candidate(item)
                    ], list_name="recommendations")
        return data
    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Could not generate recommendations.",
        )


# Registered before the {list_name} route below, which would otherwise match this path.
@router.get("/api/discovery/lens-feedback")
def lens_feedback(librarian=Depends(get_librarian)):
    try:
        return lens_service.feedback_summary(librarian)
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read lens feedback.")


@router.get("/api/discovery/{list_name}")
def discovery_list(
    list_name: str,
    count: int = 30,
    since: str | None = None,
    librarian=Depends(get_librarian),
):
    allowed = {"personal", "for_me", "classics", "artist_deep_dive", "new_releases"}
    is_lens = list_name in lens_service.lens_names()
    if list_name not in allowed and not is_lens:
        raise HTTPException(status_code=404, detail="Unknown discovery list.")
    if not 1 <= count <= 150:
        raise HTTPException(status_code=400, detail="count must be between 1 and 150")
    since_dt = None
    if since is not None and since.strip():
        try:
            since_dt = parse_since(since)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    try:
        if is_lens:
            data = parse_result(lens_service.list_response(librarian, list_name, count))
        else:
            data = parse_result(
                librarian.discovery_get_list(list_name=list_name, count=count)
            )
    except Exception:
        raise HTTPException(status_code=502, detail="Could not retrieve the discovery list.")
    if list_name in {"new_releases", "artist_deep_dive"} and isinstance(data, dict):
        for key in ("items", "recommendations"):
            for item in data.get(key) or []:
                if isinstance(item, dict):
                    if not item.get("release_group_mbid") and item.get("mbid"):
                        item["release_group_mbid"] = item["mbid"]
                    if list_name == "artist_deep_dive":
                        item.update(deep_dive_row(item))
    if since_dt is not None and isinstance(data, dict):
        data["new_count"] = count_new_items(data, since_dt)
    return data


@router.post("/api/discovery/{list_name}/refresh")
def refresh_discovery_list(list_name: str, payload: dict | None = None, librarian=Depends(get_librarian)):
    if list_name not in {"personal", "classics", "artist_deep_dive", "new_releases", "all"}:
        raise HTTPException(status_code=404, detail="Unknown discovery list.")
    payload = payload or {}
    count = payload.get("count", 20)
    # JSON booleans are Python integers, and int(...) silently truncates floats
    # or accepts numeric strings. Require an actual JSON integer at this boundary.
    if type(count) is not int:
        raise HTTPException(status_code=400, detail="count must be an integer")
    if not 1 <= count <= 20:
        raise HTTPException(status_code=400, detail="count must be between 1 and 20")
    try:
        result = parse_result(
            librarian.discovery_refresh_list(list_name=list_name, count=count)
        )
        if list_name == "all":
            # Lens lists are built in the app layer (lens_service), so the manual "all" refresh
            # starts them too. It returns at once; the setting decides whether anything runs.
            lens_service.start_refresh(librarian)
        return result
    except Exception:
        raise HTTPException(status_code=502, detail="Could not refresh the discovery list.")


@router.post("/api/discovery/feedback")
def discovery_feedback(payload: dict, librarian=Depends(get_librarian)):
    artist = str(payload.get("artist") or "").strip()
    album = str(payload.get("album") or "").strip()
    action = str(payload.get("action") or "").strip()
    if not artist or not album:
        raise HTTPException(status_code=400, detail="artist and album are required")
    if action not in {"save", "dismiss", "dismiss_artist", "remove_for_me"}:
        raise HTTPException(status_code=400, detail="Unsupported feedback action")
    try:
        return parse_result(librarian.discovery_set_feedback(
            artist=artist,
            album=album,
            action=action,
            metadata_json=json.dumps(payload.get("metadata") or {}, ensure_ascii=False),
        ))
    except Exception:
        raise HTTPException(status_code=502, detail="Could not save discovery feedback.")

