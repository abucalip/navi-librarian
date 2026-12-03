"""Radio Browser discovery. Only lookup returns private provider fields."""
from collections import OrderedDict
from copy import deepcopy
from threading import RLock
from time import monotonic
from uuid import UUID

import httpx

from integrations.radio.logos import RADIO_BROWSER_BASE
from integrations.radio.safe_fetch import USER_AGENT

GENRES = "Jazz Electronic Indie Ambient Classical World Rock Hip-Hop Pop Folk Soul News".split()
ORDERS = dict(trend="clicktrend", votes="votes", clicks="clickcount", bitrate="bitrate",
              name="name", random="random")


def normalize_tags(value):
    tags = {}
    for part in (value or "").split(","):
        tag = part.strip()[:24].strip()
        if tag:
            tags.setdefault(tag.casefold(), tag)
        if len(tags) == 6:
            break
    return list(tags.values())


def _station(row):
    uid = str(UUID(row["stationuuid"]))
    codec = (row.get("codec") or "").strip().upper()
    hls = str(row.get("hls", 0)).lower() in {"1", "true"}
    item = {key: (row.get(key) or "").strip() or None
            for key in ("name", "country", "state", "language")}
    item.update(stationuuid=uid, country_code=row.get("countrycode") or None,
                tags=normalize_tags(row.get("tags")), codec=codec or None, hls=hls,
                relay_ready=not hls and codec in {"MP3", "AAC", "AAC+", "FLAC"},
                homepage_url=row.get("homepage") or None,
                logo_url=f"/api/radio/explore/logo/{uid}",
                preview_url="/api/radio/explore/preview")
    for key, source in (("bitrate", "bitrate"), ("votes", "votes"),
                        ("click_count", "clickcount"), ("click_trend", "clicktrend")):
        item[key] = int(row.get(source) or 0)
    return item


class Directory:
    """Cache one directory per application. The caller owns the HTTP client."""

    def __init__(self, client, clock=monotonic):
        self.client = client
        self.clock = clock
        self.lock = RLock()
        self.cache = {name: OrderedDict() for name in ("facets", "hub", "search", "lookup")}
        self.retry = {}

    def _get(self, path, **params):
        response = self.client.get(f"{RADIO_BROWSER_BASE}/json/{path}", params=params,
                                   headers={"User-Agent": USER_AGENT}, timeout=10)
        response.raise_for_status()
        return response.json()

    def _put(self, group, key, value, ttl, cap):
        cache = self.cache[group]
        cache[key] = self.clock() + ttl, value
        cache.move_to_end(key)
        if len(cache) > cap:
            cache.popitem(last=False)

    def _cached(self, group, key, ttl, cap, load):
        with self.lock:
            cache = self.cache[group]
            expires, old = cache.get(key, (0, None))
            if old is not None and self.clock() < expires:
                cache.move_to_end(key)
                return deepcopy(old)
            if self.clock() < self.retry.get(group, 0):
                if old is None:
                    raise RuntimeError("Radio directory temporarily unavailable")
                return deepcopy(old)
            try:
                value = load()
            except (httpx.HTTPError, ValueError, RuntimeError):
                if group in {"facets", "hub"}:
                    self.retry[group] = self.clock() + 60
                    if old is not None:
                        return deepcopy(old)
                raise
            self._put(group, key, value, ttl, cap)
            return deepcopy(value)

    def facets(self):
        def load():
            params = dict(order="stationcount", reverse="true", hidebroken="true")
            counts = {r["name"].casefold(): r["stationcount"] for r in self._get("tags", **params)}
            return dict(genres=[dict(name=g, stationcount=counts.get(g.casefold(), 0)) for g in GENRES],
                        countries=self._get("countries", **params),
                        languages=self._get("languages", **params))
        return self._cached("facets", (), 86400, 1, load)

    def _stations(self, **params):
        items = []
        for row in self._get("stations/search", hidebroken="true", **params):
            item = _station(row)
            self._put("lookup", item["stationuuid"], row, 1800, 512)
            items.append(item)
        return items

    def hub(self):
        def load():
            facets = self.facets()
            return dict(stats={"stations": self._get("stats")["stations"]}, genres=facets["genres"],
                        countries=facets["countries"][:16],
                        trending=self._stations(order="clicktrend", reverse="true", limit=12),
                        high_bitrate=[s for s in self._stations(order="bitrate", reverse="true",
                                                               bitrateMin=192, limit=50)
                                      if not s["hls"]][:8])
        return self._cached("hub", (), 900, 1, load)

    def search(self, *, q="", tag="", country_code="", language="", bitrate_min=0,
               relay_ready=True, sort="trend", limit=30, offset=0):
        if not 1 <= limit <= 50 or offset < 0 or bitrate_min not in (0, 128, 192):
            raise ValueError("Invalid directory search range")
        filters = dict(name=q, tag=tag, countrycode=country_code, language=language)
        params = {k: v.strip().casefold() for k, v in filters.items() if v.strip()}
        params.update(order=ORDERS[sort], reverse=str(sort != "name").lower(), bitrateMin=bitrate_min)

        def load():
            rows = self._stations(**params, offset=offset, limit=limit + 1)
            items = [s for s in rows[:limit] if not relay_ready or s["relay_ready"]]
            return dict(items=items, total_returned=len(items), has_more=len(rows) > limit)
        key = tuple(params.items()), relay_ready, limit, offset
        return self._cached("search", key, 120, 128, load)

    def lookup(self, stationuuid):
        uid = str(UUID(stationuuid))

        def load():
            for row in self._get(f"stations/byuuid/{uid}"):
                if str(UUID(row["stationuuid"])) == uid:
                    return row
            raise LookupError("Unknown directory station")
        return self._cached("lookup", uid, 1800, 512, load)

    def click(self, uid):
        """Radio Browser asks clients to count explicit playback attempts."""
        try:
            self._get(f"url/{UUID(uid)}")
        except (httpx.HTTPError, ValueError):
            pass
