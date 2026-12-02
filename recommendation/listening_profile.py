"""Aggregation and background refresh policy for listening history."""

import json
import unicodedata
from collections import Counter
from typing import Any, Iterable


def build_listening_profile(
    listens: Iterable[dict[str, Any]], username: str, days: int
) -> dict[str, Any]:
    """Build the stable public profile payload from ListenBrainz listen records."""
    records = list(listens)
    artists: Counter[str] = Counter()
    albums: Counter[tuple[str, str]] = Counter()
    artist_names: dict[str, str] = {}

    for listen in records:
        meta = listen.get("track_metadata", {})
        artist = (meta.get("artist_name") or "").strip()
        album = meta.get("release_name", "")
        if artist:
            artist_key = unicodedata.normalize("NFC", artist.casefold())
            artist_names.setdefault(artist_key, artist)
            artists[artist_key] += 1
            if album:
                albums[(artist_key, album)] += 1

    return {
        "source": "ListenBrainz",
        "username": username,
        "period_days": days,
        "listens_retrieved": len(records),
        "distinct_artists": len(artists),
        "top_artists": [
            {"artist": artist_names[artist_key], "listens": count}
            for artist_key, count in artists.most_common(15)
        ],
        "top_albums": [
            {"artist": artist_names[artist_key], "album": album, "listens": count}
            for (artist_key, album), count in albums.most_common(10)
        ],
        "note": (
            "History retrieval is bounded to three pages of up to 100 "
            "listens each. If the limit is reached, results may be incomplete."
        ),
        "read_only": True,
    }


def refresh_and_persist_background_profile(
    recent_profile, write_list
) -> dict[str, Any]:
    """Refresh and persist the background profile, returning sanitized failures."""
    try:
        payload = json.loads(recent_profile(days=30))
        if isinstance(payload, dict) and not payload.get("error"):
            payload["background_refresh"] = True
            write_list("listening_profile", payload)
            return {"ok": True, "listens_retrieved": payload.get("listens_retrieved", 0)}
        return {"ok": False, "error": "Listening profile returned an error payload"}
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
