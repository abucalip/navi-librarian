"""Identity-checked artist thumbnails and English Discogs profiles."""
import os
import re
import time
from urllib.parse import urlsplit

import httpx

from app.services import album_catalog, persistent_metadata
from app.services.artist_bio import clean_biography_html
from app.services.layered_cache import LayeredCache, Loaded
from discovery.search.multilingual_norm import lookup_keys
from discovery.search.normalize import normalize_mbid
from integrations import provider_gate

_CACHE = LayeredCache("artist-metadata", wait_seconds=4)
_AUDIO = "https://www.theaudiodb.com/api/v1/json/123/search.php"
_FANART = "https://webservice.fanart.tv/v3/music/"
_ENGLISH = re.compile(r"\b(the|was|were|is|are|and|from|born|with|formed|known|for|their|his|her)\b", re.I)


def provider_id(data, name, kind):
    """Only trust a unique provider ID across the canonical artist and merged credits."""
    lookup = getattr(data, "artist_lookup", None)
    if lookup is None:
        return None
    exact, aliases, _ = lookup.match(name)
    matches = exact or aliases
    if len(matches) != 1:
        return None
    graph = getattr(data, "artist_identities", None)
    if not graph:
        return None
    ids = {value for member in graph.groups.get(next(iter(matches)), ())
           for value in graph.evidence[member]["ids"].get(kind, ())}
    if len(ids) != 1:
        return None
    value = next(iter(ids))
    return normalize_mbid(value) if kind == "mbid" else value


def _cached(key, fetch, store=None):
    """Keep misses separate from transport failures and respect expiry across restarts."""
    read, write = store or (persistent_metadata.read, persistent_metadata.write)

    def load():
        row = read(key, persistent_metadata.FOUND_TTL)
        if isinstance(row, dict) and row.get("expires", 0) > time.time():
            return Loaded(row["value"], row["expires"] - time.time())
        value = fetch()
        ttl = persistent_metadata.FOUND_TTL if value else 3600
        write(key, {"value": value, "expires": time.time() + ttl})
        return Loaded(value, ttl)

    try:
        return _CACHE.get_or_load(key, load), True
    except (httpx.HTTPError, TimeoutError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
        return None, False


def _request(get, provider, url, **kwargs):
    lane = provider_gate.Lane(provider_gate.shared_gate(), provider)
    end = time.monotonic() + 4
    if not lane.acquire(max_wait=4) or time.monotonic() >= end:
        raise TimeoutError
    response = get(url, timeout=max(.01, end - time.monotonic()), **kwargs)
    if lane.penalize_response(response):
        raise TimeoutError
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or body.get("error"):
        raise ValueError("Invalid artist response")
    return body


def _photo(url, name, source):
    if not isinstance(url, str) or len(url) > 2048 or re.search(r"[\s\x00-\x1f\x7f]", url):
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username is not None or not parts.path.strip("/"):
        return None
    return {"artwork_url": url, "matched_artist": name, "image_kind": "artist", "source": source}


def fanart(get, name, *, mbid, store=None):
    key = os.getenv("FANART_API_KEY", "").strip()
    mbid = normalize_mbid(mbid)
    if not key or not mbid:
        return None, True

    def fetch():
        body = _request(get, "fanart", _FANART + mbid, headers={"api-key": key})
        if normalize_mbid(body["mbid_id"]) != mbid:
            return None
        for row in body.get("artistthumb") or []:
            photo = _photo(row.get("url"), body.get("name") or name, "Fanart.tv")
            if photo:
                return photo
        return None

    return _cached("fanart:artist:" + mbid, fetch, store)


def _matches(name, candidate, lookup):
    left, right = (lookup_keys(text).norm_key for text in (name, candidate))
    if not left or not right:
        return False
    if lookup is None:
        return left == right
    a, b = (lookup.aliases.get(key, ()) for key in (left, right))
    return (left == right and len(a) <= 1) or (len(a) == 1 and a == b)


def audiodb(get, name, *, mbid=None, lookup=None, store=None):
    mbid = normalize_mbid(mbid)
    norm = lookup_keys(name).norm_key

    def fetch():
        rows = _request(get, "theaudiodb", _AUDIO, params={"s": name})["artists"]
        if rows is not None and not isinstance(rows, list):
            raise ValueError("Invalid artists")
        matches = [row for row in rows or [] if _matches(name, row["strArtist"], lookup)]
        if mbid:
            matches = [row for row in matches if normalize_mbid(row.get("strMusicBrainzID")) == mbid]
        if len(matches) != 1:
            return None
        row = matches[0]
        return _photo(row.get("strArtistThumb"), row["strArtist"], "TheAudioDB")

    if not norm or (not mbid and len(norm.split()) < 2):
        return None, True
    return _cached(f"theaudiodb:artist:{mbid or '-'}:{norm}", fetch, store)


def english_profile(profile):
    """Strip Discogs formatting and reject stubs or text without English prose markers."""
    text = re.sub(r"\[(?:a|l|m|r)=([^\]]+)\]", r"\1", clean_biography_html(profile), flags=re.I)
    text = re.sub(r"\[/?(?:[biu]|url(?:=[^\]]*)?|[almr]\d+)\]", "", text, flags=re.I).strip()
    if len(text) < 40 or len(_ENGLISH.findall(text)) < 2:
        return None
    return text


def discogs_bio(get, name, token, *, discogs_id=None, lookup=None):
    if not token:
        return None, True
    norm = lookup_keys(name).norm_key

    def fetch():
        deadline = time.monotonic() + 4

        def request(path, **params):
            return album_catalog.request(get, path, params, token, deadline)

        def matches(title):
            return _matches(name, re.sub(r" \(\d+\)$", "", title), lookup)

        ident = discogs_id
        if not ident:
            result = request("database/search", type="artist", q=name, per_page=100)
            ids = {str(row["id"]) for row in result["results"] if matches(row["title"])}
            if len(ids) != 1 or result.get("pagination", {}).get("pages", 1) > 1:
                return None
            ident = ids.pop()
        if not re.fullmatch(r"[1-9]\d*", str(ident)):
            return None
        row = request(f"artists/{ident}")
        if str(row["id"]) != str(ident) or not (discogs_id or matches(row["name"])):
            return None
        return english_profile(row.get("profile"))

    if not discogs_id and len(norm.split()) < 2:
        return None, True
    return _cached(f"discogs:profile:{discogs_id or '-'}:{norm}", fetch)
