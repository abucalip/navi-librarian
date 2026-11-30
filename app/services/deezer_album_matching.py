"""Pure matching policy for Deezer album metadata payloads."""

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

_AMPERSAND = re.compile(r"\s*&\s*")
_LEADING_THE = re.compile(r"^the\s+", re.IGNORECASE)
_LIGATURES = str.maketrans({
    "æ": "ae",
    "œ": "oe",
    "ø": "o",
    "đ": "d",
    "ł": "l",
})


def normalize_catalog_name(value: Any) -> str:
    """Normalize catalog names for conservative exact-match comparisons."""
    return "".join(char.casefold() for char in str(value or "") if char.isalnum())


def fold_catalog_name(value: Any) -> str:
    """Normalize catalog names across diacritics, punctuation, case, and ``&``/``and``."""
    text = _AMPERSAND.sub(" and ", str(value or ""))
    decomposed = unicodedata.normalize("NFKD", text).casefold().translate(_LIGATURES)
    return "".join(
        char
        for char in decomposed
        if not unicodedata.combining(char) and char.isalnum()
    )


def artist_names_match(left: Any, right: Any) -> bool:
    """True when two artist names match after catalog folding (tolerating a leading ``The``)."""
    left_key = fold_catalog_name(left)
    right_key = fold_catalog_name(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    left_trimmed = fold_catalog_name(_LEADING_THE.sub("", str(left or "").strip()))
    right_trimmed = fold_catalog_name(_LEADING_THE.sub("", str(right or "").strip()))
    return bool(left_trimmed and left_trimmed != "the" and left_trimmed == right_trimmed)


def exact_artist_matches(
    albums: Iterable[dict[str, Any]], artist: str
) -> list[dict[str, Any]]:
    """Keep only catalog rows whose artist matches the requested artist."""
    if not fold_catalog_name(artist):
        return []
    return [
        item for item in albums
        if artist_names_match((item.get("artist") or {}).get("name"), artist)
    ]


def exact_album_matches(
    albums: Iterable[dict[str, Any]], artist: str, album: str
) -> list[dict[str, Any]]:
    """Keep only catalog rows whose artist and album both match exactly."""
    album_key = fold_catalog_name(album)
    if not fold_catalog_name(artist) or not album_key:
        return []
    return [
        item for item in albums
        if artist_names_match((item.get("artist") or {}).get("name"), artist)
        and fold_catalog_name(item.get("title")) == album_key
    ]


def release_year(value: Any) -> int | None:
    """Return a plausible four-digit release year, otherwise None."""
    year_text = str(value or "")[:4]
    if year_text.isdigit() and 1900 <= int(year_text) <= 2100:
        return int(year_text)
    return None


_COLLAB_SPLIT = re.compile(
    r"\s*(?:,|&|\band\b|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|/|\+|×)\s*",
    re.IGNORECASE,
)


def _artist_credit_contains(requested_artist: str, candidate_artist: str) -> bool:
    """True when ``candidate_artist`` matches one credited artist inside a collaboration string."""
    if not candidate_artist:
        return False
    parts = [part.strip() for part in _COLLAB_SPLIT.split(requested_artist) if part.strip()]
    return len(parts) > 1 and any(artist_names_match(part, candidate_artist) for part in parts)


def artwork_match_score(item: dict[str, Any], artist: str, album: str) -> int:
    """Score a Deezer album for artwork lookup, tolerating punctuation and diacritic differences."""
    raw_candidate_artist = str((item.get("artist") or {}).get("name") or "")
    candidate_artist = raw_candidate_artist.casefold()
    candidate_album = str(item.get("title") or "").casefold()
    artist_key = artist.casefold()
    album_key = album.casefold()
    norm_artist = fold_catalog_name(artist)
    norm_candidate_artist = fold_catalog_name(raw_candidate_artist)
    norm_album = fold_catalog_name(album)
    norm_candidate_album = fold_catalog_name(candidate_album)
    score = 0
    if artist_key == candidate_artist or artist_names_match(artist, raw_candidate_artist):
        score += 5
    elif (
        (artist_key and artist_key in candidate_artist)
        or (norm_artist and norm_artist in norm_candidate_artist)
        or _artist_credit_contains(artist, raw_candidate_artist)
    ):
        score += 2
    if album_key == candidate_album or (norm_album and norm_album == norm_candidate_album):
        score += 8
    elif (album_key and (album_key in candidate_album or candidate_album in album_key)) or (
        norm_album and norm_candidate_album
        and (norm_album in norm_candidate_album or norm_candidate_album in norm_album)
    ):
        score += 4
    return score

def exact_album_release_year(
    albums: Iterable[dict[str, Any]], artist: str, album: str
) -> int | None:
    """Return the first plausible year from exact artist-and-album matches."""
    for item in exact_album_matches(albums, artist, album):
        year = release_year(item.get("release_date"))
        if year is not None:
            return year
    return None
