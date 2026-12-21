"""Exact iTunes and Discogs album lookups shared by interactive pages and counted prefetch."""
import os
import re
from datetime import date
from time import monotonic
from urllib.parse import urlsplit

from app.services import album_links, persistent_metadata
from app.services.layered_cache import LayeredCache, Loaded
from app.services.fallback_artwork import select_apple_artwork
from integrations import provider_gate
from settings.service import discogs_token_and_source

_flights = LayeredCache("catalog-lookup")
ITUNES = "https://itunes.apple.com/"
DISCOGS = "https://api.discogs.com/"


def token_for(librarian):
    read = getattr(librarian, "_discovery_settings_read", dict)
    return discogs_token_and_source(read, os.environ)[0] or os.environ.get("DISCOGS_PERSONAL_ACCESS_TOKEN", "").strip()


def year_of(value):
    text = str(value or "")[:4]
    return int(text) if text.isdecimal() and 1900 <= int(text) <= date.today().year + 1 else None


def best_year(candidates):
    """Keep the earliest credible date, with authoritative sources winning ties."""
    return min(((year, source) for source, value in candidates if (year := year_of(value))),
               default=(None, None), key=lambda pair: pair[0])


def track_score(tracks, count):
    complete = sum(bool(t.get("title") and t.get("duration_seconds") and t.get("track_number")) for t in tracks)
    return bool(count and len(tracks) == count), complete / len(tracks) if tracks else 0


def collection_id(url):
    if str(url).startswith("https://music.apple.com/"):
        last = urlsplit(url).path.rstrip("/").split("/")[-1]
        if last.isdecimal():
            return last
    return None


def apple_tracks(rows, ident, expected):
    ordered = {}
    for row in rows:
        if str(row.get("collectionId")) != ident or row.get("kind") != "song":
            continue
        position = int(row.get("discNumber") or 1), int(row.get("trackNumber") or 0)
        title = str(row.get("trackName") or "").strip()
        if min(position) < 1 or position in ordered or not title:
            return []
        ordered[position] = title, max(0, int(row.get("trackTimeMillis") or 0) // 1000)
    if expected and len(ordered) != int(expected):
        return []
    return [{"track_number": i, "title": title, "duration_seconds": seconds}
            for i, (_, (title, seconds)) in enumerate(sorted(ordered.items()), 1)]


def discogs_tracks(rows):
    tracks = []
    previous = ("", 0)
    for row in rows:
        if row.get("type_", "track") != "track":
            continue
        match = re.fullmatch(r"(?:(\d+)[.-]|([A-Z]))?(\d+)", str(row.get("position") or ""))
        title = str(row.get("title") or "").strip()
        if not match or not title:
            return []
        position = (match[2] or match[1] or "").zfill(4), int(match[3])
        if position <= previous or position[1] < 1:
            return []
        previous = position
        duration = str(row.get("duration") or "")
        seconds = 0
        if re.fullmatch(r"(?:\d+:)?\d+:[0-5]\d", duration):
            for part in duration.split(":"):
                seconds = seconds * 60 + int(part)
        tracks.append({"track_number": len(tracks) + 1, "title": title, "duration_seconds": seconds})
    return tracks


def request(get, path, params, token="", deadline=None):
    provider, base = ("discogs", DISCOGS) if token else ("itunes", ITUNES)
    lane = provider_gate.Lane(provider_gate.shared_gate(), provider)
    end = deadline or monotonic() + 4
    if not lane.acquire(max_wait=max(0, end - monotonic())) or monotonic() >= end:
        raise TimeoutError
    headers = {"Authorization": f"Discogs token={token}"} if token else {}
    response = get(base + path, params=params, headers=headers, timeout=max(.01, end - monotonic()))
    if lane.penalize_response(response):
        raise TimeoutError
    response.raise_for_status()
    return response.json()


def apple_metadata(row):
    name, title = row["artistName"], row["collectionName"]
    cover = select_apple_artwork([row], name, title) or {}
    return {"matched_artist": name, "matched_album": title, "year": year_of(row.get("releaseDate")),
            "artwork_url": cover.get("artwork_url"), "tracks": []}


class Catalog:
    """One album lookup. None means unavailable, an empty dict means a definitive miss."""

    def __init__(self, read, write, get, artist, album, *, token="", lookup=None, caps=None, count=None):
        self.read, self.write, self.get = read, write, get
        self.artist, self.album = artist, album
        self.token, self.lookup, self.caps, self.count = token, lookup, caps, count
        self.key = artist.casefold() + ":" + album.casefold()

    def enabled(self, provider):
        return (self.caps is None or provider in self.caps) and (provider != "discogs" or bool(self.token))

    def cached(self, provider):
        return self.read(f"catalog:{provider}:{self.key}", persistent_metadata.FOUND_TTL)

    def load(self, provider, tracks=True):
        # Coalesce simultaneous year, link and track requests without retaining failures.
        key = (self.read, self.key, provider, tracks if provider == "apple" else False)
        return _flights.get_or_load(key, lambda: Loaded(self._load(provider, tracks)))

    def _load(self, provider, tracks):
        from app.services.album_page_sources import mark_no_match, no_match_is_live

        cached = self.cached(provider)
        if cached and (not tracks or cached.get("tracks")):
            return cached
        if not self.enabled(provider):
            return None
        if no_match_is_live(self.read, provider, self.artist, self.album):
            return {}
        try:
            result = self.apple(tracks) if provider == "apple" else self.discogs()
        except Exception:
            return None
        if result and (result.get("tracks") or not (self.cached(provider) or {}).get("tracks")):
            self.write(f"catalog:{provider}:{self.key}", result)
        elif result == {}:
            mark_no_match(self.write, provider, self.artist, self.album)
        return result

    def matches(self, name, title):
        return album_links.matches(self.artist, self.album, name, title, self.lookup)

    def apple(self, tracks):
        from app.services.album_page_sources import apple_url_store_key

        end = monotonic() + 4
        key = apple_url_store_key(self.artist, self.album)
        ident = collection_id(self.read(key, persistent_metadata.LINKS_TTL))
        if not ident:
            rows = request(self.get, "search", {"term": f"{self.artist} {self.album}", "entity": "album",
                                                "limit": 10}, deadline=end)["results"]
            if not isinstance(rows, list):
                return None
            row = album_links.apple_collection(rows, self.artist, self.album, self.lookup, self.count)
            if not row:
                return row
            page = album_links.apple_page(row)
            ident = str(row.get("collectionId") or collection_id(page) or "")
            if page:
                self.write(key, page)
            if not tracks:
                return apple_metadata(row)
        if not ident.isdecimal():
            return None
        rows = request(self.get, "lookup", {"id": ident, "entity": "song" if tracks else "album",
                                            "limit": 200}, deadline=end)["results"]
        for row in rows:
            if (str(row.get("collectionId")) == ident and row.get("wrapperType") == "collection"
                    and self.matches(row.get("artistName"), row.get("collectionName"))):
                result = apple_metadata(row)
                if tracks:
                    result["tracks"] = apple_tracks(rows, ident, row.get("trackCount"))
                return result
        return None

    def discogs(self):
        end = monotonic() + 4

        def fetch(path, **params):
            return request(self.get, path, params, self.token, end)

        rows = fetch("database/search", artist=self.artist, release_title=self.album, type="release", per_page=25)["results"]
        matches = []
        for row in rows:
            name, _, title = row.get("title", "").partition(" - ")
            if self.matches(name, title) and album_links.discogs_url(row.get("id")):
                matches.append(row)
        if not matches:
            return {} if isinstance(rows, list) else None
        if len({r.get("master_id") or r["id"] for r in matches}) > 1:
            return None
        ident = matches[0]["id"]
        release = fetch(f"releases/{ident}")
        name = "".join(a["name"] for a in release["artists"])
        if not self.matches(name, release["title"]) or release["id"] != ident:
            return None
        master_id = release.get("master_id")
        master = fetch(f"masters/{int(master_id)}") if master_id else {}
        if master_id and (master.get("id") != master_id or not self.matches(
                "".join(a["name"] for a in master["artists"]), master["title"])):
            return None
        tracks = discogs_tracks(release.get("tracklist") or [])
        original = discogs_tracks(master.get("tracklist") or [])
        return {"matched_artist": name, "matched_album": release["title"], "artwork_url": None,
                "year": year_of(master.get("year")), "url": album_links.discogs_url(ident),
                "tracks": max((tracks, original), key=lambda rows: (bool(rows), track_score(rows, self.count)))}


def batch_apple(read, write, get, albums, lookup=None):
    """Warm up to 100 known collections. Album-only rows never satisfy a song lookup."""
    from app.services.album_page_sources import apple_url_store_key

    pending = {}
    for entry in albums:
        artist, title = entry["artist"], entry["name"]
        ident = collection_id(read(apple_url_store_key(artist, title), persistent_metadata.LINKS_TTL))
        if ident:
            catalog = Catalog(read, write, get, artist, title, lookup=lookup)
            if not catalog.cached("apple"):
                pending[ident] = catalog
    if not pending:
        return
    try:
        rows = request(get, "lookup", {"id": ",".join(pending), "entity": "album", "limit": 200})["results"]
        for row in rows:
            catalog = pending.get(str(row.get("collectionId")))
            if catalog and catalog.matches(row["artistName"], row["collectionName"]) and not catalog.cached("apple"):
                write("catalog:apple:" + catalog.key, apple_metadata(row))
    except Exception:
        return
