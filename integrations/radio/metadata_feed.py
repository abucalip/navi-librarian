"""External live track metadata feeds for web radio stations.

Auto-detects popular broadcasters (Radio France / FIP, Radio Paradise, KEXP, SomaFM, NTS, and
generic Icecast / SHOUTcast status endpoints) from a station's stream URL, discovers live JSON or
RSS/Atom feeds from station homepages and user-supplied metadata URLs, and polls active stations
with smart intervals, conditional requests, and exponential backoff.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import threading
import time
from typing import Callable
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

import httpx

from integrations.radio import feed_discovery
from integrations.radio.icy import normalize_metadata_text, split_artist_title
from integrations.radio.safe_fetch import (
    FetchFailed,
    MAX_REDIRECTS,
    PAGE_MAX_BYTES,
    REDIRECT_STATUSES,
    TIMEOUT,
    USER_AGENT,
    UnsafeURL,
    check_url,
)

ACTIVE_WINDOW_SECONDS = 30.0
DEFAULT_POLL_SECONDS = 20.0
MIN_POLL_SECONDS = 10.0
MAX_POLL_SECONDS = 60.0
END_TIME_BUFFER_SECONDS = 2.0
BACKOFF_SCHEDULE = (30.0, 60.0, 120.0, 300.0)
MAX_DISCOVERY_PROBES = 6
MAX_SUBPAGE_HOPS = 2
MAX_SCRIPT_PROBES = 2

_UNSAFE_XML_PATTERN = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

# Longest-prefix order so sub-channels (e.g. fiprock) match before fip.
_RADIO_FRANCE_MOUNTS: tuple[tuple[str, str], ...] = (
    ("fipsacrefrancais", "96"),
    ("fipnouveautes", "70"),
    ("franceinter", "1"),
    ("francemusique", "4"),
    ("fipelectro", "74"),
    ("fiphiphop", "95"),
    ("fipgroove", "66"),
    ("fipreggae", "71"),
    ("fipmetal", "77"),
    ("fipworld", "69"),
    ("fiprock", "64"),
    ("fipjazz", "65"),
    ("fippop", "78"),
    ("mouv", "6"),
    ("fip", "7"),
)

_RADIO_FRANCE_WEB_PATHS: tuple[tuple[str, str], ...] = (
    ("/fip/radio-sacre-francais", "96"),
    ("/fip/radio-nouveautes", "70"),
    ("/fip/radio-hip-hop", "95"),
    ("/fip/radio-electro", "74"),
    ("/fip/radio-groove", "66"),
    ("/fip/radio-reggae", "71"),
    ("/fip/radio-metal", "77"),
    ("/fip/radio-monde", "69"),
    ("/fip/radio-rock", "64"),
    ("/fip/radio-jazz", "65"),
    ("/fip/radio-pop", "78"),
    ("/franceinter", "1"),
    ("/francemusique", "4"),
    ("/mouv", "6"),
    ("/fip", "7"),
)

_RADIO_PARADISE_CHANNELS: tuple[tuple[str, str], ...] = (
    ("mellow", "1"),
    ("rock", "2"),
    ("eclectic", "3"),
    ("world", "3"),
    ("global", "3"),
)


@dataclass(frozen=True)
class LiveTrack:
    """One resolved live track or show entry from an external metadata feed."""

    artist: str | None
    title: str
    album: str | None = None
    cover_url: str | None = None
    next_refresh_seconds: float | None = None
    source: str = "auto"

    def __post_init__(self) -> None:
        if self.artist is not None:
            object.__setattr__(self, "artist", normalize_metadata_text(self.artist))
        object.__setattr__(self, "title", normalize_metadata_text(self.title) or self.title)
        if self.album is not None:
            object.__setattr__(self, "album", normalize_metadata_text(self.album))

    @property
    def raw_title(self) -> str:
        if self.artist:
            return f"{self.artist} - {self.title}"
        return self.title


@dataclass(frozen=True)
class FeedSpec:
    """How to fetch and parse live metadata for a station."""

    kind: str
    url: str
    source: str = "auto"
    channel: str | None = None
    fallback_urls: tuple[str, ...] = ()
    discovery_url: str | None = None
    channel_hints: tuple[str, ...] = ()


@dataclass(frozen=True)
class _FetchResult:
    body: bytes
    media_type: str
    final_url: str
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False


def _clean_text(value: object) -> str | None:
    if isinstance(value, str):
        text = " ".join(value.split()).strip()
        return text or None
    return None


def _clean_http_url(value: object) -> str | None:
    text = _clean_text(value)
    if not text:
        return None
    parts = urlsplit(text)
    if parts.scheme in ("http", "https") and parts.hostname:
        return text
    return None


def _normalize_mount(path: str) -> str:
    segment = path.lstrip("/").split("/", 1)[0].lower()
    segment = segment.split(".", 1)[0]
    segment = re.sub(r"-(?:lofi|midfi|hifi|aac|mp3|ogg|flac).*$", "", segment)
    return re.sub(r"[^a-z0-9]", "", segment)


def _ella_feed(host: str, path: str, source: str) -> FeedSpec | None:
    """Map Ella's player and stream mounts to the AzuraCast feeds used by its player."""
    if host in ("ella-radio.de", "www.ella-radio.de"):
        match = re.fullmatch(r"/streams/([a-z0-9-]+)/?", path)
    elif host in ("stream.ella-radio.de", "ella.stream44.radiohost.de"):
        match = re.fullmatch(r"/ella-([a-z0-9-]+)(?:[/_]mp3-\d+)?/?", path)
    else:
        return None
    if not match or match[1] == "livestream":
        return None
    slug = match[1]
    server = "extraradio" if slug in ("berlin-jazz", "live-jazz") else "jazz"
    channel = {
        "berlin-jazz": "11", "live-jazz": "12", "christmas-jazz": "christmas",
        "dave-koz": "dave_koz__friends", "straight-ahead": "straight-ahead",
        "swing-big-band": "swing__big_band",
    }.get(slug, slug.replace("-", "_"))
    return FeedSpec(
        kind="generic_json",
        url=f"https://{server}.streams.radio-app.eu/api/nowplaying/{channel}",
        source=source,
    )


def detect_from_stream_url(
    stream_url: str,
    *,
    homepage_url: str | None = None,
    station_name: str | None = None,
) -> FeedSpec | None:
    """Auto-detect a live metadata feed from a station's stream URL (and optional homepage)."""
    parts = urlsplit((stream_url or "").strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    path = parts.path or "/"

    if ella := _ella_feed(host, path.lower(), "auto"):
        return ella

    # Radio France / FIP
    if host in ("icecast.radiofrance.fr", "stream.radiofrance.fr"):
        mount = _normalize_mount(path)
        for prefix, station_id in _RADIO_FRANCE_MOUNTS:
            if mount.startswith(prefix):
                return FeedSpec(
                    kind="radio_france",
                    url=f"https://api.radiofrance.fr/livemeta/pull/{station_id}",
                    source="auto",
                    channel=station_id,
                )

    # Radio Paradise
    if host == "stream.radioparadise.com" or host.endswith(".radioparadise.com"):
        segment = path.lstrip("/").split("/", 1)[0].lower()
        chan = "0"
        for prefix, channel_id in _RADIO_PARADISE_CHANNELS:
            if segment.startswith(prefix):
                chan = channel_id
                break
        return FeedSpec(
            kind="radio_paradise",
            url=f"https://api.radioparadise.com/api/now_playing?chan={chan}",
            source="auto",
            channel=chan,
        )

    # KEXP
    if host.startswith("kexp") and host.endswith(".streamguys1.com"):
        return FeedSpec(
            kind="kexp",
            url="https://api.kexp.org/v2/plays/?limit=1",
            source="auto",
        )

    # SomaFM
    if re.fullmatch(r"ice\d*\.somafm\.com", host):
        segment = path.lstrip("/").split("/", 1)[0].lower()
        segment = re.sub(r"\.[a-z0-9]+$", "", segment)
        channel = re.sub(r"-\d+-(?:mp3|aac|aacp|ogg)$", "", segment)
        if channel:
            return FeedSpec(
                kind="somafm",
                url=f"https://somafm.com/songs/{channel}.json",
                source="auto",
                channel=channel,
            )

    # NTS Radio
    if host == "stream-relay-geo.ntslive.net":
        clean_path = path.rstrip("/")
        if clean_path == "/stream":
            return FeedSpec(
                kind="nts",
                url="https://www.nts.live/api/v2/live",
                source="auto",
                channel="0",
            )
        if clean_path == "/stream2":
            return FeedSpec(
                kind="nts",
                url="https://www.nts.live/api/v2/live",
                source="auto",
                channel="1",
            )

    # Generic Icecast / SHOUTcast fallback (with optional homepage discovery)
    origin = f"{parts.scheme}://{parts.netloc}"
    cleaned_homepage = _clean_http_url(homepage_url)
    hints = (
        feed_discovery.extract_channel_hints(
            cleaned_homepage,
            stream_url=stream_url,
            station_name=station_name,
        )
        if cleaned_homepage
        else ()
    )
    return FeedSpec(
        kind="icecast_shoutcast",
        url=f"{origin}/status-json.xsl",
        source="auto",
        channel=path if path != "/" else None,
        fallback_urls=(f"{origin}/stats?json=1",),
        discovery_url=cleaned_homepage,
        channel_hints=hints,
    )


def resolve_custom_metadata_url(
    metadata_url: str,
    *,
    stream_url: str | None = None,
    station_name: str | None = None,
) -> FeedSpec:
    """Validate and classify a user-supplied metadata URL."""
    url = (metadata_url or "").strip()
    check_url(url)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/").lower()

    if host in ("www.radiofrance.fr", "radiofrance.fr"):
        for prefix, station_id in _RADIO_FRANCE_WEB_PATHS:
            if path == prefix or path.startswith(prefix + "/"):
                return FeedSpec(
                    kind="radio_france",
                    url=f"https://api.radiofrance.fr/livemeta/pull/{station_id}",
                    source="custom",
                    channel=station_id,
                )

    if ella := _ella_feed(host, path, "custom"):
        return ella

    if host in ("www.radioparadise.com", "radioparadise.com"):
        segments = [seg for seg in path.split("/") if seg]
        chan = "0"
        for seg in segments:
            for prefix, channel_id in _RADIO_PARADISE_CHANNELS:
                if seg.startswith(prefix):
                    chan = channel_id
                    break
        return FeedSpec(
            kind="radio_paradise",
            url=f"https://api.radioparadise.com/api/now_playing?chan={chan}",
            source="custom",
            channel=chan,
        )

    if path.endswith("status-json.xsl") or (path.endswith("/stats") and "json=1" in parts.query.lower()):
        mount = urlsplit(stream_url or "").path.rstrip("/") or None
        return FeedSpec(kind="icecast_shoutcast", url=url, source="custom", channel=mount)

    if path.endswith((".xml", ".rss", ".atom")):
        return FeedSpec(kind="rss_atom", url=url, source="custom")

    return FeedSpec(
        kind="auto_url",
        url=url,
        source="custom",
        channel=feed_discovery.extract_query_channel(url),
        channel_hints=feed_discovery.extract_channel_hints(url, stream_url=stream_url, station_name=station_name),
    )


def _extract_radio_france_line(value: object) -> str | None:
    if isinstance(value, dict):
        return _clean_text(value.get("title"))
    return _clean_text(value)


def _radio_france_cover_url(now: dict) -> str | None:
    visuals = now.get("visuals")
    if isinstance(visuals, dict):
        card = visuals.get("card")
        if isinstance(card, dict):
            url = _clean_http_url(card.get("src"))
            if url:
                return url
    cover = _clean_text(now.get("cover"))
    if not cover:
        return None
    direct = _clean_http_url(cover)
    if direct:
        return direct
    if re.fullmatch(r"[0-9a-fA-F-]{8,64}", cover):
        return f"https://www.radiofrance.fr/pikapi/images/{cover}/400x400"
    return None


def parse_radio_france(
    data: bytes,
    *,
    source: str = "auto",
    wall_clock: Callable[[], float] = time.time,
) -> LiveTrack | None:
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        return None
    steps = payload.get("steps")
    levels = payload.get("levels")
    if isinstance(steps, dict) and isinstance(levels, list) and levels:
        level = levels[-1] if isinstance(levels[-1], dict) else None
        items = level.get("items") if level else None
        pos = level.get("position") if level else None
        if isinstance(items, list) and isinstance(pos, int) and 0 <= pos < len(items):
            step = steps.get(items[pos])
            if isinstance(step, dict):
                title = _clean_text(step.get("title"))
                if not title:
                    return None
                artist = _clean_text(step.get("authors")) or _clean_text(step.get("performers"))
                album = _clean_text(step.get("titreAlbum"))
                cover = _clean_http_url(step.get("visual")) or _radio_france_cover_url({"cover": step.get("coverUuid")})
                next_refresh: float | None = None
                end_time = step.get("end")
                if isinstance(end_time, (int, float)) and end_time > 0:
                    next_refresh = max(0.0, float(end_time) - wall_clock())
                return LiveTrack(
                    artist=artist,
                    title=title,
                    album=album,
                    cover_url=cover,
                    next_refresh_seconds=next_refresh,
                    source=source,
                )
    now = payload.get("now")
    if not isinstance(now, dict):
        return None
    title = _extract_radio_france_line(now.get("firstLine"))
    artist = _extract_radio_france_line(now.get("secondLine"))
    if not title:
        return None
    next_refresh: float | None = None
    end_time = now.get("endTime")
    if isinstance(end_time, (int, float)) and end_time > 0:
        next_refresh = max(0.0, float(end_time) - wall_clock())
    return LiveTrack(
        artist=artist,
        title=title,
        cover_url=_radio_france_cover_url(now),
        next_refresh_seconds=next_refresh,
        source=source,
    )


def parse_radio_paradise(data: bytes, *, source: str = "auto") -> LiveTrack | None:
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        return None
    title = _clean_text(payload.get("title"))
    if not title:
        return None
    artist = _clean_text(payload.get("artist"))
    album = _clean_text(payload.get("album"))
    cover = _clean_http_url(payload.get("cover"))
    next_refresh: float | None = None
    remaining = payload.get("time")
    if isinstance(remaining, (int, float)) and remaining >= 0:
        next_refresh = float(remaining)
    return LiveTrack(
        artist=artist,
        title=title,
        album=album,
        cover_url=cover,
        next_refresh_seconds=next_refresh,
        source=source,
    )


def parse_kexp(data: bytes, *, source: str = "auto") -> LiveTrack | None:
    payload = json.loads(data.decode("utf-8"))
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results:
        return None
    play = results[0]
    if not isinstance(play, dict) or play.get("play_type") != "trackplay":
        return None
    title = _clean_text(play.get("song"))
    if not title:
        return None
    artist = _clean_text(play.get("artist"))
    album = _clean_text(play.get("album"))
    cover = _clean_http_url(play.get("image_uri")) or _clean_http_url(play.get("thumbnail_uri"))
    return LiveTrack(
        artist=artist,
        title=title,
        album=album,
        cover_url=cover,
        source=source,
    )


def parse_somafm(data: bytes, *, source: str = "auto") -> LiveTrack | None:
    payload = json.loads(data.decode("utf-8"))
    songs = payload.get("songs") if isinstance(payload, dict) else None
    if not isinstance(songs, list) or not songs:
        return None
    song = songs[0]
    if not isinstance(song, dict):
        return None
    title = _clean_text(song.get("title"))
    if not title:
        return None
    return LiveTrack(
        artist=_clean_text(song.get("artist")),
        title=title,
        album=_clean_text(song.get("album")),
        cover_url=None,
        source=source,
    )


def parse_nts(data: bytes, *, channel: str | None = "0", source: str = "auto") -> LiveTrack | None:
    payload = json.loads(data.decode("utf-8"))
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return None
    index = 1 if channel == "1" else 0
    if index >= len(results) or not isinstance(results[index], dict):
        return None
    now = results[index].get("now")
    if not isinstance(now, dict):
        return None
    raw = _clean_text(now.get("broadcast_title"))
    if not raw:
        return None
    artist, title = split_artist_title(raw)
    cover: str | None = None
    embeds = now.get("embeds")
    if isinstance(embeds, dict):
        details = embeds.get("details")
        if isinstance(details, dict):
            media = details.get("media")
            if isinstance(media, dict):
                cover = _clean_http_url(media.get("picture_large"))
    if not cover:
        media = now.get("media")
        if isinstance(media, dict):
            cover = _clean_http_url(media.get("picture_large"))
    return LiveTrack(artist=artist, title=title, cover_url=cover, source=source)


def _pick_icecast_source(sources: object, mount: str | None) -> dict | None:
    if isinstance(sources, dict):
        return sources
    if not isinstance(sources, list):
        return None
    dicts = [item for item in sources if isinstance(item, dict)]
    if mount:
        for item in dicts:
            listenurl = _clean_text(item.get("listenurl")) or ""
            if urlsplit(listenurl).path.rstrip("/") == mount.rstrip("/"):
                return item
        if len(dicts) > 1:
            return None
    for item in dicts:
        if _clean_text(item.get("title")) or _clean_text(item.get("yp_currently_playing")):
            return item
    return dicts[0] if dicts else None


def parse_icecast_shoutcast(
    data: bytes,
    *,
    mount: str | None = None,
    source: str = "auto",
) -> LiveTrack | None:
    payload = json.loads(data.decode("utf-8"))
    if not isinstance(payload, dict):
        return None
    raw: str | None = None
    icestats = payload.get("icestats")
    if isinstance(icestats, dict):
        selected = _pick_icecast_source(icestats.get("source"), mount)
        if selected:
            raw = _clean_text(selected.get("title")) or _clean_text(selected.get("yp_currently_playing"))
    elif "songtitle" in payload:
        raw = _clean_text(payload.get("songtitle"))
    if not raw:
        return None
    artist, title = split_artist_title(raw)
    return LiveTrack(artist=artist, title=title, cover_url=None, source=source)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _extract_feed_cover(entry: ET.Element) -> str | None:
    for child in entry:
        name = _local_tag(child.tag)
        if name == "thumbnail":
            url = _clean_http_url(child.attrib.get("url"))
            if url:
                return url
        elif name == "image":
            url = _clean_http_url(child.attrib.get("href"))
            if url:
                return url
        elif name == "enclosure":
            media_type = (child.attrib.get("type") or "").lower()
            if media_type.startswith("image/"):
                url = _clean_http_url(child.attrib.get("url"))
                if url:
                    return url
    return None


def parse_rss_atom(
    data: bytes,
    *,
    source: str = "custom",
    require_artist: bool = False,
) -> LiveTrack | None:
    """Safely parse RSS 2.0 or Atom XML without DTD or entity expansion."""
    if _UNSAFE_XML_PATTERN.search(data):
        raise ValueError("XML with DOCTYPE or ENTITY declarations is not allowed")
    root = ET.fromstring(data)
    root_name = _local_tag(root.tag)
    entry: ET.Element | None = None
    if root_name == "rss":
        for child in root:
            if _local_tag(child.tag) == "channel":
                for item in child:
                    if _local_tag(item.tag) == "item":
                        entry = item
                        break
                break
    elif root_name == "feed":
        for child in root:
            if _local_tag(child.tag) == "entry":
                entry = child
                break
    if entry is None:
        return None

    raw_title: str | None = None
    for child in entry:
        if _local_tag(child.tag) == "title":
            raw_title = _clean_text(child.text)
            break
    if not raw_title:
        return None
    artist, title = split_artist_title(raw_title)
    if require_artist and not artist:
        return None
    return LiveTrack(
        artist=artist,
        title=title,
        cover_url=_extract_feed_cover(entry),
        source=source,
    )


def _live_track_from_dict(entry: dict | None, *, source: str) -> LiveTrack | None:
    if entry is None:
        return None
    return LiveTrack(
        artist=entry.get("artist"),
        title=entry["title"],
        album=entry.get("album"),
        cover_url=entry.get("cover_url"),
        next_refresh_seconds=entry.get("next_refresh_seconds"),
        source=source,
    )


def parse_generic_json(
    data: bytes,
    *,
    channel: str | None = None,
    channel_hints: tuple[str, ...] = (),
    source: str = "custom",
    wall_clock: Callable[[], float] = time.time,
    base_url: str | None = None,
) -> LiveTrack | None:
    """Parse an arbitrary JSON now-playing payload (Icecast/SHOUTcast, AzuraCast, custom APIs)."""
    ice = parse_icecast_shoutcast(data, mount=channel if (channel or "").startswith("/") else None, source=source)
    if ice is not None:
        return ice
    entry = feed_discovery.parse_generic_json(
        data,
        channel=channel,
        channel_hints=channel_hints,
        wall_clock=wall_clock,
        base_url=base_url,
    )
    return _live_track_from_dict(entry, source=source)


def parse_feed_payload(
    spec: FeedSpec,
    data: bytes,
    *,
    wall_clock: Callable[[], float] = time.time,
) -> LiveTrack | None:
    """Dispatch raw response bytes to the appropriate parser for ``spec``."""
    if spec.kind == "radio_france":
        return parse_radio_france(data, source=spec.source, wall_clock=wall_clock)
    if spec.kind == "radio_paradise":
        return parse_radio_paradise(data, source=spec.source)
    if spec.kind == "kexp":
        return parse_kexp(data, source=spec.source)
    if spec.kind == "somafm":
        return parse_somafm(data, source=spec.source)
    if spec.kind == "nts":
        return parse_nts(data, channel=spec.channel, source=spec.source)
    if spec.kind == "icecast_shoutcast":
        return parse_icecast_shoutcast(data, mount=spec.channel, source=spec.source)
    if spec.kind == "rss_atom":
        return parse_rss_atom(data, source=spec.source)
    if spec.kind == "generic_json":
        return parse_generic_json(
            data,
            channel=spec.channel,
            channel_hints=spec.channel_hints,
            source=spec.source,
            wall_clock=wall_clock,
            base_url=spec.url,
        )
    if spec.kind == "html_jsonld":
        html_text = data.decode("utf-8", errors="replace")
        return _live_track_from_dict(
            feed_discovery.parse_html_jsonld(html_text, base_url=spec.url),
            source=spec.source,
        )
    if spec.kind == "html_now_playing":
        html_text = data.decode("utf-8", errors="replace")
        return _live_track_from_dict(
            feed_discovery.parse_html_now_playing(html_text, base_url=spec.url),
            source=spec.source,
        )
    raise ValueError(f"unsupported feed kind: {spec.kind}")


def fetch_feed(
    url: str,
    *,
    client: httpx.Client | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    max_bytes: int = PAGE_MAX_BYTES,
    allow_truncate: bool = False,
    accept: str | None = None,
) -> _FetchResult:
    """Fetch a metadata feed URL with SSRF checks on every redirect and conditional headers."""
    own_client = client is None
    if own_client:
        client = httpx.Client(timeout=TIMEOUT, follow_redirects=False, trust_env=False)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept or "application/json, application/rss+xml, application/atom+xml, application/xml, text/xml, */*;q=0.1",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    current = url
    try:
        for _ in range(MAX_REDIRECTS + 1):
            check_url(current)
            try:
                with client.stream("GET", current, headers=headers) as response:
                    if response.status_code in REDIRECT_STATUSES and response.headers.get("location"):
                        current = urljoin(current, response.headers["location"])
                        continue
                    if response.status_code == 304:
                        return _FetchResult(
                            body=b"",
                            media_type="",
                            final_url=current,
                            etag=response.headers.get("etag") or etag,
                            last_modified=response.headers.get("last-modified") or last_modified,
                            not_modified=True,
                        )
                    if response.status_code != 200:
                        raise FetchFailed(f"status {response.status_code}")
                    media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    declared = response.headers.get("content-length")
                    if not allow_truncate and declared and declared.isdigit() and int(declared) > max_bytes:
                        raise FetchFailed("too large")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            if allow_truncate:
                                del body[max_bytes:]
                                break
                            raise FetchFailed("too large")
                    return _FetchResult(
                        body=bytes(body),
                        media_type=media_type,
                        final_url=current,
                        etag=response.headers.get("etag"),
                        last_modified=response.headers.get("last-modified"),
                        not_modified=False,
                    )
            except httpx.HTTPError as exc:
                raise FetchFailed("request failed") from exc
        raise FetchFailed("too many redirects")
    finally:
        if own_client:
            client.close()


@dataclass
class _StationPollState:
    last_active: float = 0.0
    next_poll_at: float = 0.0
    failures: int = 0
    etag: str | None = None
    last_modified: str | None = None
    track: LiveTrack | None = None
    active_url: str | None = None
    resolved_kind: str | None = None
    probe_failed: bool = False
    in_flight: bool = False


class MetadataFeedPoller:
    """Active-only smart poller for external radio metadata feeds."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        client: httpx.Client | None = None,
        active_window: float = ACTIVE_WINDOW_SECONDS,
    ):
        self.clock = clock
        self.wall_clock = wall_clock
        self._client = client
        self.active_window = active_window
        self._lock = threading.Lock()
        self._states: dict[str, _StationPollState] = {}

    def touch(self, station_id: str) -> None:
        """Mark ``station_id`` as actively listened to or recently queried."""
        with self._lock:
            state = self._states.setdefault(station_id, _StationPollState())
            state.last_active = self.clock()

    def is_active(self, station_id: str) -> bool:
        with self._lock:
            state = self._states.get(station_id)
            if state is None or state.last_active <= 0.0:
                return False
            return (self.clock() - state.last_active) <= self.active_window

    def is_due(self, station_id: str, spec: FeedSpec) -> bool:
        """True when ``station_id`` is active and ready for a network poll."""
        now = self.clock()
        with self._lock:
            state = self._states.get(station_id)
            if state is None or state.last_active <= 0.0 or (now - state.last_active) > self.active_window:
                return False
            if state.in_flight:
                return False
            if state.probe_failed and spec.kind == "icecast_shoutcast" and spec.source == "auto":
                return False
            return now >= state.next_poll_at

    def cached(self, station_id: str) -> LiveTrack | None:
        with self._lock:
            state = self._states.get(station_id)
            return state.track if state else None

    def clear(self, station_id: str) -> None:
        with self._lock:
            self._states.pop(station_id, None)

    def poll_if_due(
        self,
        station_id: str,
        spec: FeedSpec,
        *,
        store=None,
    ) -> LiveTrack | None:
        """Poll ``spec`` for ``station_id`` only when active and due; returns latest known track."""
        now = self.clock()
        with self._lock:
            state = self._states.get(station_id)
            if state is None or state.last_active <= 0.0 or (now - state.last_active) > self.active_window:
                return state.track if state else None
            if state.in_flight:
                return state.track
            if state.probe_failed and spec.kind == "icecast_shoutcast" and spec.source == "auto":
                return state.track
            if now < state.next_poll_at:
                return state.track
            state.in_flight = True
            etag = state.etag
            last_modified = state.last_modified
            active_url = state.active_url
            resolved_kind = state.resolved_kind
            candidate_urls = (active_url,) if active_url else (spec.url, *spec.fallback_urls)

        try:
            loaded_from_store = False
            # Fixed broadcaster endpoints supersede discoveries saved by older versions.
            if active_url is None and store is not None and spec.kind in ("auto_url", "icecast_shoutcast"):
                saved = store.get_discovered_feed(station_id)
                if saved and saved.get("active_url") and saved.get("resolved_kind"):
                    active_url = saved["active_url"]
                    resolved_kind = saved["resolved_kind"]
                    candidate_urls = (active_url,)
                    loaded_from_store = True
            return self._execute_poll(
                station_id,
                spec,
                etag=etag,
                last_modified=last_modified,
                active_url=active_url,
                resolved_kind=resolved_kind,
                candidate_urls=candidate_urls,
                store=store,
                loaded_from_store=loaded_from_store,
            )
        finally:
            with self._lock:
                state = self._states.get(station_id)
                if state is not None:
                    state.in_flight = False

    def _invalidate_discovered(self, station_id: str, spec: FeedSpec, store) -> None:
        if spec.kind not in ("auto_url", "icecast_shoutcast"):
            return
        with self._lock:
            state = self._states.get(station_id)
            if state is not None:
                state.active_url = None
                state.resolved_kind = None
                state.etag = None
                state.last_modified = None
        if store is not None:
            store.delete_discovered_feed(station_id)

    def _execute_poll(
        self,
        station_id: str,
        spec: FeedSpec,
        *,
        etag: str | None,
        last_modified: str | None,
        active_url: str | None,
        resolved_kind: str | None,
        candidate_urls: tuple[str, ...],
        store=None,
        loaded_from_store: bool = False,
    ) -> LiveTrack | None:

        if active_url is None and spec.kind == "auto_url":
            discovered = self._discover_from_url(spec.url, spec)
            if discovered is None:
                self._record_failure(station_id, spec, None)
                return self.cached(station_id)
            return self._commit_success(station_id, *discovered, store=store)

        is_initial_icecast = active_url is None and spec.kind == "icecast_shoutcast"
        empty_feed: tuple[str, _FetchResult] | None = None
        last_error: Exception | None = None
        for url in candidate_urls:
            try:
                result = fetch_feed(
                    url,
                    client=self._client,
                    etag=etag,
                    last_modified=last_modified,
                )
            except (FetchFailed, UnsafeURL) as exc:
                last_error = exc
                continue

            if result.not_modified:
                with self._lock:
                    state = self._states.setdefault(station_id, _StationPollState())
                    state.failures = 0
                    state.etag = result.etag
                    state.last_modified = result.last_modified
                    state.next_poll_at = self.clock() + DEFAULT_POLL_SECONDS
                    return state.track

            effective_spec = (
                FeedSpec(
                    kind=resolved_kind,
                    url=url,
                    source=spec.source,
                    channel=spec.channel,
                    channel_hints=spec.channel_hints,
                )
                if resolved_kind
                else spec
            )
            try:
                track = parse_feed_payload(effective_spec, result.body, wall_clock=self.wall_clock)
            except (ValueError, ET.ParseError, UnicodeDecodeError) as exc:
                last_error = exc
                continue

            # A successful HTTP response does not prove this endpoint describes our mount.
            if is_initial_icecast and track is None:
                if empty_feed is None:
                    empty_feed = (url, result)
                continue

            return self._commit_success(
                station_id, url, effective_spec.kind, track, result.etag, result.last_modified,
                store=None if loaded_from_store else store,
            )

        if is_initial_icecast and spec.discovery_url:
            discovered = self._discover_from_url(spec.discovery_url, spec)
            if discovered is not None:
                return self._commit_success(station_id, *discovered, store=store)

        if empty_feed is not None:
            url, result = empty_feed
            # A valid but temporarily empty endpoint can still yield titles on a later poll.
            return self._commit_success(
                station_id, url, spec.kind, None, result.etag, result.last_modified,
            )

        if loaded_from_store:
            self._invalidate_discovered(station_id, spec, store)
        self._record_failure(station_id, spec, last_error)
        return self.cached(station_id)

    def _commit_success(
        self,
        station_id: str,
        active_url: str,
        resolved_kind: str,
        track: LiveTrack | None,
        etag: str | None,
        last_modified: str | None,
        *,
        store=None,
    ) -> LiveTrack | None:
        interval = _compute_interval(track)
        changed = False
        with self._lock:
            state = self._states.setdefault(station_id, _StationPollState())
            changed = state.active_url != active_url or state.resolved_kind != resolved_kind
            state.failures = 0
            state.etag = etag
            state.last_modified = last_modified
            state.active_url = active_url
            state.resolved_kind = resolved_kind
            state.track = track
            state.next_poll_at = self.clock() + interval
            result = state.track
        if store is not None and changed:
            store.save_discovered_feed(station_id, active_url, resolved_kind, self.wall_clock())
        return result

    def _try_parse_discovered(
        self,
        result: _FetchResult,
        spec: FeedSpec,
    ) -> tuple[str, LiveTrack] | None:
        if feed_discovery.is_json_response(result.media_type, result.body):
            try:
                track = parse_generic_json(
                    result.body,
                    channel=spec.channel,
                    channel_hints=spec.channel_hints,
                    source=spec.source,
                    wall_clock=self.wall_clock,
                    base_url=result.final_url,
                )
            except (ValueError, UnicodeDecodeError):
                track = None
            if track is not None:
                return "generic_json", track
        if feed_discovery.is_xml_response(result.media_type, result.body):
            try:
                track = parse_rss_atom(result.body, source=spec.source, require_artist=True)
            except (ValueError, ET.ParseError, UnicodeDecodeError):
                track = None
            if track is not None:
                return "rss_atom", track
        return None

    def _probe_candidate_endpoints(
        self,
        candidates: list[str],
        spec: FeedSpec,
        probed: set[str],
        budget: list[int],
    ) -> tuple[str, str, LiveTrack, str | None, str | None] | None:
        for candidate in candidates:
            if budget[0] <= 0:
                return None
            if candidate in probed:
                continue
            probed.add(candidate)
            budget[0] -= 1
            try:
                res = fetch_feed(candidate, client=self._client)
            except (FetchFailed, UnsafeURL):
                continue
            parsed = self._try_parse_discovered(res, spec)
            if parsed is not None:
                kind, track = parsed
                return res.final_url, kind, track, res.etag, res.last_modified
        return None

    def _discover_from_url(
        self,
        url: str,
        spec: FeedSpec,
    ) -> tuple[str, str, LiveTrack, str | None, str | None] | None:
        accept_any = (
            "application/json, application/rss+xml, application/atom+xml, "
            "application/xml, text/xml, text/html;q=0.8, */*;q=0.1"
        )
        try:
            initial = fetch_feed(
                url,
                client=self._client,
                allow_truncate=True,
                accept=accept_any,
            )
        except (FetchFailed, UnsafeURL):
            return None

        direct = self._try_parse_discovered(initial, spec)
        if direct is not None:
            kind, track = direct
            return initial.final_url, kind, track, initial.etag, initial.last_modified

        if not feed_discovery.is_html_response(initial.media_type, initial.body):
            return None

        html_text = initial.body.decode("utf-8", errors="replace")
        jsonld_track = _live_track_from_dict(
            feed_discovery.parse_html_jsonld(html_text, base_url=initial.final_url),
            source=spec.source,
        )
        if jsonld_track is not None:
            return initial.final_url, "html_jsonld", jsonld_track, initial.etag, initial.last_modified

        api_urls, subpages = feed_discovery.extract_html_candidates(
            html_text,
            initial.final_url,
            channel_hints=spec.channel_hints,
        )
        probed: set[str] = {initial.final_url}
        budget = [MAX_DISCOVERY_PROBES]

        found = self._probe_candidate_endpoints(api_urls, spec, probed, budget)
        if found is not None:
            return found

        script_urls = feed_discovery.extract_script_urls(html_text, initial.final_url)
        for script_url in script_urls[:MAX_SCRIPT_PROBES]:
            if budget[0] <= 0 or script_url in probed:
                break
            probed.add(script_url)
            budget[0] -= 1
            try:
                script_res = fetch_feed(
                    script_url,
                    client=self._client,
                    allow_truncate=True,
                    accept="application/javascript, text/javascript, */*;q=0.1",
                )
            except (FetchFailed, UnsafeURL):
                continue
            script_text = script_res.body.decode("utf-8", errors="replace")
            script_apis = feed_discovery.extract_script_api_candidates(
                script_text,
                initial.final_url,
                channel_hints=spec.channel_hints,
            )
            found = self._probe_candidate_endpoints(script_apis, spec, probed, budget)
            if found is not None:
                return found

        for subpage in subpages[:MAX_SUBPAGE_HOPS]:
            if budget[0] <= 0 or subpage in probed:
                break
            probed.add(subpage)
            budget[0] -= 1
            try:
                sub_res = fetch_feed(
                    subpage,
                    client=self._client,
                    allow_truncate=True,
                    accept=accept_any,
                )
            except (FetchFailed, UnsafeURL):
                continue
            sub_direct = self._try_parse_discovered(sub_res, spec)
            if sub_direct is not None:
                kind, track = sub_direct
                return sub_res.final_url, kind, track, sub_res.etag, sub_res.last_modified
            if not feed_discovery.is_html_response(sub_res.media_type, sub_res.body):
                continue
            sub_html = sub_res.body.decode("utf-8", errors="replace")
            sub_api_urls, _ = feed_discovery.extract_html_candidates(
                sub_html,
                sub_res.final_url,
                channel_hints=spec.channel_hints,
            )
            found = self._probe_candidate_endpoints(sub_api_urls, spec, probed, budget)
            if found is not None:
                return found

        html_track = _live_track_from_dict(
            feed_discovery.parse_html_now_playing(html_text, base_url=initial.final_url),
            source=spec.source,
        )
        if html_track is not None:
            return initial.final_url, "html_now_playing", html_track, initial.etag, initial.last_modified
        return None

    def _record_failure(self, station_id: str, spec: FeedSpec, _error: Exception | None) -> None:
        with self._lock:
            state = self._states.setdefault(station_id, _StationPollState())
            if (
                spec.kind == "icecast_shoutcast"
                and spec.source == "auto"
                and state.active_url is None
            ):
                state.probe_failed = True
                return
            backoff = BACKOFF_SCHEDULE[min(state.failures, len(BACKOFF_SCHEDULE) - 1)]
            state.failures += 1
            state.next_poll_at = self.clock() + backoff


def _compute_interval(track: LiveTrack | None) -> float:
    if track is not None and track.next_refresh_seconds is not None:
        target = track.next_refresh_seconds + END_TIME_BUFFER_SECONDS
        return max(MIN_POLL_SECONDS, min(MAX_POLL_SECONDS, target))
    return DEFAULT_POLL_SECONDS
