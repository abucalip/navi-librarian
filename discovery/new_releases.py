"""Build New Releases from MusicBrainz release groups and local library inventory."""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import date, timedelta
from typing import Any

from discovery import recommendations
from integrations.provider_gate import musicbrainz_lane

NEW_RELEASES_MAX_WAIT = 60.0  # the build queues for a slot; a refused one is reported as an error


def new_release_window(today: date) -> tuple[str, int, int]:
    """Return the ISO cutoff, earliest query year, and current year for a 730-day window."""
    cutoff_date = (today - timedelta(days=730)).isoformat()
    return cutoff_date, int(cutoff_date[:4]), today.year


def build_new_release_lookup(
    artist: str,
    *,
    artist_key: str,
    earliest_year: int,
    current_year: int,
) -> tuple[str, str]:
    """Build the stable cache key and MusicBrainz query for one library artist."""
    cache_key = f"mb:new-releases:v1:{earliest_year}:{artist_key}"
    escaped_artist = artist.replace("\\", "\\\\").replace('"', '\\"')
    query = (
        f'artist:"{escaped_artist}" AND primarytype:album '
        f'AND firstreleasedate:[{earliest_year} TO {current_year}]'
    )
    return cache_key, query


def fetch_artist_release_groups(
    cache_key: str,
    query: str,
    *,
    cache_get: Callable[..., Any],
    cache_set: Callable[..., Any],
    http_get: Callable[..., Any],
    headers: Mapping[str, str],
    lane: Any = None,
) -> tuple[Any, str | None]:
    """Read cached release groups or fetch/cache them, returning a safe error type.

    The caller owns artist iteration; a request takes a MusicBrainz slot from the shared gate
    (``lane``), and injected effects keep cache and transport independently testable.
    """
    import httpx

    payload = cache_get(cache_key, ttl_seconds=30 * 24 * 60 * 60)
    if payload is not None:
        return payload, None
    try:
        lane = lane or musicbrainz_lane(NEW_RELEASES_MAX_WAIT)
        if not lane.acquire():
            return None, "RateLimited"
        response = http_get(
            "https://musicbrainz.org/ws/2/release-group/",
            params={"query": query, "fmt": "json", "limit": 100},
            headers=dict(headers),
            timeout=20,
        )
        lane.penalize_response(response)
        response.raise_for_status()
        payload = response.json().get("release-groups", [])
        if not isinstance(payload, list):
            payload = []
        cache_set(cache_key, payload)
        return payload, None
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        return None, type(exc).__name__


def select_artist_release_candidates(
    release_groups: list[Any],
    *,
    artist: str,
    artist_record: Mapping[str, Any],
    owned: set[tuple[str, str]],
    cutoff_date: str,
    current_year: int,
    music_key: Callable[[Any], str],
    is_album_candidate: Callable[[Any], bool],
    exact_artist_credit_matches: Callable[[Any, str], bool],
    is_various_artists: Callable[[Any], bool],
    today: str | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Select eligible, unowned release groups credited exactly to one library artist.

    Provider retrieval, cache/error handling, rate limiting, and global candidate
    merging remain with the caller. Dependencies are injected to preserve the
    existing discovery rules without importing the server module. When ``today``
    (ISO date) is given, releases dated after it are excluded; partial dates
    compare as their earliest possible day.
    """
    selected: dict[tuple[str, str], dict[str, Any]] = {}
    for group in release_groups:
        if not isinstance(group, dict) or group.get("primary-type") != "Album":
            continue
        title = str(group.get("title") or "").strip()
        release_date = str(group.get("first-release-date") or "")
        year_text = release_date[:4]
        if not title or not year_text.isdigit():
            continue
        year = int(year_text)
        if release_date < cutoff_date or year > current_year:
            continue
        if today is not None and release_date > today:
            continue
        candidate = {
            "artist": artist,
            "album": title,
            "year": year,
            "first_release_date": release_date,
            "mbid": group.get("id"),
            "release_group_mbid": group.get("id"),
            "primary_type": group.get("primary-type"),
            "secondary_types": group.get("secondary-types") or [],
            "discovery_type": "new_release",
            "discovery_source": "MusicBrainz recent release groups",
            "reason": f"Released in {year} by an artist with a full album in your library",
            "artist_library_album_count": int(artist_record.get("album_count") or 0),
        }
        if not is_album_candidate(candidate):
            continue
        artist_credit = group.get("artist-credit")
        if not exact_artist_credit_matches(artist_credit, artist):
            continue
        if is_various_artists(artist):
            continue
        credited_names = " ".join(
            str((part.get("artist") or {}).get("name") or part.get("name") or "")
            for part in (artist_credit or [])
            if isinstance(part, dict)
        )
        if is_various_artists(credited_names):
            continue
        identity = (music_key(artist), music_key(title))
        if identity in owned:
            continue
        old = selected.get(identity)
        if old is None or release_date > old.get("first_release_date", ""):
            selected[identity] = candidate
    return selected


def prepare_new_release_library_scope(
    artists: list[dict[str, Any]],
    albums: list[dict[str, Any]],
    *,
    music_key: Callable[[Any], str],
    is_various_artists: Callable[[Any], bool],
) -> tuple[set[tuple[str, str]], list[dict[str, Any]]]:
    """Return normalized owned identities and full-album-qualified artists.

    This pure inventory policy preserves the existing six-track threshold,
    Various Artists exclusion, stable album-count ordering, and untruncated
    qualified-artist count. Provider access and the 120-artist request bound remain with the caller.
    """
    owned = {
        (music_key(item.get("artist", "")), music_key(item.get("album", "")))
        for item in albums
    }
    full_album_artist_keys = {
        music_key(item.get("artist", ""))
        for item in albums
        if int(item.get("song_count") or 0) >= 6 and item.get("artist")
    }
    qualified_artists = [
        artist for artist in artists
        if artist.get("name")
        and not is_various_artists(artist["name"])
        and music_key(artist["name"]) in full_album_artist_keys
    ]
    qualified_artists.sort(key=lambda item: int(item.get("album_count") or 0), reverse=True)
    return owned, qualified_artists


def merge_release_candidates(existing: dict[tuple[str, str], dict[str, Any]], incoming: Mapping[tuple[str, str], dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Merge per-artist candidates, keeping the newest release per identity.

    Inputs are not mutated. Existing candidates win equal-date ties, preserving
    the server adapter's prior stable merge behavior.
    """
    merged = dict(existing)
    for identity, candidate in incoming.items():
        old = merged.get(identity)
        if old is None or str(candidate.get("first_release_date") or "") > str(old.get("first_release_date") or ""):
            merged[identity] = candidate
    return merged


def build_new_release_response(
    candidates: Mapping[tuple[str, str], dict[str, Any]],
    *,
    qualified_library_artists: int,
    artists_scanned: int,
    lookup_errors: list[dict[str, str]],
    earliest_year: int,
    cutoff_date: str,
    generated_at: float,
) -> dict[str, Any]:
    """Sort selected candidates and shape the established New Releases payload.

    Explicit metadata inputs make the response contract testable without
    clocks, network access, or a Navidrome server.
    """
    items_out = sorted(
        candidates.values(),
        key=lambda item: (
            str(item.get("first_release_date") or ""),
            str(item.get("artist") or "").casefold(),
            str(item.get("album") or "").casefold(),
        ),
        reverse=True,
    )
    return {
        "list": "new_releases",
        "source": "MusicBrainz release groups matched against the Navidrome library",
        "generated_at": generated_at,
        "year_from": earliest_year,
        "date_from": cutoff_date,
        "qualified_library_artists": qualified_library_artists,
        "artists_scanned": artists_scanned,
        "items": items_out[:200],
        "lookup_errors": lookup_errors[:20],
        "limitations": [
            "Only artists with at least one library album containing six or more tracks qualify.",
            "The release window is the previous 730 days.",
            "MusicBrainz release-group coverage and release dates may be incomplete.",
            "The initial refresh is bounded to the 120 library artists with the largest album counts.",
        ],
    }


def build_new_releases_list(
    snapshot,
    *,
    cache_get,
    cache_set,
    http_get,
    music_key,
    is_album_candidate,
    today_fn=date.today,
    now_fn=time.time,
):
    """Find recent full albums by library artists who own at least one full album."""
    owned, qualified_artists = prepare_new_release_library_scope(
        snapshot["artists"],
        snapshot["albums"],
        music_key=music_key,
        is_various_artists=recommendations.is_various_artists,
    )
    cutoff_date, earliest_year, current_year = new_release_window(today_fn())
    candidates = {}
    errors = []
    artist_batch = qualified_artists[:120]
    headers = {"User-Agent": "Discair/1.0 (personal music discovery)"}

    for artist_record in artist_batch:
        artist = artist_record["name"].strip()
        if recommendations.is_various_artists(artist):
            continue
        artist_key = music_key(artist)
        cache_key, query = build_new_release_lookup(
            artist,
            artist_key=artist_key,
            earliest_year=earliest_year,
            current_year=current_year,
        )
        payload, lookup_error = fetch_artist_release_groups(
            cache_key,
            query,
            cache_get=cache_get,
            cache_set=cache_set,
            http_get=http_get,
            headers=headers,
        )
        if lookup_error is not None:
            errors.append({"artist": artist, "error": lookup_error})
            continue

        artist_candidates = select_artist_release_candidates(
            payload if isinstance(payload, list) else [],
            artist=artist,
            artist_record=artist_record,
            owned=owned,
            cutoff_date=cutoff_date,
            current_year=current_year,
            today=today_fn().isoformat(),
            music_key=music_key,
            is_album_candidate=is_album_candidate,
            exact_artist_credit_matches=recommendations.exact_artist_credit_matches,
            is_various_artists=recommendations.is_various_artists,
        )
        candidates = merge_release_candidates(candidates, artist_candidates)

    return build_new_release_response(
        candidates,
        qualified_library_artists=len(qualified_artists),
        artists_scanned=len(artist_batch),
        lookup_errors=errors,
        earliest_year=earliest_year,
        cutoff_date=cutoff_date,
        generated_at=now_fn(),
    )


def enrich_new_release_listeners(items, popularity_lookup, *, pause=None, limit=200):
    """Attach ``listeners`` and ``playcount`` (plus temporary ``lastfm_*`` aliases) to new-release items.

    ``popularity_lookup(artist, album)`` returns a dict with ``listeners`` and ``playcount``
    or None; an item with no result is left without the fields. The server passes a cache-only
    lookup, so no provider request is made; ``pause`` exists for a lookup that does call out.
    A lookup that raises is treated as a miss.
    """
    for item in list(items)[:limit]:
        try:
            stats = popularity_lookup(item.get("artist", ""), item.get("album", ""))
        except Exception:
            stats = None
        if pause is not None:
            pause()
        if not isinstance(stats, dict):
            continue
        listeners = stats.get("listeners")
        playcount = stats.get("playcount")
        if listeners is not None:
            item["listeners"] = int(listeners)
        if playcount is not None:
            item["playcount"] = int(playcount)
    return items
