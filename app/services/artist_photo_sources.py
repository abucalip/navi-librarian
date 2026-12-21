"""Owner photo choices and identity-checked automatic artist photos."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from integrations import artist_metadata
from integrations.deezer import gate as deezer_gate
from app.services import apple_artist_bio, artist_bio
from app.services.deezer_artwork import pick_artist, select_artist_artwork
from app.services.layered_cache import Loaded

ARTWORK_CACHE_TTL = 60 * 60 * 6
_OG_IMAGE = re.compile(
    r'<meta\b(?=[^>]*\bproperty=["\']og:image["\'])[^>]*\bcontent=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_OG_IMAGE_REV = re.compile(
    r'<meta\b(?=[^>]*\bcontent=["\']([^"\']+)["\'])[^>]*\bproperty=["\']og:image["\']',
    re.IGNORECASE,
)
_WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
_WIKIPEDIA_HEADERS = {
    "User-Agent": "NaviLibrarian/1.0 (artist photo lookup)",
    "Accept": "application/json",
}
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")


def is_valid_https_url(url: str) -> bool:
    """True when ``url`` is a clean https URL suitable for an artist photo."""
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text.startswith("https://") or len(text) > 2048:
        return False
    if _CONTROL_OR_SPACE.search(text):
        return False
    return len(text) > len("https://a.b")


def _render_apple_artwork_url(artwork: Any, size: int = 800) -> str | None:
    if isinstance(artwork, str) and is_valid_https_url(artwork):
        return artwork
    if not isinstance(artwork, dict):
        return None
    template = artwork.get("template") or artwork.get("url")
    if not isinstance(template, str) or not template.startswith("https://"):
        return None
    rendered = (
        template.replace("{w}", str(size))
        .replace("{h}", str(size))
        .replace("{c}", "cc")
        .replace("{f}", "jpg")
    )
    return rendered if is_valid_https_url(rendered) else None


def _find_apple_page_artwork(node: Any, artist_id: str, depth: int = 0) -> str | None:
    if depth > 20:
        return None
    if isinstance(node, dict):
        descriptor = node.get("contentDescriptor")
        identifiers = descriptor.get("identifiers") if isinstance(descriptor, dict) else None
        if (
            isinstance(identifiers, dict)
            and str(identifiers.get("storeAdamID", "")) == artist_id
            and descriptor.get("kind") == "artist"
            and node.get("title") is not None
        ):
            for key in ("circleArtwork", "artwork", "heroArtwork"):
                url = _render_apple_artwork_url(node.get(key))
                if url:
                    return url
        for value in node.values():
            found = _find_apple_page_artwork(value, artist_id, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_apple_page_artwork(value, artist_id, depth + 1)
            if found:
                return found
    return None


def _find_apple_jsonld_image(node: Any, wanted: str, depth: int = 0) -> str | None:
    if depth > 12:
        return None
    if isinstance(node, dict):
        name = node.get("name")
        types = node.get("@type", [])
        if isinstance(types, str):
            types = [types]
        allowed = {"musicgroup", "musicartist", "person"}
        if (
            isinstance(name, str)
            and apple_artist_bio.normalize_artist_name(name) == wanted
            and any(str(kind).rstrip("/").rsplit("/", 1)[-1].casefold() in allowed for kind in types)
        ):
            image = node.get("image")
            if isinstance(image, str) and is_valid_https_url(image):
                return image
            if isinstance(image, dict) and is_valid_https_url(image.get("url", "")):
                return image["url"]
            if isinstance(image, list):
                for item in image:
                    if isinstance(item, str) and is_valid_https_url(item):
                        return item
                    if isinstance(item, dict) and is_valid_https_url(item.get("url", "")):
                        return item["url"]
        for value in node.values():
            found = _find_apple_jsonld_image(value, wanted, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_apple_jsonld_image(value, wanted, depth + 1)
            if found:
                return found
    return None


def parse_apple_artist_photo(page: str, artist: str, artist_id: int | None = None) -> str | None:
    """Extract an artist photo URL from an Apple Music public artist page."""
    if artist_id is not None:
        for match in apple_artist_bio._SERIALIZED_SERVER_DATA.finditer(page or ""):
            try:
                payload = json.loads(match.group(1))
            except (TypeError, ValueError):
                continue
            url = _find_apple_page_artwork(payload, str(artist_id))
            if url:
                return url

    wanted = apple_artist_bio.normalize_artist_name(artist)
    if wanted:
        for match in apple_artist_bio._JSON_LD.finditer(page or ""):
            try:
                payload = json.loads(match.group(1))
            except (TypeError, ValueError):
                continue
            url = _find_apple_jsonld_image(payload, wanted)
            if url:
                return url

    for pattern in (_OG_IMAGE, _OG_IMAGE_REV):
        match = pattern.search(page or "")
        if match:
            candidate = match.group(1).strip()
            if is_valid_https_url(candidate) and "mzstatic.com" in candidate:
                return candidate
    return None


def lookup_deezer_artist_photo(get, name: str) -> tuple[dict[str, Any] | None, bool]:
    """Look up an artist photo on Deezer. Returns ``(result_or_none, answered)``."""
    try:
        artists = deezer_gate.search_results(
            get, "https://api.deezer.com/search/artist?" + urlencode({"q": name, "limit": 8}))
        match = select_artist_artwork(artists, name)
        if match is not None:
            photo = (pick_artist(artists, name) or {}).get("picture_xl")
            return {
                **match,
                "artwork_url": (photo or match["artwork_url"]).replace("http://", "https://", 1),
            }, True
        return None, True
    except Exception:
        return None, False


_APPLE_PHOTO_TIMEOUT = 4.0


def lookup_apple_artist_photo(get, name: str) -> tuple[dict[str, Any] | None, bool]:
    """Look up an artist photo on Apple Music. Returns ``(result_or_none, answered)``."""
    cleaned = str(name or "").strip()
    if not cleaned:
        return None, True
    try:
        search_response = get(
            apple_artist_bio.APPLE_SEARCH_URL,
            params={
                "term": cleaned,
                "entity": "musicArtist",
                "attribute": "artistTerm",
                "country": "us",
                "limit": 10,
            },
            timeout=_APPLE_PHOTO_TIMEOUT,
        )
        search_response.raise_for_status()
        results = search_response.json().get("results") or []
    except Exception:
        return None, False

    artist_id = apple_artist_bio.pick_apple_artist_id(results, cleaned)
    if artist_id is None:
        return None, True

    try:
        page_response = get(
            apple_artist_bio.APPLE_PAGE_URL.format(country="us", artist_id=artist_id),
            headers=apple_artist_bio.APPLE_HEADERS,
            follow_redirects=True,
            timeout=_APPLE_PHOTO_TIMEOUT,
        )
        page_response.raise_for_status()
    except Exception:
        return None, False

    photo = parse_apple_artist_photo(page_response.text, cleaned, artist_id=artist_id)
    if not photo:
        return None, True
    return {
        "artwork_url": photo,
        "image_kind": "artist",
        "source": "Apple Music",
        "matched_artist": cleaned,
    }, True


def parse_wikipedia_artist_photo(
    summary: dict[str, Any], entities: list[dict[str, Any]], name: str
) -> dict[str, Any] | None:
    """Extract a raster artist photo from a Wikipedia REST summary after artist verification."""
    if not isinstance(summary, dict) or not summary:
        return None
    if not artist_bio.wikipedia_artist_extract(entities, summary):
        return None
    for key in ("originalimage", "thumbnail"):
        image = summary.get(key)
        url = image.get("source") if isinstance(image, dict) else None
        if not isinstance(url, str) or not is_valid_https_url(url):
            continue
        path_only = url.split("?", 1)[0].casefold()
        if path_only.endswith(".svg"):
            continue
        return {
            "artwork_url": url,
            "image_kind": "artist",
            "source": "Wikipedia",
            "matched_artist": str(summary.get("title") or name),
        }
    return None


def _pick_music_wikidata_entity(entities: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """Return the best music-related Wikidata search entity for ``name``."""
    key = str(name or "").casefold()
    music_entities = [
        item
        for item in entities
        if isinstance(item, dict)
        and artist_bio.is_music_entity(item)
    ]
    if not music_entities:
        return None
    music_entities.sort(
        key=lambda item: (
            str(item.get("label") or "").casefold() != key,
            str(item.get("label") or "").casefold() != key.replace("the ", "", 1),
        )
    )
    return music_entities[0]


def lookup_wikipedia_artist_photo(get, name: str) -> tuple[dict[str, Any] | None, bool]:
    """Look up an artist photo on Wikipedia (verified via Wikidata). Returns ``(result_or_none, answered)``."""
    cleaned = str(name or "").strip()
    if not cleaned:
        return None, True
    params = {
        "action": "wbsearchentities",
        "search": cleaned,
        "language": "en",
        "uselang": "en",
        "format": "json",
        "limit": 10,
    }

    def _search_wikidata() -> tuple[list[dict[str, Any]], bool]:
        try:
            search_response = get(_WIKIDATA_API_URL, params=params, headers=_WIKIPEDIA_HEADERS, timeout=3.0)
            search_response.raise_for_status()
            return search_response.json().get("search") or [], True
        except Exception:
            return [], False

    wiki_get = partial(get, headers=_WIKIPEDIA_HEADERS, timeout=3.0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        search_future = pool.submit(_search_wikidata)
        summary_future = pool.submit(artist_bio.fetch_wikipedia_summary, wiki_get, cleaned)
        entities, search_ok = search_future.result()
        summary, summary_ok = summary_future.result()

    if not search_ok and not summary_ok:
        return None, False

    direct = parse_wikipedia_artist_photo(summary, entities, cleaned)
    if direct is not None:
        return direct, True

    # Direct title may be a disambiguation page or non-music namesake (e.g. "Queen" -> "Queen (band)").
    best_entity = _pick_music_wikidata_entity(entities, cleaned)
    if best_entity is not None:
        qid = str(best_entity.get("id") or "")
        if qid and qid != str(summary.get("wikibase_item") or ""):
            enwiki_title, _ = artist_bio.fetch_enwiki_title(wiki_get, qid)
            if enwiki_title and enwiki_title.casefold() != cleaned.casefold():
                disambiguated_summary, _ = artist_bio.fetch_wikipedia_summary(wiki_get, enwiki_title)
                photo = parse_wikipedia_artist_photo(disambiguated_summary, entities, cleaned)
                if photo is not None:
                    return photo, True

    return None, True


_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="artist-photo")
_HEDGE = .4


def _photo_sources(ytmusic=None, lookup=None, mbid=None, caps=None, store=None):
    def youtube_photo(_get, name):
        artist = ytmusic.artist(name, lookup=lookup)
        if not artist or not is_valid_https_url(artist.get("photo") or ""):
            return None, artist is not None
        return {"artwork_url": artist["photo"], "image_kind": "artist", "source": "YouTube Music",
                "matched_artist": artist["name"]}, True

    sources = {}
    if mbid and os.getenv("FANART_API_KEY", "").strip():
        sources["fanart"] = partial(artist_metadata.fanart, mbid=mbid, store=store)
    if deezer_gate.available():
        sources["deezer"] = lookup_deezer_artist_photo
    sources["apple"] = lookup_apple_artist_photo
    if ytmusic is not None:
        sources["ytmusic"] = youtube_photo
    sources["theaudiodb"] = partial(artist_metadata.audiodb, mbid=mbid, lookup=lookup, store=store)
    sources["wikipedia"] = lookup_wikipedia_artist_photo
    return {key: fn for key, fn in sources.items() if caps is None or key in caps}


def _race(sources, get, name):
    """Hedge slow lookups in pairs. Resolve simultaneous answers in authority order."""
    remaining = iter(sources.values())
    pending = []
    deadline = time.monotonic() + 4
    delay = _HEDGE if deezer_gate.available() else 0
    try:
        pending.append(_POOL.submit(next(remaining), get, name))
        while pending:
            if time.monotonic() >= deadline:
                yield None, False
                return
            done, _ = wait(pending, timeout=min(delay, deadline - time.monotonic()),
                           return_when=FIRST_COMPLETED)
            for future in pending:
                if future in done:
                    yield future.result()
            pending = [future for future in pending if future not in done]
            if not pending or not done:
                for _ in range(2):
                    source = next(remaining, None)
                    if source is None:
                        break
                    pending.append(_POOL.submit(source, get, name))
            delay = _HEDGE
    finally:
        for future in pending:
            future.cancel()


def load_artist_image(get, name: str, **providers) -> Loaded:
    """Hedge interactive requests only. Worker calls finish within their own budget accounting."""
    sources = _photo_sources(**providers)
    if providers.get("caps") is None:
        results = _race(sources, get, name)
    else:
        results = (source(get, name) for source in sources.values())
    answered = bool(sources)
    for match, ok in results:
        if match is not None:
            return Loaded(match, memory_ttl=ARTWORK_CACHE_TTL, persist=True)
        answered &= ok
    result = {"artwork_url": None, "image_kind": "artist", "source": "Deezer"}
    if not answered:
        return Loaded({**result, "retryable": True})
    return Loaded(result, memory_ttl=3600 if providers.get("ytmusic") is not None else ARTWORK_CACHE_TTL)


def load_artist_image_options(get, name: str, **providers) -> list[dict[str, Any]]:
    """Collect unique photo options in provider priority order."""
    cleaned = str(name or "").strip()
    if not cleaned:
        return []
    futures = [_POOL.submit(fn, get, cleaned) for fn in _photo_sources(**providers).values()]
    done, pending = wait(futures, timeout=4)
    for future in pending:
        future.cancel()
    raw = [future.result()[0] for future in futures if future in done]
    options: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not item:
            continue
        url = item.get("artwork_url")
        if not url or url in seen:
            continue
        seen.add(url)
        options.append(item)
    return options


class ArtistPhotoChoiceStore:
    """Persistent store of owner-chosen artist photos, keyed by casefolded artist name."""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()

    def _read_unlocked(self) -> dict[str, dict[str, str]]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(k): v
            for k, v in data.items()
            if isinstance(v, dict) and is_valid_https_url(v.get("artwork_url", ""))
        }

    def _write_unlocked(self, data: dict[str, dict[str, str]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def get(self, name: str) -> dict[str, str] | None:
        key = str(name or "").strip().casefold()
        if not key:
            return None
        with self._lock:
            item = self._read_unlocked().get(key)
            return dict(item) if item else None

    def all(self) -> dict[str, dict[str, str]]:
        with self._lock:
            return {k: dict(v) for k, v in self._read_unlocked().items()}

    def set(self, name: str, artwork_url: str, source: str = "Custom") -> dict[str, str]:
        key = str(name or "").strip().casefold()
        if not key:
            raise ValueError("Artist name is required.")
        url = str(artwork_url or "").strip()
        if not is_valid_https_url(url):
            raise ValueError("artwork_url must be a valid https URL.")
        clean_source = str(source or "Custom").strip()[:60] or "Custom"
        entry = {"artwork_url": url, "source": clean_source}
        with self._lock:
            data = self._read_unlocked()
            data[key] = entry
            self._write_unlocked(data)
        return dict(entry)

    def clear(self, name: str) -> None:
        key = str(name or "").strip().casefold()
        if not key:
            return
        with self._lock:
            data = self._read_unlocked()
            if key in data:
                del data[key]
                self._write_unlocked(data)
