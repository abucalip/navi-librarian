"""Find which album a song (artist and title only, as web radios announce it) is from."""
from __future__ import annotations

import json
import re
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unicodedata import normalize

from discovery.search.normalize import normalize_mbid
from integrations.provider_gate import musicbrainz_lane

RECORDING_MAX_WAIT = 15.0  # a radio "Get" click waits for a slot only this long

_PARENS_FEAT = re.compile(r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\b\.?\s*([^)\]]*?)[\)\]]", re.I)
_TRAILING_FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\b\.?\s+(.*)$", re.I)


def _norm(value) -> str:
    return "".join(ch.casefold() for ch in str(value or "") if ch.isalnum())


def _split_featured(value: str) -> tuple[str, list[str]]:
    """Separate trailing or parenthesized featured-artist clauses from an artist or title."""
    featured: list[str] = []

    def capture(match):
        guest = match.group(1).strip(" ()[]")
        if guest:
            featured.append(guest)
        return " "

    cleaned = _PARENS_FEAT.sub(capture, str(value or ""))
    cleaned = _TRAILING_FEAT.sub(capture, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or str(value or "").strip(), featured


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _fetch_recordings(query: str, limit: int):
    request = Request(
        "https://musicbrainz.org/ws/2/recording/?" + urlencode({"query": query, "fmt": "json", "limit": limit}),
        headers={"User-Agent": "Discair/1.0 (personal music discovery)"},
    )
    with urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8")).get("recordings") or []


def _year(release) -> int | None:
    text = str(release.get("date") or "")[:4]
    return int(text) if text.isdigit() else None


def _rank(release):
    """Lower is better: a plain official studio album, then the earliest."""
    group = release.get("release-group") or {}
    plain = group.get("primary-type") == "Album" and not group.get("secondary-types")
    official = release.get("status") == "Official"
    return (0 if plain else 1, 0 if official else 1, _year(release) or 9999)


def _search(query, limit, fetch, lane):
    lane = lane or musicbrainz_lane(RECORDING_MAX_WAIT)
    if not lane.acquire():
        raise OSError("MusicBrainz is rate limited")
    try:
        return fetch(query, limit)
    except HTTPError as exc:
        if exc.code in (429, 503):
            lane.penalize(None)
        raise


def _select_matching_recordings(recordings, artist: str, title: str):
    """Filter MusicBrainz recordings to exact matches, tolerating featured-artist placement."""
    base_artist, artist_guests = _split_featured(artist)
    base_title, title_guests = _split_featured(title)
    norm_artist, norm_title = _norm(artist), _norm(title)
    norm_base_artist, norm_base_title = _norm(base_artist), _norm(base_title)
    guests = [_norm(guest) for guest in (*artist_guests, *title_guests) if _norm(guest)]

    exact = []
    featured_matches = []
    primary_only = []
    for recording in recordings:
        rec_title = str(recording.get("title") or "")
        credits = recording.get("artist-credit") or []
        credit = "".join(c.get("name", "") + c.get("joinphrase", "") for c in credits)
        norm_rec_title, norm_credit = _norm(rec_title), _norm(credit)
        if norm_rec_title == norm_title and norm_credit == norm_artist:
            exact.append(recording)
            continue
        if not guests:
            continue
        rec_base_title, _ = _split_featured(rec_title)
        if _norm(rec_base_title) != norm_base_title:
            continue
        first_artist = credits[0].get("name", "") if credits else ""
        rec_primary = _norm(first_artist) or _norm(_split_featured(credit)[0])
        if norm_base_artist not in (rec_primary, norm_credit):
            continue
        combined = norm_credit + norm_rec_title
        if all(guest in combined for guest in guests):
            featured_matches.append(recording)
        elif norm_credit == norm_base_artist:
            primary_only.append(recording)
    return exact or featured_matches or primary_only


def _matching_recordings(artist: str, title: str, fetch=_fetch_recordings, lane=None):
    """Return MusicBrainz recordings whose title and artist credit match after normalisation."""
    query = f'recording:"{_escape(title)}" AND artist:"{_escape(artist)}"'
    matches = _select_matching_recordings(_search(query, 10, fetch, lane), artist, title)
    if matches:
        return matches
    base_artist, _ = _split_featured(artist)
    base_title, _ = _split_featured(title)
    if (base_artist, base_title) == (artist.strip(), title.strip()):
        return []
    fallback_query = f'recording:"{_escape(base_title)}" AND artist:"{_escape(base_artist)}"'
    return _select_matching_recordings(_search(fallback_query, 10, fetch, lane), artist, title)


def _label(value):
    return " ".join(normalize("NFC", value).casefold().split()) if isinstance(value, str) else ""


def lookup_inbox_album(
    artist, title, *, recording_mbid=None, release_mbid=None, duration_ms=None,
    mapped_release=None, fetch=_fetch_recordings, lane=None,
):
    """Resolve a unique recording and release for an Inbox acquisition."""
    query = (f"rid:{recording_mbid}" if recording_mbid else
             f'recording:"{_escape(title)}" AND artist:"{_escape(artist)}"')
    limit = 100
    rows = _search(query, limit, fetch, lane)
    if len(rows) >= limit:
        return None
    matches = {}
    for row in rows:
        mbid = normalize_mbid(row.get("id"))
        if not mbid or (recording_mbid and mbid != recording_mbid):
            continue
        credit = "".join(c.get("name", "") + c.get("joinphrase", "") for c in row.get("artist-credit") or [])
        if (_label(credit), _label(row.get("title"))) != (_label(artist), _label(title)):
            continue
        length = row.get("length")
        if duration_ms and type(length) is int and abs(duration_ms - length) > 2_000:
            continue
        if release_mbid and not any(
            normalize_mbid(release.get("id")) == release_mbid for release in row.get("releases") or []
        ):
            continue
        matches[mbid] = row
    if len(matches) != 1:
        return None
    mbid, row = next(iter(matches.items()))
    releases = [release for release in row.get("releases") or [] if _label(release.get("title"))]
    if release_mbid:
        releases = [release for release in releases if normalize_mbid(release.get("id")) == release_mbid]
    elif mapped_release and mapped_release[0] == mbid:
        confirmed = [release for release in releases if normalize_mbid(release.get("id")) == mapped_release[1]
                     and _label(release["title"]) == _label(mapped_release[2])]
        releases = confirmed or releases
    if len({_label(release["title"]) for release in releases}) != 1:
        return None
    best = min(releases, key=_rank)
    return mbid, best["title"], _year(best)


def lookup_recording_album(artist: str, title: str, fetch=_fetch_recordings, lane=None):
    """``{"album": str, "year": int | None}`` for the best exact match, else None.

    The request takes a MusicBrainz slot from the shared gate; no slot within the wait raises
    ``OSError`` like any failed lookup."""
    candidates = []
    for recording in _matching_recordings(artist, title, fetch=fetch, lane=lane):
        candidates.extend(r for r in recording.get("releases") or [] if r.get("title"))
    if not candidates:
        return None
    best = min(candidates, key=_rank)
    return {"album": best["title"], "year": _year(best)}


def lookup_recording_mbid(artist: str, title: str, fetch=_fetch_recordings, lane=None) -> str | None:
    """Return the MusicBrainz recording MBID for the best exact match, else None."""
    best_mbid: str | None = None
    best_rank = None
    for recording in _matching_recordings(artist, title, fetch=fetch, lane=lane):
        mbid = str(recording.get("id") or "").strip()
        if not mbid:
            continue
        releases = [r for r in recording.get("releases") or [] if r.get("title")]
        rank = min((_rank(r) for r in releases), default=(2, 2, 9999))
        if best_mbid is None or rank < best_rank:
            best_mbid = mbid
            best_rank = rank
    return best_mbid
