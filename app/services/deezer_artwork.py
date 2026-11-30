"""Pure selection and shaping policy for Deezer artwork results."""

from collections.abc import Iterable
from typing import Any

from app.services.deezer_album_matching import artwork_match_score, release_year


def select_album_artwork(
    albums: Iterable[dict[str, Any]], artist: str, album: str
) -> dict[str, Any] | None:
    """Choose a sufficiently relevant album result and shape its artwork payload."""
    best_rank = (0, False)
    match = None
    artwork = None
    for item in albums:
        # Prefer the 500px cover for cards, but keep smaller covers when that is all Deezer has.
        cover = (item.get("cover_big") or item.get("cover_xl") or item.get("cover_medium")
                 or item.get("cover_small") or item.get("cover"))
        rank = (artwork_match_score(item, artist, album), bool(cover))
        if rank[0] >= 9 and rank > best_rank:
            best_rank = rank
            match = item
            artwork = cover

    if match is None:
        return None
    return {
        "artwork_url": artwork.replace("http://", "https://", 1) if artwork else None,
        "image_kind": "album",
        "source": "Deezer",
        "matched_artist": (match.get("artist") or {}).get("name"),
        "matched_album": match.get("title"),
        "year": release_year(match.get("release_date")),
    }


def _fans(value: Any) -> int:
    """Deezer's fan count as a number; a missing or odd value counts as none."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def pick_artist(artists: Iterable[dict[str, Any]], artist: str) -> dict[str, Any] | None:
    """The Deezer artist with exactly this name (case aside), or None.

    Deezer lists several unrelated artists with the same name (a label's one-off release, a
    tribute act) in a changing order, so the first exact match is not necessarily the artist.
    Among the exact names, the one with the most fans is the artist people mean; the list order
    breaks ties.
    """
    artist_key = artist.casefold()
    if not artist_key:
        return None
    exact = [item for item in artists if str(item.get("name") or "").casefold() == artist_key]
    return max(exact, key=lambda item: _fans(item.get("nb_fan"))) if exact else None


def select_artist_artwork(
    artists: Iterable[dict[str, Any]], artist: str, year: int | None = None
) -> dict[str, Any] | None:
    """Select the exact-name artist (see ``pick_artist``) and shape its photo payload."""
    match = pick_artist(artists, artist)
    if match is None:
        return None

    photo = match.get("picture_big") or match.get("picture_xl") or match.get("picture_medium")
    if not photo:
        return None

    return {
        "artwork_url": photo.replace("http://", "https://", 1),
        "image_kind": "artist",
        "source": "Deezer",
        "matched_artist": match.get("name"),
        "year": year,
    }
