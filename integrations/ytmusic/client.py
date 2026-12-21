"""Public YouTube Music artist search and browse. No account or playback requests."""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone

import httpx

from app.services import persistent_metadata
from app.services.layered_cache import LayeredCache, Loaded
from discovery.search.multilingual_norm import lookup_keys
from integrations.provider_gate import Lane, shared_gate

_BASE = "https://music.youtube.com/youtubei/v1/"
_ARTISTS = "EgWKAQIgAWoKEAkQBRAKEAMQBA%3D%3D"
_CACHE = LayeredCache("ytmusic", wait_seconds=4)
_POSITIVE = 30 * 86400
_NEGATIVE = 3600
_NOISE = re.compile(r"\b(karaoke|tribute|sped[ -]?up|covers?|various artists|remix(?:es)?)\b", re.I)
_VARIANT = re.compile(r"\s*(?:[-–(\[]\s*)(?:\d{4} )?(?:live|remaster(?:ed)?)\b.*$", re.I)


def _text(field):
    return "".join(run.get("text", "") for run in field.get("runs", [])).strip()


def _name(field):
    return re.sub(r"\s+- Topic$", "", _text(field), flags=re.I).strip()


def _columns(item):
    return [col["musicResponsiveListItemFlexColumnRenderer"]["text"] for col in item["flexColumns"]]


def _channel(item):
    endpoint = item.get("navigationEndpoint", {}).get("browseEndpoint", {})
    config = endpoint.get("browseEndpointContextSupportedConfigs", {}).get("browseEndpointContextMusicConfig", {})
    channel = endpoint.get("browseId", "")
    if config.get("pageType") == "MUSIC_PAGE_TYPE_ARTIST" and re.fullmatch(r"UC[a-zA-Z0-9_-]{22}", channel):
        return channel
    return None


def _audience(text):
    match = re.search(r"([\d,.]+)\s*([KMB]?)\s+(?:monthly audience|monthly listeners|subscribers?)", text, re.I)
    if not match:
        return 0
    return float(match[1].replace(",", "")) * 1000 ** ("", "K", "M", "B").index(match[2].upper())


def _shelves(body, renderer):
    tab = body["contents"][renderer]["tabs"][0]["tabRenderer"]
    return tab["content"]["sectionListRenderer"]["contents"]


def _select(body, identity, target):
    matches = {}
    answered = False
    for section in _shelves(body, "tabbedSearchResultsRenderer"):
        if "musicMessageRenderer" in section:
            answered |= _text(section["musicMessageRenderer"].get("text", {})).startswith("No results")
        shelf = section.get("musicShelfRenderer", {})
        if _text(shelf.get("title", {})) != "Artists":
            continue
        answered |= not shelf["contents"]
        for row in shelf["contents"]:
            item = row.get("musicResponsiveListItemRenderer", {})
            channel = _channel(item)
            if item.get("navigationEndpoint", {}).get("browseEndpoint"):
                answered = True
            if channel:
                columns = _columns(item)
                name = _name(columns[0])
                if identity(name) == target and not _NOISE.search(name):
                    matches[channel] = _audience(" ".join(map(_text, columns[1:])))
    if not answered:
        raise ValueError("unrecognized search response")
    best = max(matches.values(), default=0)
    winners = [channel for channel, count in matches.items() if count == best and count > 0]
    return winners[0] if len(winners) == 1 else None


def _duration(text):
    if not re.fullmatch(r"(?:\d+:)?\d+:[0-5]\d", text):
        return 0
    seconds = 0
    for part in text.split(":"):
        seconds = 60 * seconds + int(part)
    return seconds


def _song(item, channel):
    columns = _columns(item)
    title = _text(columns[0])
    watch = columns[0]["runs"][0].get("navigationEndpoint", {}).get("watchEndpoint", {})
    config = watch.get("watchEndpointMusicSupportedConfigs", {}).get("watchEndpointMusicConfig", {})
    if not title or not watch.get("videoId") or config.get("musicVideoType") != "MUSIC_VIDEO_TYPE_ATV":
        return None
    runs = [run for col in columns[1:] for run in col.get("runs", [])]
    if not any(_channel(run) == channel for run in runs):
        return None
    album = next((r["text"] for r in runs if r.get("navigationEndpoint", {}).get(
        "browseEndpoint", {}).get("browseId", "").startswith("MPRE")), None)
    fixed = [col["musicResponsiveListItemFixedColumnRenderer"]["text"] for col in item.get("fixedColumns", [])]
    duration = max((_duration(_text(col)) for col in fixed + columns[1:]), default=0)
    return {"name": title, "album": album, "id": watch["videoId"], "duration": duration}


def _browse(body, identity, target, channel):
    header = body["header"]["musicImmersiveHeaderRenderer"]
    name = _name(header["title"])
    if identity(name) != target or _NOISE.search(name):
        return {}
    images = body.get("microformat", {}).get("microformatDataRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
    images = images or header.get("thumbnail", {}).get("musicThumbnailRenderer", {}).get("thumbnail", {}).get("thumbnails", [])
    photo = next((i["url"] for i in reversed(images) if re.fullmatch(
        r"https://(?:[\w-]+\.)*(?:googleusercontent\.com|ggpht\.com|ytimg\.com)/\S+", i.get("url", ""))), None)
    related, songs = [], []
    seen = {target}
    for section in _shelves(body, "singleColumnBrowseResultsRenderer"):
        shelf = section.get("musicCarouselShelfRenderer", {})
        label = shelf.get("header", {}).get("musicCarouselShelfBasicHeaderRenderer", {}).get("title", {})
        if _text(label) in ("Fans might also like", "Similar artists"):
            for row in shelf["contents"]:
                item = row.get("musicTwoRowItemRenderer", {})
                artist = _name(item.get("title", {}))
                key = identity(artist)
                other = _channel(item)
                if other and other != channel and key and key not in seen and not _NOISE.search(artist):
                    related.append({"name": artist})
                    seen.add(key)
        shelf = section.get("musicShelfRenderer", {})
        if _text(shelf.get("title", {})) in ("Songs", "Top songs"):
            for row in shelf["contents"][:10]:
                if "musicResponsiveListItemRenderer" in row:
                    song = _song(row["musicResponsiveListItemRenderer"], channel)
                    if song:
                        songs.append(song)
    if not (related or songs or photo):
        return {}
    return {"channel": channel, "name": name, "related": related, "top": songs,
            "photo": photo, "bio": _text(header.get("description", {}))[:1000]}


class ArtistClient:
    """Share one atomic artist snapshot across sections, with a lazy batch for missing lengths."""

    def __init__(self, post=None, *, read=None, write=None, lane=None, cache=None):
        self.post = post or httpx.post
        self.read = read or persistent_metadata.read
        self.write = write or persistent_metadata.write
        self.lane = lane
        self.cache = _CACHE if cache is None else cache

    def _request(self, endpoint, remaining, **params):
        lane = self.lane or Lane(shared_gate(), "ytmusic")
        if remaining() <= 0 or not lane.acquire(max_wait=remaining()) or remaining() <= 0:
            raise TimeoutError
        client = {"clientName": "WEB_REMIX", "clientVersion": datetime.now(timezone.utc).strftime("1.%Y%m%d.01.00"),
                  "hl": "en", "gl": "US"}
        response = self.post(_BASE + endpoint, json={"context": {"client": client}, **params},
                             headers={"Origin": "https://music.youtube.com", "User-Agent": "Mozilla/5.0"},
                             timeout=max(.01, remaining()))
        if lane.penalize_response(response) or response.status_code != 200:
            raise ValueError("provider unavailable")
        return response.json()

    def _cached(self, key, fetch):
        def load():
            try:
                row = self.read(key, _POSITIVE)
            except Exception:
                row = None
            if isinstance(row, dict) and row.get("expires", 0) > time.time():
                return Loaded(row["value"], row["expires"] - time.time())
            value = fetch()
            ttl = _POSITIVE if value else _NEGATIVE
            try:
                self.write(key, {"value": value, "expires": time.time() + ttl})
            except Exception:
                pass
            return Loaded(value, ttl)

        try:
            return self.cache.get_or_load(key, load)
        except (httpx.HTTPError, TimeoutError, KeyError, IndexError, ValueError, TypeError, AttributeError):
            return None

    def artist(self, name, *, lookup=None, remaining=lambda: 4):
        """None means retryable failure, {} means no confident match."""
        def identity(text):
            key = lookup_keys(text).norm_key
            ids = lookup.aliases.get(key, ()) if lookup else ()
            if len(ids) > 1:
                return None
            return "owned:" + next(iter(ids)) if ids else key

        target = identity(name)
        if not target or _NOISE.search(name):
            return {}
        deadline = time.monotonic() + 4

        def budget():
            return min(remaining(), deadline - time.monotonic())

        def fetch():
            results = self._request("search", budget, query=name, params=_ARTISTS)
            channel = _select(results, identity, target)
            if not channel:
                return {}
            return _browse(self._request("browse", budget, browseId=channel), identity, target, channel)

        return self._cached("ytm:artist:" + target, fetch)

    def tracks(self, artist, remaining):
        """Fetch only missing lengths, in one batch, and retain browse order."""
        songs = artist.get("top", [])
        missing = [row["id"] for row in songs if not row["duration"]]

        def lengths():
            queue = self._request("music/get_queue", remaining, videoIds=missing)
            videos = [row["content"]["playlistPanelVideoRenderer"] for row in queue["queueDatas"]]
            return {v["videoId"]: _duration(_text(v.get("lengthText", {}))) for v in videos
                    if v.get("videoId") in missing}

        durations = self._cached("ytm:length:" + ",".join(missing), lengths) if missing else {}
        seen, result = set(), []
        for song in songs:
            duration = song["duration"] or (durations or {}).get(song["id"], 0)
            key = lookup_keys(_VARIANT.sub("", song["name"])).norm_key
            if not duration or not key or key in seen:
                continue
            if duration > 900 and not re.search(r"\b(classical|tarab|symphony|concerto|طرب)\b",
                                                song["name"] + " " + (song["album"] or ""), re.I):
                continue
            seen.add(key)
            result.append({"name": song["name"], "album": song["album"], "recording_mbid": None, "listen_count": None})
        return result if result or durations is not None else None
