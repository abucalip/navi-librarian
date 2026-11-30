"""Resolve an exact Deezer artist and read its English biography."""

import httpx

from app.services.apple_artist_bio import normalize_artist_name
from app.services.artist_bio import clean_biography_html

_SEARCH_URL = "https://api.deezer.com/search/artist"
_AUTH_URL = "https://auth.deezer.com/login/anonymous"
_BIO_URL = "https://pipe.deezer.com/api"
_TIMEOUT = 2.0
# Deezer serves the biography through the web endpoint used by Navidrome's Deezer agent.
_BIO_QUERY = (
    "query ArtistBio($artistId: String!) {\n"
    "\t\t\tartist(artistId: $artistId) {\n"
    "\t\t\t\tbio {\n"
    "\t\t\t\t\tfull\n"
    "\t\t\t\t}\n"
    "\t\t\t}\n"
    "\t\t}"
)


def lookup_artist_biography(client, name: str) -> tuple[str | None, bool]:
    """Return (biography, answered), distinguishing provider errors from catalog misses."""
    try:
        response = client.get(_SEARCH_URL, params={"q": name, "limit": 10}, timeout=_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
        if payload.get("error") or not isinstance(payload.get("data"), list):
            return None, False
        wanted = normalize_artist_name(name)
        ids = {
            str(row["id"])
            for row in payload["data"]
            if isinstance(row, dict)
            and normalize_artist_name(row.get("name")) == wanted
            and str(row.get("id", "")).isascii()
            and str(row.get("id", "")).isdigit()
        }
        if len(ids) != 1:
            return None, True

        response = client.get(_AUTH_URL, params={"jo": "p", "rto": "c", "i": "c"}, timeout=_TIMEOUT)
        response.raise_for_status()
        token = response.json().get("jwt")
        if not isinstance(token, str) or not token:
            return None, False
        response = client.post(
            _BIO_URL,
            headers={"Authorization": f"Bearer {token}", "Accept-Language": "en",
                     "Referer": "https://www.deezer.com/"},
            json={"operationName": "ArtistBio", "variables": {"artistId": ids.pop()}, "query": _BIO_QUERY},
            timeout=_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("errors") or not isinstance(payload.get("data"), dict):
            return None, False
        artist = payload["data"].get("artist") or {}
        bio = (artist.get("bio") or {}).get("full")
        return (clean_biography_html(bio) or None, True) if isinstance(bio, str) else (None, True)
    except (httpx.HTTPError, ValueError, AttributeError):
        return None, False
