"""Generalized radio metadata discovery and parsing for JSON endpoints and HTML pages.

Supports arbitrary JSON now-playing APIs (flat objects, nested containers such as AzuraCast's
``now_playing.song``, arrays, and channel-keyed maps) as well as bounded same-origin discovery
from station web pages (JSON-LD ``MusicRecording``, ``<link rel="alternate">`` feeds, inline
live-track JSON endpoints, and one-hop now-playing subpages).
"""
from __future__ import annotations

from html.parser import HTMLParser
import json
import re
import time
from typing import Callable
from urllib.parse import parse_qs, urljoin, urlsplit

from integrations.radio.icy import split_artist_title

_CHANNEL_QUERY_KEYS = ("radio", "channel", "station", "mount", "stream", "slug")
_CHANNEL_PATH_PREFIXES = ("/radios/", "/radio/", "/channels/", "/channel/", "/stations/", "/station/", "/streams/", "/stream/")

_CONTAINER_KEYS = (
    "now_playing",
    "nowPlaying",
    "current_track",
    "currentTrack",
    "current",
    "now",
    "track",
    "song",
    "playing",
    "live",
    "on_air",
    "onAir",
    "data",
    "item",
)
_LIST_KEYS = ("results", "songs", "tracks", "plays", "items", "history", "data")

_TITLE_KEYS = ("title", "song", "track", "track_title", "trackTitle", "name", "firstLine")
_ARTIST_KEYS = ("artist", "artist_name", "artistName", "creator", "author", "byArtist", "secondLine")
_COMBINED_KEYS = ("text", "broadcast_title", "songtitle", "display", "label")
_ALBUM_KEYS = ("album", "album_name", "albumName", "inAlbum", "release")
_COVER_KEYS = (
    "cover_url",
    "coverUrl",
    "coverArt",
    "cover_art",
    "albumArt",
    "album_art",
    "album_cover",
    "albumCover",
    "cover",
    "art",
    "artwork",
    "artwork_url",
    "artworkUrl",
    "image_url",
    "imageUrl",
    "image",
    "images",
    "visuals",
    "media",
    "picture_large",
    "picture",
    "pictures",
    "thumbnail_uri",
    "thumbnail",
    "thumb",
)
_COVER_SUBKEYS = (
    "url",
    "src",
    "href",
    "large",
    "medium",
    "card",
    "player",
    "picture_large",
    "image",
    "cover",
    "thumbnail",
    "small",
)

_REMAINING_KEYS = ("remaining", "time_remaining", "seconds_remaining", "time")
_END_TIME_KEYS = ("endTime", "end_time", "ends_at", "played_until")
_START_TIME_KEYS = ("played_at_epoch", "started_at", "start_time", "startTime")
_DURATION_KEYS = ("duration", "length")

_STATIC_ASSET_EXTS = (
    ".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".woff", ".woff2", ".otf", ".ttf", ".eot", ".map", ".mp3", ".aac", ".ogg", ".flac",
    ".m3u8", ".mp4", ".webm", ".pdf", ".zip",
)
_LIVE_ENDPOINT_RE = re.compile(
    r"(?:track|now|playing|live|onair|on-air|current|song|playlist|status|radiotext|livemeta|airplay|metadata)",
    re.IGNORECASE,
)
_NOW_PLAYING_PAGE_RE = re.compile(
    r"(?:now-playing|nowplaying|on-air|onair|cetait-quoi|what-was-that|tracks?|titres?|playlist|recently-played|live|webplayer)",
    re.IGNORECASE,
)
_COVER_IMG_URL_RE = re.compile(
    r"(?:cover|artwork|album|track|song|release|play|music)",
    re.IGNORECASE,
)
_RADIOKING_PLAYER_RE = re.compile(
    r"^https?://player\.radioking\.io/([a-zA-Z0-9_-]+)(?:/|$|\?)",
    re.IGNORECASE,
)
_CROSS_ORIGIN_API_RE = re.compile(
    r"(?:/api/(?:nowplaying|now-playing|live|onair|on-air|track|current|status)/|/widget/radio/[a-zA-Z0-9_-]+/track)",
    re.IGNORECASE,
)
_URL_LITERAL_RE = re.compile(
    r"""['"`]((?:https?://[^'"`\s<>]+|/[a-zA-Z0-9_./~%-]+(?:\?[^'"`\s<>]*)?))['"`]"""
)
_SCRIPT_BLOCK_RE = re.compile(
    r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_JSONLD_TYPE_RE = re.compile(r"""type\s*=\s*['"]?application/ld\+json""", re.IGNORECASE)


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


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug


def _normalize_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def extract_query_channel(url: str) -> str | None:
    """Return a channel/station slug from query parameters or known path prefixes."""
    parts = urlsplit((url or "").strip())
    params = parse_qs(parts.query, keep_blank_values=False)
    for key in _CHANNEL_QUERY_KEYS:
        values = params.get(key)
        if values:
            candidate = values[0].strip().lower()
            if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", candidate):
                return candidate
    path = parts.path.lower()
    for prefix in _CHANNEL_PATH_PREFIXES:
        if path.startswith(prefix):
            slug = path[len(prefix):].split("/", 1)[0].strip()
            if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", slug):
                return slug
    return None


def extract_channel_hints(
    url: str,
    *,
    stream_url: str | None = None,
    station_name: str | None = None,
) -> tuple[str, ...]:
    """Derive ordered, deduplicated channel-matching hints from URLs and station name."""
    hints: list[str] = []

    def add(value: str | None) -> None:
        if not value:
            return
        cleaned = value.strip().lower()
        if cleaned and cleaned not in hints:
            hints.append(cleaned)

    add(extract_query_channel(url))

    if station_name:
        slug = _slugify(station_name)
        add(slug)
        if slug.startswith("radio-"):
            add(slug[len("radio-"):])

    if stream_url:
        s_parts = urlsplit(stream_url.strip())
        if s_parts.hostname:
            first_label = s_parts.hostname.lower().split(".", 1)[0]
            if first_label not in ("stream", "icecast", "live", "radio", "www"):
                add(first_label)
        segment = (s_parts.path or "").lstrip("/").split("/", 1)[0].lower()
        segment = segment.split(".", 1)[0]
        segment = re.sub(r"-(?:\d+|lofi|midfi|hifi|high|low|aac|mp3|ogg|flac).*$", "", segment)
        add(segment)

    u_parts = urlsplit((url or "").strip())
    if u_parts.hostname:
        labels = [label for label in u_parts.hostname.lower().split(".") if label]
        if labels and labels[0] == "www":
            labels = labels[1:]
        if len(labels) >= 2:
            add(labels[0])

    return tuple(hints)


def is_json_response(media_type: str, body: bytes) -> bool:
    if "json" in media_type:
        return True
    stripped = body.lstrip()
    return stripped.startswith((b"{", b"["))


def is_xml_response(media_type: str, body: bytes) -> bool:
    if any(token in media_type for token in ("xml", "rss", "atom")):
        return True
    stripped = body.lstrip().lower()
    return stripped.startswith((b"<?xml", b"<rss", b"<feed"))


def is_html_response(media_type: str, body: bytes) -> bool:
    if media_type in ("text/html", "application/xhtml+xml"):
        return True
    stripped = body.lstrip()[:256].lower()
    return stripped.startswith((b"<!doctype html", b"<html")) or b"<head" in stripped


def _extract_string_or_nested(value: object, nested_keys: tuple[str, ...] = ("title", "name")) -> str | None:
    direct = _clean_text(value)
    if direct:
        return direct
    if isinstance(value, dict):
        for key in nested_keys:
            nested = _clean_text(value.get(key))
            if nested:
                return nested
    if isinstance(value, list) and value:
        return _extract_string_or_nested(value[0], nested_keys)
    return None


def _resolve_cover_url(value: object, base_url: str | None = None) -> str | None:
    direct = _clean_http_url(value)
    if direct:
        return direct
    if not base_url:
        return None
    text = _clean_text(value)
    if not text:
        return None
    if text.startswith(("/", "//")):
        return _clean_http_url(urljoin(base_url, text))
    return None


def _extract_cover_value(
    val: object,
    *,
    base_url: str | None = None,
    depth: int = 0,
) -> str | None:
    if depth > 2 or val is None:
        return None
    url = _resolve_cover_url(val, base_url)
    if url:
        return url
    if isinstance(val, dict):
        for sub in _COVER_SUBKEYS:
            if sub in val:
                found = _extract_cover_value(val.get(sub), base_url=base_url, depth=depth + 1)
                if found:
                    return found
        if depth < 2:
            for sub_val in val.values():
                if isinstance(sub_val, (dict, list)):
                    found = _extract_cover_value(sub_val, base_url=base_url, depth=depth + 1)
                    if found:
                        return found
    elif isinstance(val, list):
        for item in val[:4]:
            found = _extract_cover_value(item, base_url=base_url, depth=depth + 1)
            if found:
                return found
    return None


def _extract_cover(obj: dict, *, base_url: str | None = None) -> str | None:
    for key in _COVER_KEYS:
        if key not in obj:
            continue
        url = _extract_cover_value(obj.get(key), base_url=base_url)
        if url:
            return url
    return None


def _extract_next_refresh(dicts: list[dict], wall_clock: Callable[[], float]) -> float | None:
    for obj in dicts:
        for key in _REMAINING_KEYS:
            val = obj.get(key)
            if _is_number(val) and val >= 0:
                return float(val)
    for obj in dicts:
        for key in _END_TIME_KEYS:
            val = obj.get(key)
            if _is_number(val) and val > 1_000_000_000:
                return max(0.0, float(val) - wall_clock())
    for obj in dicts:
        start = next((obj.get(k) for k in _START_TIME_KEYS if _is_number(obj.get(k)) and obj.get(k) > 1_000_000_000), None)
        duration = next((obj.get(k) for k in _DURATION_KEYS if _is_number(obj.get(k)) and obj.get(k) > 0), None)
        if start is not None and duration is not None:
            return max(0.0, float(start + duration) - wall_clock())
    return None


def _extract_track_from_dict(
    obj: dict,
    parents: list[dict],
    wall_clock: Callable[[], float],
    *,
    base_url: str | None = None,
) -> dict | None:
    title = None
    for key in _TITLE_KEYS:
        if key in obj:
            title = _extract_string_or_nested(obj.get(key))
            if title:
                break

    artist = None
    for key in _ARTIST_KEYS:
        if key in obj:
            artist = _extract_string_or_nested(obj.get(key))
            if artist:
                break

    if not title or not artist:
        for key in _COMBINED_KEYS:
            combined = _clean_text(obj.get(key))
            if combined:
                c_artist, c_title = split_artist_title(combined)
                if not title:
                    title = c_title
                if not artist and c_artist:
                    artist = c_artist
                if title:
                    break

    if title and not artist:
        split_a, split_t = split_artist_title(title)
        if split_a:
            artist, title = split_a, split_t

    if not title:
        return None

    # Require either an artist or an explicit track-like key to avoid treating arbitrary site JSON
    # (e.g. {"name": "Home"}) as a playing song.
    has_track_signal = bool(artist) or any(
        key in obj for key in ("song", "track", "track_title", "trackTitle", "songtitle", "broadcast_title", "played_at_epoch", "album")
    )
    if not has_track_signal:
        return None

    album = None
    for key in _ALBUM_KEYS:
        if key in obj:
            album = _extract_string_or_nested(obj.get(key), ("name", "title"))
            if album:
                break

    context = [obj, *parents]
    cover_url = None
    for item in context:
        cover_url = _extract_cover(item, base_url=base_url)
        if cover_url:
            break

    return {
        "artist": artist,
        "title": title,
        "album": album,
        "cover_url": cover_url,
        "next_refresh_seconds": _extract_next_refresh(context, wall_clock),
    }


def _select_channel_entry(mapping: dict, hints: list[str]) -> dict | None:
    dict_items = [(str(k), v) for k, v in mapping.items() if isinstance(v, dict)]
    if not dict_items:
        return None
    for hint in hints:
        hint_lower = hint.lower()
        for key, val in dict_items:
            if key.lower() == hint_lower:
                return val
    for hint in hints:
        hint_norm = _normalize_key(hint)
        if not hint_norm:
            continue
        for key, val in dict_items:
            if _normalize_key(key) == hint_norm:
                return val
    if len(dict_items) == 1:
        return dict_items[0][1]
    return None


def _select_list_entry(items: list, hints: list[str]) -> dict | None:
    dicts = [item for item in items if isinstance(item, dict)]
    if not dicts:
        return None
    if hints:
        for hint in hints:
            hint_norm = _normalize_key(hint)
            if not hint_norm:
                continue
            for item in dicts:
                station = item.get("station") if isinstance(item.get("station"), dict) else item
                for key in ("shortcode", "slug", "radio", "channel", "id", "name"):
                    val = _clean_text(station.get(key))
                    if val and _normalize_key(val) == hint_norm:
                        return item
    return dicts[0]


def _walk_json_for_track(
    node: object,
    hints: list[str],
    wall_clock: Callable[[], float],
    parents: list[dict],
    depth: int = 0,
    *,
    base_url: str | None = None,
) -> dict | None:
    if depth > 4:
        return None
    if isinstance(node, list):
        selected = _select_list_entry(node, hints)
        if selected is not None:
            return _walk_json_for_track(selected, hints, wall_clock, parents, depth + 1, base_url=base_url)
        return None
    if not isinstance(node, dict):
        return None

    # Check explicit nested containers first (e.g. AzuraCast now_playing.song, Nova data.current_track).
    for key in _CONTAINER_KEYS:
        child = node.get(key)
        if isinstance(child, (dict, list)):
            found = _walk_json_for_track(child, hints, wall_clock, [node, *parents], depth + 1, base_url=base_url)
            if found is not None:
                return found

    for key in _LIST_KEYS:
        child = node.get(key)
        if isinstance(child, list) and child:
            found = _walk_json_for_track(child, hints, wall_clock, [node, *parents], depth + 1, base_url=base_url)
            if found is not None:
                return found

    direct = _extract_track_from_dict(node, parents, wall_clock, base_url=base_url)
    if direct is not None:
        return direct

    # Channel-keyed map (e.g. {"nova": {...}, "nova-classics": {...}}).
    selected = _select_channel_entry(node, hints)
    if selected is not None:
        found = _walk_json_for_track(selected, hints, wall_clock, [node, *parents], depth + 1, base_url=base_url)
        if found is not None:
            return found

    # Fallback: if no hint matched a channel map, try the first dict entry that looks like a track.
    for val in node.values():
        if isinstance(val, dict):
            found = _extract_track_from_dict(val, [node, *parents], wall_clock, base_url=base_url)
            if found is not None:
                return found
    return None


def parse_generic_json(
    data: bytes,
    *,
    channel: str | None = None,
    channel_hints: tuple[str, ...] = (),
    wall_clock: Callable[[], float] = time.time,
    base_url: str | None = None,
) -> dict | None:
    """Extract live track fields from a generic JSON now-playing response."""
    payload = json.loads(data.decode("utf-8"))
    hints: list[str] = []
    if channel:
        hints.append(channel)
    for hint in channel_hints:
        if hint not in hints:
            hints.append(hint)
    return _walk_json_for_track(payload, hints, wall_clock, [], base_url=base_url)


def _find_music_recording(node: object) -> dict | None:
    if isinstance(node, list):
        for item in node:
            found = _find_music_recording(item)
            if found is not None:
                return found
        return None
    if not isinstance(node, dict):
        return None
    raw_type = node.get("@type")
    types = raw_type if isinstance(raw_type, list) else [raw_type]
    if any(isinstance(t, str) and t.lower() == "musicrecording" for t in types):
        return node
    graph = node.get("@graph")
    if graph is not None:
        return _find_music_recording(graph)
    return None


def parse_html_jsonld(html_text: str, *, base_url: str | None = None) -> dict | None:
    """Extract a ``MusicRecording`` entry from JSON-LD ``<script>`` blocks in HTML."""
    for match in _SCRIPT_BLOCK_RE.finditer(html_text):
        attrs = match.group("attrs") or ""
        if not _JSONLD_TYPE_RE.search(attrs):
            continue
        body = (match.group("body") or "").strip()
        if not body:
            continue
        try:
            payload = json.loads(body)
        except ValueError:
            continue
        recording = _find_music_recording(payload)
        if recording is None:
            continue
        title = _extract_string_or_nested(recording.get("name"))
        artist = _extract_string_or_nested(recording.get("byArtist"))
        if not title:
            continue
        if not artist:
            artist, title = split_artist_title(title)
        if not artist:
            continue
        return {
            "artist": artist,
            "title": title,
            "album": _extract_string_or_nested(recording.get("inAlbum")),
            "cover_url": _extract_cover(recording, base_url=base_url),
            "next_refresh_seconds": None,
        }
    return None


class _LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.alternate_feeds: list[str] = []
        self.anchor_hrefs: list[str] = []
        self.iframe_srcs: list[str] = []
        self.script_srcs: list[str] = []
        self.images: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_lower == "link":
            rels = {r.strip().lower() for r in attr_map.get("rel", "").split()}
            media_type = attr_map.get("type", "").lower()
            href = attr_map.get("href", "").strip()
            if "alternate" in rels and href and any(tok in media_type for tok in ("rss", "atom", "xml", "json")):
                self.alternate_feeds.append(href)
        elif tag_lower == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                self.anchor_hrefs.append(href)
        elif tag_lower == "iframe":
            src = attr_map.get("src", "").strip()
            if src:
                self.iframe_srcs.append(src)
        elif tag_lower == "script":
            src = attr_map.get("src", "").strip()
            if src:
                self.script_srcs.append(src)
        elif tag_lower == "img":
            src = attr_map.get("src", "").strip()
            alt = attr_map.get("alt", "").strip()
            if src and alt:
                self.images.append((src, alt))


def _same_origin(candidate_url: str, page_url: str) -> bool:
    cand = urlsplit(candidate_url)
    base = urlsplit(page_url)
    return (
        cand.scheme in ("http", "https")
        and cand.scheme == base.scheme
        and cand.netloc.lower() == base.netloc.lower()
    )


def _strip_fragment(url: str) -> str:
    return url.split("#", 1)[0]


def _is_static_asset(path: str) -> bool:
    lower = path.lower()
    return any(lower.endswith(ext) for ext in _STATIC_ASSET_EXTS)


def _rank_by_channel_hints(urls: list[str], channel_hints: tuple[str, ...]) -> list[str]:
    if not channel_hints or len(urls) <= 1:
        return urls
    norm_hints = [_normalize_key(h) for h in channel_hints if _normalize_key(h)]
    if not norm_hints:
        return urls

    def score(url: str) -> tuple[int, int]:
        path_norm = _normalize_key(urlsplit(url).path)
        for idx, hint in enumerate(norm_hints):
            if hint in path_norm:
                return (0, idx)
        return (1, 0)

    return sorted(urls, key=score)


def extract_script_api_candidates(
    script_text: str,
    page_url: str,
    *,
    channel_hints: tuple[str, ...] = (),
) -> list[str]:
    """Extract live-track API URLs from a JS bundle, ranked by ``channel_hints``."""
    same_origin_urls: list[str] = []
    cross_origin_urls: list[str] = []
    seen: set[str] = set()
    page_clean = _strip_fragment(page_url)

    for url_match in _URL_LITERAL_RE.finditer(script_text):
        raw = url_match.group(1)
        resolved = _strip_fragment(urljoin(page_url, raw))
        if resolved == page_clean or resolved in seen:
            continue
        parts = urlsplit(resolved)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        path_lower = parts.path.lower()
        if _is_static_asset(path_lower):
            continue
        if _same_origin(resolved, page_url):
            is_api_like = (
                "/api/" in path_lower
                or "/wp-json/" in path_lower
                or path_lower.endswith(".json")
            )
            if is_api_like and _LIVE_ENDPOINT_RE.search(path_lower):
                seen.add(resolved)
                same_origin_urls.append(resolved)
        elif _CROSS_ORIGIN_API_RE.search(path_lower):
            seen.add(resolved)
            cross_origin_urls.append(resolved)

    ranked_same = _rank_by_channel_hints(same_origin_urls, channel_hints)
    ranked_cross = _rank_by_channel_hints(cross_origin_urls, channel_hints)
    return ranked_same + ranked_cross


def extract_script_urls(html_text: str, page_url: str) -> list[str]:
    """Return bounded same-origin JS bundle URLs from ``<script src=...>`` tags."""
    collector = _LinkCollector()
    try:
        collector.feed(html_text)
    except Exception:
        pass
    bundles: list[str] = []
    seen: set[str] = set()
    for src in collector.script_srcs:
        resolved = _strip_fragment(urljoin(page_url, src))
        if not _same_origin(resolved, page_url) or resolved in seen:
            continue
        path_lower = urlsplit(resolved).path.lower()
        if not path_lower.endswith((".js", ".mjs")):
            continue
        if any(skip in path_lower for skip in ("/cdn-cgi/", "analytics", "gtag", "gtm", "cookie", "consent", "jquery", "wp-includes")):
            continue
        seen.add(resolved)
        bundles.append(resolved)
    return bundles


def parse_html_now_playing(html_text: str, *, base_url: str | None = None) -> dict | None:
    """Fallback HTML extractor for pages that render current track artwork as ``<img alt="A - B">``."""
    collector = _LinkCollector()
    try:
        collector.feed(html_text)
    except Exception:
        pass
    for src, alt in collector.images:
        cover_url = _resolve_cover_url(src, base_url)
        if not cover_url:
            continue
        if not _COVER_IMG_URL_RE.search(cover_url):
            continue
        artist, title = split_artist_title(alt)
        if artist and title:
            return {
                "artist": artist,
                "title": title,
                "album": None,
                "cover_url": cover_url,
                "next_refresh_seconds": None,
            }
    return None


def extract_html_candidates(
    html_text: str,
    page_url: str,
    *,
    channel_hints: tuple[str, ...] = (),
) -> tuple[list[str], list[str]]:
    """Return ``(api_or_feed_urls, subpage_urls)`` discovered from ``html_text``."""
    collector = _LinkCollector()
    try:
        collector.feed(html_text)
    except Exception:
        pass

    api_urls: list[str] = []
    fallback_json_urls: list[str] = []
    subpages: list[str] = []
    seen_api: set[str] = set()
    seen_sub: set[str] = set()
    page_clean = _strip_fragment(page_url)

    def add_api(raw: str, *, fallback: bool = False, allow_cross_origin: bool = False) -> None:
        resolved = _strip_fragment(urljoin(page_url, raw))
        if resolved == page_clean or resolved in seen_api:
            return
        if not allow_cross_origin and not _same_origin(resolved, page_url):
            return
        parts = urlsplit(resolved)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return
        path = parts.path
        if _is_static_asset(path):
            return
        seen_api.add(resolved)
        if fallback:
            fallback_json_urls.append(resolved)
        else:
            api_urls.append(resolved)

    for src in collector.iframe_srcs:
        resolved_iframe = urljoin(page_url, src)
        rk_match = _RADIOKING_PLAYER_RE.match(resolved_iframe)
        if rk_match:
            slug = rk_match.group(1)
            add_api(
                f"https://api.radioking.io/widget/radio/{slug}/track/current",
                allow_cross_origin=True,
            )

    for match in _SCRIPT_BLOCK_RE.finditer(html_text):
        attrs = match.group("attrs") or ""
        if _JSONLD_TYPE_RE.search(attrs):
            continue
        body = match.group("body") or ""
        for url_match in _URL_LITERAL_RE.finditer(body):
            raw = url_match.group(1)
            resolved = _strip_fragment(urljoin(page_url, raw))
            path = urlsplit(resolved).path
            path_lower = path.lower()
            if _is_static_asset(path_lower):
                continue
            if _same_origin(resolved, page_url):
                is_api_like = (
                    "/api/" in path_lower
                    or "/wp-json/" in path_lower
                    or path_lower.endswith(".json")
                )
                if is_api_like and _LIVE_ENDPOINT_RE.search(path_lower):
                    is_static_backup = "/assets/" in path_lower or "/static/" in path_lower
                    add_api(raw, fallback=is_static_backup)
            elif _CROSS_ORIGIN_API_RE.search(path_lower):
                add_api(raw, allow_cross_origin=True)

    for href in collector.alternate_feeds:
        path_lower = urlsplit(urljoin(page_url, href)).path.lower()
        is_generic_blog_feed = path_lower.rstrip("/") in ("/feed", "/comments/feed")
        add_api(href, fallback=is_generic_blog_feed)

    for href in collector.anchor_hrefs:
        resolved = _strip_fragment(urljoin(page_url, href))
        if not _same_origin(resolved, page_url) or resolved == page_clean or resolved in seen_sub:
            continue
        path = urlsplit(resolved).path
        if _is_static_asset(path):
            continue
        if _NOW_PLAYING_PAGE_RE.search(path):
            seen_sub.add(resolved)
            subpages.append(resolved)

    ranked_api = _rank_by_channel_hints(api_urls, channel_hints)
    return ranked_api + fallback_json_urls, subpages
