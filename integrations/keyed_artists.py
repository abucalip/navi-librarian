"""Optional artist fallbacks, tried sequentially after YouTube Music."""

import os
import re
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

import httpx

from app.services.layered_cache import LayeredCache, Loaded
from discovery.search.multilingual_norm import lookup_keys
from integrations.provider_gate import Lane, shared_gate

TIDAL = "tidal"
ATLAS = "musicatlas"
TASTE = "tastedive"
PROVIDERS = (TIDAL, ATLAS, TASTE)
_CACHE = LayeredCache("keyed_artists", wait_seconds=4)
_VARIANT = re.compile(r"\s*[-–(\[]\s*(?:\d{4} )?(?:live|remaster(?:ed)?)\b.*$", re.I)
_API = "https://openapi.tidal.com/v2/"
_TASTE_URL = "https://tastedive.com/api/similar"


def _identity(name, lookup):
    if not isinstance(name, str) or not name.strip():
        return None
    key = lookup_keys(name).norm_key
    ids = lookup.aliases.get(key, ()) if lookup else ()
    if len(ids) > 1:
        return None
    return "owned:" + next(iter(ids)) if ids else key


def _neighbors(names, seed, lookup):
    seen = {seed}
    rows = []
    for name in names:
        key = _identity(name, lookup)
        if key and key not in seen:
            seen.add(key)
            rows.append({"name": name.strip()})
    return rows


def _artist_id(body, seed, lookup):
    if not isinstance(body["data"], list) or (body["data"] and "included" not in body):
        raise ValueError("missing search results")
    candidates = {}
    for row in body.get("included", []):
        if row["type"] != "artists" or not str(row["id"]).isdigit():
            continue
        attrs = row["attributes"]
        if _identity(attrs["name"], lookup) == seed:
            candidates[row["id"]] = int(attrs.get("numberOfFollowers") or 0)
    if not candidates:
        return None
    best = max(candidates.values())
    winners = [key for key, count in candidates.items() if count == best]
    return winners[0] if len(winners) == 1 else None


def _ranked(body, kind):
    # JSON:API included resources are unordered. Relationship linkage carries rank.
    attrs = {row["id"]: row["attributes"] for row in body.get("included", []) if row["type"] == kind}
    return [attrs[row["id"]] for row in body["data"] if row["type"] == kind]


def _songs(tracks):
    seen = set()
    rows = []
    for track in sorted(tracks, key=lambda t: float(t.get("popularity") or 0), reverse=True):
        title = track["title"].strip()
        key = lookup_keys(_VARIANT.sub("", title)).norm_key
        if key and key not in seen:
            seen.add(key)
            rows.append({"name": title, "album": None, "listen_count": None, "recording_mbid": None})
    return rows[:10]


def _taste_request(url, *, name, key, timeout):
    # Keep the key-bearing URL out of httpx's INFO request log.
    query = urlencode(dict(q=name, type="music", limit=5, k=key))
    request = urllib.request.Request(url + "?" + query, headers={"User-Agent": "Discair/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return httpx.Response(response.status, content=response.read())
    except urllib.error.HTTPError as exc:
        return httpx.Response(exc.code, headers=dict(exc.headers))


class KeyedArtists:
    """Only configured, budgeted sources participate. None marks a retryable failure."""

    def __init__(self, *, spend=None, get=None, post=None, gate=None, cache=None):
        self.get = get or httpx.get
        self.post = post or httpx.post
        self.gate = gate
        self.cache = _CACHE if cache is None else cache
        self.spend = spend
        self.client_id = os.getenv("TIDAL_CLIENT_ID", "").strip()
        self.secret = os.getenv("TIDAL_CLIENT_SECRET", "").strip()
        self.atlas = os.getenv("MUSICATLAS_API_KEY", "").strip()
        self.taste = os.getenv("TASTEDIVE_API_KEY", "").strip()
        keys = {TIDAL: self.client_id and self.secret, ATLAS: self.atlas, TASTE: self.taste}
        self.enabled = tuple(p for p in PROVIDERS if keys[p] and (spend is None or spend.caps.get(p)))

    def _request(self, provider, remaining, method, url, **kwargs):
        lane = Lane(self.gate or shared_gate(), provider)
        if remaining() <= 0 or not lane.acquire(max_wait=remaining()) or remaining() <= 0:
            raise TimeoutError
        if self.spend is not None:
            self.spend.take(url)
        response = method(url, timeout=max(.01, remaining()), **kwargs)
        if lane.penalize_response(response) or response.status_code != 200:
            raise ValueError("provider unavailable")
        return response.json()

    def _tidal(self, name, facet, seed, lookup, remaining):
        def login():
            data = self._request(TIDAL, remaining, self.post, "https://auth.tidal.com/v1/oauth2/token",
                                 auth=(self.client_id, self.secret), data={"grant_type": "client_credentials"})
            return Loaded(data["access_token"], memory_ttl=max(0, int(data["expires_in"]) - 60))

        token = self.cache.get_or_load(("oauth", self.client_id), login)

        def fetch(path, params):
            return self._request(TIDAL, remaining, self.get, _API + path,
                                 headers={"Authorization": "Bearer " + token}, params={"countryCode": "US", **params})

        def search():
            body = fetch("searchResults", {"filter[query]": name, "include": "artists"})
            return Loaded(_artist_id(body, seed, lookup), memory_ttl=3600)

        artist = self.cache.get_or_load(("artist", seed), search)
        if not artist:
            return []
        base = f"artists/{artist}/relationships/"
        if facet == "top":
            body = fetch(base + "tracks", {"include": "tracks", "collapseBy": "FINGERPRINT"})
            return _songs(_ranked(body, "tracks"))
        body = fetch(base + "similarArtists", {"include": "similarArtists"})
        return _neighbors((r["name"] for r in _ranked(body, "artists")), seed, lookup)

    def _related(self, provider, name, seed, lookup, remaining):
        if provider == ATLAS:
            body = self._request(ATLAS, remaining, self.post, "https://musicatlas.ai/api/similar_artists",
                                 headers={"Authorization": "Bearer " + self.atlas}, json={"artist": name})
            # This endpoint accepts a literal artist name and does not normally echo the seed.
            if _identity(body.get("artist", name), lookup) != seed:
                return []
            names = [row["name"] for row in body["artists"]]
        else:
            body = self._request(TASTE, remaining, _taste_request, _TASTE_URL, name=name, key=self.taste)
            similar = body["similar"]
            matches = [r for r in similar["info"] if r["type"] == "music"]
            if len(matches) != 1 or _identity(matches[0]["name"], lookup) != seed:
                return []
            names = [r["name"] for r in similar["results"] if r.get("type", "music") == "music"]
        return _neighbors(names, seed, lookup)

    def _load(self, provider, name, facet, seed, lookup, budget):
        def load():
            if provider == TIDAL:
                rows = self._tidal(name, facet, seed, lookup, budget)
            else:
                rows = self._related(provider, name, seed, lookup, budget)
            return Loaded(rows, memory_ttl=30 * 86400 if rows else 3600)

        if provider == ATLAS:
            return self._related(provider, name, seed, lookup, budget)
        return self.cache.get_or_load((provider, seed, facet), load)

    def fetch(self, name, facet, *, lookup=None, remaining=lambda: 4, cancelled=None, cache_only=False):
        seed = _identity(name, lookup)
        if not seed:
            return None, []
        failed = False
        for provider in self.enabled:
            if provider == ATLAS and cache_only:
                # A cache warmer would discard these results and consume the day's quota.
                continue
            if facet == "top" and provider != TIDAL:
                continue
            if provider != TIDAL and not seed.startswith("owned:") and len(name.split()) == 1:
                # Name-only services cannot disambiguate an unverified mononym.
                continue
            deadline = time.monotonic() + 4

            def budget(end=deadline):
                return 0 if cancelled and cancelled.is_set() else min(remaining(), end - time.monotonic())

            if budget() <= 0:
                return None
            try:
                rows = self._load(provider, name, facet, seed, lookup, budget)
            except (httpx.HTTPError, OSError, KeyError, ValueError, TypeError, AttributeError):
                failed = True
                continue
            if rows:
                return provider, rows
        return None if failed else (None, [])
