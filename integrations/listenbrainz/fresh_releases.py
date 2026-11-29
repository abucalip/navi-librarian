"""Bounded, cached personal Fresh Releases reads (LB-22; no global feed)."""

import hashlib
import json
import threading
import time
from urllib.parse import quote

import httpx

from discovery.search.normalize import normalize_mbid
from integrations.listenbrainz.client import request_headers
from recommendation_run_metrics import record_provider_call

TTL = 6 * 60 * 60
REQUEST_BUDGET = 15.0
MAX_RELEASES = 1000
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_LOCKS = tuple(threading.Lock() for _ in range(16))


class FreshReleasesError(Exception):
    """Stable error code without provider bodies or credentials."""


def parse_releases(body):
    """Normalize display metadata, retaining source order, editions and date precision."""
    payload = body.get("payload") if isinstance(body, dict) else None
    rows = payload.get("releases") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_RELEASES:
        raise ValueError("Invalid personal fresh releases response")
    releases = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid fresh release")
        artists = row.get("artist_mbids")
        secondary = row.get("release_group_secondary_type")
        if isinstance(secondary, str):
            secondary = [secondary]
        caa_id = row.get("caa_id")
        releases.append({
            "release_group_mbid": normalize_mbid(row.get("release_group_mbid")),
            "release_mbid": normalize_mbid(row.get("release_mbid")),
            "artist": _text(row.get("artist_credit_name")),
            "artist_mbids": [mbid for value in artists if (mbid := normalize_mbid(value))]
            if isinstance(artists, list) else [],
            "album": _text(row.get("release_name")),
            "release_date": _text(row.get("release_date")),
            "primary_type": _text(row.get("release_group_primary_type")),
            "secondary_types": [value for value in secondary if isinstance(value, str)]
            if isinstance(secondary, list) else [],
            "caa_id": caa_id if type(caa_id) is int and caa_id > 0 else None,
            "caa_release_mbid": normalize_mbid(row.get("caa_release_mbid")),
        })
    return releases


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def cache_key(username, token, days):
    """Separate accounts, credentials and windows without persisting secrets in keys."""
    identity = hashlib.sha256(f"{username}\0{token}\0{days}".encode()).hexdigest()
    return f"lb:personal-fresh-releases:v1:{identity}"


def _cached(read, key):
    entry = read(key)
    if not isinstance(entry, dict) or type(entry.get("at")) not in (int, float):
        return None
    if not 0 <= time.time() - entry["at"] < TTL:
        return None
    try:
        return parse_releases(entry.get("body"))
    except (ValueError, TypeError):
        return None


def fresh_releases(username, *, token, read, write, limiter, days=30, client=None):
    """Return normalized rows, or None when unconfigured; failures raise a safe code.

    One paced request, no retries or pagination. Only complete successes (including
    empty feeds) are cached for six hours. Concurrent readers share a cache fill.
    The caller owns persistent cache callbacks and any injected httpx client.
    """
    if type(days) is not int or not 1 <= days <= 90:
        raise ValueError("Fresh Releases days must be between 1 and 90")
    username, token = _text(username), _text(token)
    if not username or not token:
        return None
    key = cache_key(username, token, days)
    deadline = time.monotonic() + REQUEST_BUDGET
    lock = _LOCKS[hash(key) % len(_LOCKS)]
    if not lock.acquire(timeout=REQUEST_BUDGET):
        raise FreshReleasesError("timeout")
    try:
        cached = _cached(read, key)
        if cached is not None:
            return cached
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FreshReleasesError("timeout")
        if not limiter.admit("listenbrainz", max(0, remaining - 0.1)):
            raise FreshReleasesError("rate_limited")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FreshReleasesError("timeout")
        if client is None:
            with httpx.Client() as owned_client:
                body = _fetch(owned_client, username, token, days, remaining)
        else:
            body = _fetch(client, username, token, days, remaining)
        rows = parse_releases(body)
        if time.monotonic() >= deadline:
            raise FreshReleasesError("timeout")
        write(key, {"at": time.time(), "body": body})
        return rows
    except httpx.TimeoutException:
        raise FreshReleasesError("timeout") from None
    except (httpx.HTTPError, ValueError, TypeError):
        raise FreshReleasesError("upstream_error") from None
    finally:
        lock.release()


def _fetch(client, username, token, days, remaining):
    deadline = time.monotonic() + remaining
    record_provider_call("listenbrainz", "personal_fresh_releases")
    with client.stream(
        "GET", f"https://api.listenbrainz.org/1/user/{quote(username, safe='')}/fresh_releases",
        params={"days": days, "past": "true", "future": "true"},
        headers=request_headers({"LISTENBRAINZ_TOKEN": token}),
        timeout=min(10.0, remaining), follow_redirects=False,
    ) as response:
        if response.status_code == 429:
            raise FreshReleasesError("rate_limited")
        response.raise_for_status()
        content = bytearray()
        for chunk in response.iter_bytes():
            if time.monotonic() >= deadline:
                raise FreshReleasesError("timeout")
            content.extend(chunk)
            if len(content) > MAX_RESPONSE_BYTES:
                raise ValueError("Fresh Releases response too large")
        return json.loads(content)
