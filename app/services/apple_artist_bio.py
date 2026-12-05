"""Direct Apple Music artist-biography lookup using its public iTunes and web endpoints.

The iTunes Search API resolves the primary matching artist to an Apple artist ID. The public artist page
embeds its full About biography in serialized page data; the artist header is accepted only when its
Apple artist ID matches. JSON-LD description is a fallback. No developer token or Navidrome plugin is required.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from app.services.artist_bio import clean_biography_html

APPLE_SEARCH_URL = "https://itunes.apple.com/search"
APPLE_PAGE_URL = "https://music.apple.com/{country}/artist/x/{artist_id}"
APPLE_CLASSICAL_PAGE_URL = "https://classical.music.apple.com/{country}/artist/{artist_id}"
APPLE_COUNTRIES = ("us",)
APPLE_TIMEOUT = 2.0
APPLE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
    ),
    "Accept": "text/html,application/json",
}
_JSON_LD = re.compile(
    r"<script\b(?=[^>]*\btype=[\"']application/ld\+json[\"'])[^>]*>(.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_SERIALIZED_SERVER_DATA = re.compile(
    r"<script\b(?=[^>]*\bid=[\"']serialized-server-data[\"'])[^>]*>(.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PLACEHOLDER = re.compile(r"\bApple[\s\u00a0]+Music\b", re.IGNORECASE)
_CLASSICAL_BIO_SECTION = re.compile(
    r"<h2\b[^>]*>\s*Biography\s*</h2>(.*?)(?=<h[1-6]\b|</section\s*>|</main\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_PARAGRAPH = re.compile(r"<p\b[^>]*>(.*?)</p\s*>", re.IGNORECASE | re.DOTALL)


def normalize_artist_name(value: str) -> str:
    """Compare names without case, accents, punctuation, or spacing differences."""
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(char for char in decomposed if char.isalnum())


def _find_page_profile(node: Any, artist_id: str, depth: int = 0) -> tuple[str | None, str | None] | None:
    """Find the artist header's full bio and localized title in Apple's serialized page data."""
    if depth > 20:
        return None
    fallback_title: str | None = None
    if isinstance(node, dict):
        descriptor = node.get("contentDescriptor")
        identifiers = descriptor.get("identifiers") if isinstance(descriptor, dict) else None
        if (
            isinstance(identifiers, dict)
            and str(identifiers.get("storeAdamID", "")) == artist_id
            and descriptor.get("kind") == "artist"
            and node.get("title") is not None
            and ("bio" in node or "circleArtwork" in node)
        ):
            bio = node.get("bio")
            cleaned_bio = clean_biography_html(bio) if isinstance(bio, str) else None
            title = str(node.get("title") or "").strip() or None
            if cleaned_bio:
                return cleaned_bio, title
            fallback_title = title
        for value in node.values():
            found = _find_page_profile(value, artist_id, depth + 1)
            if found is not None:
                if found[0]:
                    return found
                if fallback_title is None and found[1]:
                    fallback_title = found[1]
    elif isinstance(node, list):
        for value in node:
            found = _find_page_profile(value, artist_id, depth + 1)
            if found is not None:
                if found[0]:
                    return found
                if fallback_title is None and found[1]:
                    fallback_title = found[1]
    return (None, fallback_title) if fallback_title is not None else None


def _find_page_biography(node: Any, artist_id: str, depth: int = 0) -> str | None:
    """Find the artist header's full bio in Apple's serialized page data."""
    found = _find_page_profile(node, artist_id, depth)
    return found[0] if found is not None else None


def parse_artist_profile(page: str, artist_id: int | str) -> tuple[str | None, str | None]:
    """Extract (biography, localized_name) from serialized page data matching ``artist_id``."""
    target_id = str(artist_id or "").strip()
    if not target_id.isdigit():
        return None, None
    fallback_name: str | None = None
    for match in _SERIALIZED_SERVER_DATA.finditer(page or ""):
        try:
            payload = json.loads(match.group(1))
        except (TypeError, ValueError):
            continue
        found = _find_page_profile(payload, target_id)
        if found is None:
            continue
        bio, title = found
        if bio:
            return bio, title
        if fallback_name is None and title:
            fallback_name = title
    return None, fallback_name


def _is_placeholder(value: str) -> bool:
    first_sentence = re.split(r"(?<=[.!?])\s+", value, maxsplit=1)[0]
    return bool(_PLACEHOLDER.search(first_sentence))


def _find_description(node: Any, wanted: str, depth: int = 0) -> str | None:
    """Find a JSON-LD artist description whose name exactly matches the requested artist."""
    if depth > 12:
        return None
    if isinstance(node, dict):
        name = node.get("name")
        description = node.get("description")
        types = node.get("@type", [])
        if isinstance(types, str):
            types = [types]
        allowed = {"musicgroup", "musicartist", "person"}
        if (
            isinstance(name, str)
            and normalize_artist_name(name) == wanted
            and any(str(kind).rstrip("/").rsplit("/", 1)[-1].casefold() in allowed for kind in types)
            and isinstance(description, str)
        ):
            text = clean_biography_html(description)
            if text and not _is_placeholder(text):
                return text
        for value in node.values():
            found = _find_description(value, wanted, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_description(value, wanted, depth + 1)
            if found:
                return found
    return None


def parse_artist_biography(page: str, artist: str, artist_id: int | None = None) -> str | None:
    """Prefer the full artist-page bio; retain JSON-LD as a short-description fallback."""
    if artist_id is not None:
        for match in _SERIALIZED_SERVER_DATA.finditer(page or ""):
            try:
                payload = json.loads(match.group(1))
            except (TypeError, ValueError):
                continue
            bio = _find_page_biography(payload, str(artist_id))
            if bio:
                return bio

    wanted = normalize_artist_name(artist)
    if not wanted:
        return None
    for match in _JSON_LD.finditer(page or ""):
        try:
            payload = json.loads(match.group(1))
        except (TypeError, ValueError):
            continue
        bio = _find_description(payload, wanted)
        if bio:
            return bio
    return None


def pick_apple_artist_id(results: list[dict[str, Any]], artist: str) -> int | None:
    """Pick the primary Apple Music artist ID from iTunes Search in result order."""
    cleaned_key = str(artist or "").strip().casefold()
    wanted = normalize_artist_name(artist)
    if not wanted:
        return None
    normalized_fallback: int | None = None
    for item in results:
        if not isinstance(item, dict) or item.get("wrapperType") != "artist":
            continue
        raw_id = str(item.get("artistId", ""))
        if not raw_id.isdigit():
            continue
        item_name = str(item.get("artistName") or "").strip()
        if item_name.casefold() == cleaned_key:
            return int(raw_id)
        if normalized_fallback is None and normalize_artist_name(item_name) == wanted:
            normalized_fallback = int(raw_id)
    return normalized_fallback


def _parse_classical_biography(page: str) -> str | None:
    section = _CLASSICAL_BIO_SECTION.search(page)
    if section is None:
        return None
    paragraphs = [clean_biography_html(value) for value in _PARAGRAPH.findall(section.group(1))]
    return "\n\n".join(filter(None, paragraphs)) or None


def lookup_artist_biography(get, artist: str) -> tuple[str | None, bool]:
    """Return (biography, answered): answered distinguishes a no-bio result from provider failure."""
    name = str(artist or "").strip()
    if not name:
        return None, True
    try:
        response = get(
            APPLE_SEARCH_URL,
            params={
                "term": name, "entity": "musicArtist", "attribute": "artistTerm",
                "limit": 10, "country": APPLE_COUNTRIES[0],
            },
            headers=APPLE_HEADERS,
            timeout=APPLE_TIMEOUT,
        )
        response.raise_for_status()
        results = response.json().get("results") or []
    except Exception:
        return None, False

    artist_id = pick_apple_artist_id(results, name)
    if artist_id is None:
        return None, True

    answered = True
    for country in APPLE_COUNTRIES:
        try:
            response = get(
                APPLE_PAGE_URL.format(country=country, artist_id=artist_id),
                headers=APPLE_HEADERS,
                follow_redirects=True,
                timeout=APPLE_TIMEOUT,
            )
            response.raise_for_status()
            if response.url.path.rstrip("/").rsplit("/", 1)[-1] != str(artist_id):
                answered = False
                continue
            biography = parse_artist_biography(response.text, name, artist_id)
            if biography:
                return biography, True
        except Exception:
            answered = False

    # Some artists have an editorial biography only in the Classical catalog.
    try:
        response = get(
            APPLE_CLASSICAL_PAGE_URL.format(country=APPLE_COUNTRIES[0], artist_id=artist_id),
            headers=APPLE_HEADERS,
            follow_redirects=True,
            timeout=APPLE_TIMEOUT,
        )
        if response.status_code == 404:
            return None, answered
        response.raise_for_status()
        if response.url.path.rstrip("/").rsplit("/", 1)[-1] != str(artist_id):
            return None, False
        biography = _parse_classical_biography(response.text)
        if biography:
            return biography, True
    except Exception:
        return None, False
    return None, answered
