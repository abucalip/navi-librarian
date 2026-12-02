"""Bounded reads from the public ListenBrainz cover-color endpoint."""

import json
import time

import httpx

from discovery.search.normalize import normalize_mbid
from integrations.listenbrainz.client import request_headers
from recommendation_run_metrics import record_provider_call

MAX_RELEASES = 25
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
REQUEST_BUDGET = 10.0


def _release(row):
    if not isinstance(row, dict):
        return None
    mbid = normalize_mbid(row.get("release_mbid"))
    artist, album, distance = (row.get(key) for key in ("artist_name", "release_name", "dist"))
    if not mbid or not all(isinstance(name, str) and name.strip() for name in (artist, album)):
        return None
    # The greatest possible Euclidean distance in 8-bit RGB is sqrt(3) * 255.
    if type(distance) not in (int, float) or not 0 <= distance <= 442:
        return None
    rgb = row.get("color")
    if not isinstance(rgb, list) or len(rgb) != 3 or not all(
        type(channel) is int and 0 <= channel <= 255 for channel in rgb
    ):
        rgb = None
    image_id = row.get("caa_id")
    cover_url = (
        f"https://coverartarchive.org/release/{mbid}/{image_id}-250.jpg"
        if type(image_id) is int and 0 < image_id < 2**63 else None
    )
    return {"release_mbid": mbid, "artist": artist.strip(), "album": album.strip(),
            "rgb": rgb, "distance": distance, "cover_url": cover_url}


def parse_releases(body):
    """Rank the sampled releases by similarity and keep the closest row per release."""
    payload = body.get("payload") if isinstance(body, dict) else None
    rows = payload.get("releases") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_RELEASES:
        raise ValueError("Invalid cover-color response")
    valid = [release for row in rows if (release := _release(row)) is not None]
    if rows and not valid:
        raise ValueError("Invalid cover-color releases")
    unique = {}
    for release in sorted(valid, key=lambda row: row["distance"]):
        unique.setdefault(release["release_mbid"], release)
    return list(unique.values())


def cover_releases(color, *, limiter, stream=httpx.stream):
    """Return ranked rows, including valid empty results, or None on source failure."""
    deadline = time.monotonic() + REQUEST_BUDGET
    if not limiter.admit("listenbrainz", REQUEST_BUDGET - 0.1):
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        record_provider_call("listenbrainz", "cover_color")
        with stream(
            "GET", f"https://api.listenbrainz.org/1/explore/color/{color}",
            params={"count": MAX_RELEASES}, headers=request_headers({}),
            timeout=min(4.0, remaining), follow_redirects=False,
        ) as response:
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() >= deadline or len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                    return None
                content.extend(chunk)
        releases = parse_releases(json.loads(content))
        return releases if time.monotonic() < deadline else None
    except (httpx.HTTPError, ValueError, RecursionError):
        return None
