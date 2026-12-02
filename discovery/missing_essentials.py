"""Missing Essentials section for artist pages (LB-30).

Reuses the cached ListenBrainz ``/1/popularity/top-recordings-for-artist/{mbid}``
list (30-day cache shared with Artist Radio, LB-17), intersects it with
``OwnedData.songs`` through the shared conservative recording matcher (LB-02/03),
and exposes top unowned recordings with single-track Download eligibility.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from discovery.recording_match import match_recordings
from discovery.search.index import OwnedData
from discovery.search.normalize import normalize_key, normalize_mbid
from integrations.listenbrainz.jspf import PlaylistTrack

MISSING_ESSENTIALS_LIMIT = 10
SOURCE = "listenbrainz"


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _download_eligibility(artist: str, title: str, album: str | None) -> tuple[bool, str | None]:
    """Match ``POST /api/acquire/track`` requirements: artist, title, and album."""
    if not artist or not title:
        return False, "missing_metadata"
    if not album:
        return False, "missing_album"
    return True, None


def select_missing_essentials(
    rows: Sequence[Mapping[str, Any]],
    owned_data: OwnedData,
    *,
    artist_name: str,
    limit: int = MISSING_ESSENTIALS_LIMIT,
) -> list[dict[str, Any]]:
    """Return top unowned ListenBrainz recordings in popularity order with download eligibility."""
    if not rows or limit <= 0:
        return []

    default_artist = _clean_text(artist_name)
    entries: list[tuple[int, Mapping[str, Any], PlaylistTrack]] = []
    for popularity_rank, row in enumerate(rows, start=1):
        title = _clean_text(row.get("title"))
        if not title:
            continue
        artist = _clean_text(row.get("artist")) or default_artist
        album = _clean_text(row.get("album")) or None
        duration = row.get("duration_ms")
        duration_ms = duration if isinstance(duration, int) and not isinstance(duration, bool) and duration > 0 else None
        track = PlaylistTrack(
            position=len(entries),
            recording_mbid=normalize_mbid(row.get("recording_mbid")),
            title=title,
            artist=artist or None,
            album=album,
            duration_ms=duration_ms,
            release_mbid=normalize_mbid(row.get("release_mbid")),
        )
        entries.append((popularity_rank, row, track))

    if not entries:
        return []

    matches = match_recordings((track for _, _, track in entries), owned_data)

    # Exclude any recording or title already owned or ambiguously matched in the library
    # so a lower-ranked compilation duplicate never leaks in as a "missing" track.
    excluded_mbids: set[str] = set()
    excluded_titles: set[str] = set()
    for (_, _, track), match in zip(entries, matches):
        if match.state == "missing":
            continue
        if track.recording_mbid:
            excluded_mbids.add(track.recording_mbid)
        title_key = normalize_key(track.title)
        if title_key:
            excluded_titles.add(title_key)

    seen_mbids: set[str] = set()
    seen_titles: set[str] = set()
    items: list[dict[str, Any]] = []
    for (popularity_rank, row, track), match in zip(entries, matches):
        if match.state != "missing":
            continue
        if track.recording_mbid and (
            track.recording_mbid in excluded_mbids or track.recording_mbid in seen_mbids
        ):
            continue
        title_key = normalize_key(track.title)
        if not title_key or title_key in excluded_titles or title_key in seen_titles:
            continue

        if track.recording_mbid:
            seen_mbids.add(track.recording_mbid)
        seen_titles.add(title_key)

        artist = _clean_text(track.artist)
        title = _clean_text(track.title)
        album = _clean_text(track.album) or None
        eligible, reason = _download_eligibility(artist, title, album)
        raw_count = row.get("listen_count")
        listen_count = (
            int(raw_count)
            if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool) and raw_count >= 0
            else None
        )
        items.append({
            "rank": len(items) + 1,
            "popularity_rank": popularity_rank,
            "title": title,
            "artist": artist or None,
            "album": album,
            "recording_mbid": track.recording_mbid,
            "release_mbid": track.release_mbid,
            "duration_ms": track.duration_ms,
            "listen_count": listen_count,
            "source": SOURCE,
            "owned": False,
            "download_eligible": eligible,
            "download_reason": reason,
        })
        if len(items) >= limit:
            break
    return items


def missing_essentials(
    network: Any,
    name: str,
    owned_data: OwnedData | None,
    *,
    mbid: str | None,
    remaining,
    cancelled,
    limit: int = MISSING_ESSENTIALS_LIMIT,
) -> dict[str, Any]:
    """Build the ``missing_essentials`` section object for an artist page."""
    fetcher = getattr(network, "top_recordings", None)
    if fetcher is None:
        return {
            "section": "missing_essentials",
            "available": False,
            "complete": False,
            "reason": "source_disabled",
            "items": [],
        }
    if owned_data is None:
        return {
            "section": "missing_essentials",
            "available": False,
            "complete": False,
            "reason": "index_unavailable",
            "items": [],
        }
    canonical_mbid = normalize_mbid(mbid)
    if not canonical_mbid:
        return {
            "section": "missing_essentials",
            "available": False,
            "complete": False,
            "reason": "source_disabled",
            "items": [],
        }
    if cancelled.is_set() or remaining() <= 0:
        return {
            "section": "missing_essentials",
            "available": False,
            "complete": False,
            "reason": "deadline",
            "items": [],
        }
    rows = fetcher(canonical_mbid, remaining=remaining, cancelled=cancelled)
    if rows is None:
        reason = "deadline" if (cancelled.is_set() or remaining() <= 0) else "source_failed"
        return {
            "section": "missing_essentials",
            "available": False,
            "complete": False,
            "reason": reason,
            "items": [],
        }
    items = select_missing_essentials(rows, owned_data, artist_name=name, limit=limit)
    return {
        "section": "missing_essentials",
        "available": True,
        "complete": True,
        "reason": None,
        "items": items,
    }
