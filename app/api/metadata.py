"""External metadata API routes and provider/cache helpers.

These endpoints enrich the UI with optional artist biographies, artwork, album
details, and release years. Provider failures remain non-fatal except for
invalid request parameters; discovery itself does not depend on metadata.
"""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.dependencies import get_librarian
from app.services import apple_artist_bio, artist_photo_sources, deezer_artist_bio
from app.services import artist_bio as artist_bio_sources
from app.services.fallback_artwork import (
    parse_qobuz_albums, select_apple_artwork, select_qobuz_artwork,
)
from integrations import artist_metadata
from integrations.deezer import gate as deezer_gate
from integrations.ytmusic.client import ArtistClient
from app.services.deezer_artwork import select_album_artwork
from app.services import runtime_metrics
from app.services import (
    album_catalog, album_links, album_page_sources, album_review_sources, persistent_metadata, stale_refresh,
)
from app.services.layered_cache import LayeredCache, Loaded, with_fetched_at
from app.services.deezer_album_matching import exact_artist_matches, release_year
from discovery.identity import MBID_PATTERN
from intelligence.artwork.fetchers import ArchiveUnavailable, cover_archive_front
from integrations.musicbrainz.album_year import (
    lookup_album_year as _lookup_musicbrainz_album_year,
    lookup_album_years as _lookup_musicbrainz_album_years,
    year_cache as _musicbrainz_year_cache,
)

router = APIRouter()

_EXTERNAL_HTTP = runtime_metrics.MeteredClient(
    timeout=httpx.Timeout(3.0, connect=1.5),
    # httpx closes idle connections after 5 s, so a burst of lookups after a short pause paid a
    # fresh TCP and TLS handshake each. Keep them open for a minute.
    limits=httpx.Limits(keepalive_expiry=60.0),
    # The User-Agent and JSON Accept header (Wikimedia answers 403 without them) are shared with the worker's prefetch.
    headers=album_page_sources.EXTERNAL_HEADERS,
)

# The same provider order is used by the standalone route and artist-page sections:
# Apple Music, Deezer, Wikidata-verified Wikipedia, Discogs, then Navidrome.
_ARTIST_BIO_CACHE_TTL = 30 * 24 * 60 * 60
_ARTIST_BIO_NEGATIVE_TTL = 60 * 60
_artist_bio_cache = LayeredCache("artist-bio")


def _navidrome_artist_bio(librarian, name):
    """The library's own biography, used after the direct providers."""
    if librarian is None:
        return ""
    try:
        from app.api.search import clean_navidrome_bio

        wanted = librarian._music_key(name)
        match = next((a for a in librarian._discovery_library_snapshot()["artists"]
                      if a.get("id") and librarian._music_key(a.get("name", "")) == wanted), None)
        if match is None:
            return ""
        info = librarian.api_call("getArtistInfo2", id=match["id"]).get("artistInfo2", {})
        return clean_navidrome_bio(info.get("biography")) or ""
    except Exception:
        return ""


@router.get("/api/artist-bio")
def artist_bio_route(artist: str, response: Response, librarian=Depends(get_librarian)):
    """Return the first available biography from the shared resolver."""
    response.headers["Cache-Control"] = "no-store"
    return artist_bio(artist, librarian=librarian)


def artist_bio(artist: str, librarian=None):
    name = str(artist or "").strip()
    if not name or len(name) > 180:
        raise HTTPException(status_code=400, detail="A valid artist name is required.")
    key = name.casefold()
    # A no-library request must not cache an empty result over a later owned-artist
    # request that can still use Navidrome as its final fallback (or vice versa).
    cache_key = key if librarian is None else key + ":library"
    value = _artist_bio_cache.get_or_load(
        cache_key,
        lambda: _load_artist_bio(name, librarian),
        store_key="artist-bio:v8:" + key,
        stored_ttl=_ARTIST_BIO_CACHE_TTL,
        accept_stored=lambda item: isinstance(item, dict) and bool(item.get("bio"))
        and item.get("source") in ("apple_music", "deezer"),
    )
    return {"artist": name, "bio": value.get("bio") or "", "source": value.get("source")}


def _load_wikipedia_artist_bio(name):
    params = {
        "action": "wbsearchentities",
        "search": name,
        "language": "en",
        "uselang": "en",
        "format": "json",
        "limit": 10,
    }
    get = _EXTERNAL_HTTP.get
    with ThreadPoolExecutor(max_workers=2) as pool:
        search_future = pool.submit(get, "https://www.wikidata.org/w/api.php", params=params)
        summary_future = pool.submit(artist_bio_sources.fetch_wikipedia_summary, get, name)
        try:
            search_response = search_future.result()
            search_response.raise_for_status()
            entities = search_response.json()["search"]
        except Exception:
            return "", False
        page, summary_answered = summary_future.result()

    if not isinstance(entities, list):
        return "", False
    entities = [item for item in entities if isinstance(item, dict)]
    bio = artist_bio_sources.wikipedia_artist_extract(entities, page)
    if bio:
        return bio, True

    candidate = artist_bio_sources.unambiguous_music_entity(name, entities)
    if candidate is None:
        return "", summary_answered

    # A bare artist name may resolve to a disambiguation page or an unrelated namesake.
    title, sitelink_answered = artist_bio_sources.fetch_enwiki_title(get, candidate["id"])
    if not title or title.casefold() == name.casefold():
        return "", summary_answered and sitelink_answered
    page, answered = artist_bio_sources.fetch_wikipedia_summary(get, title)
    return artist_bio_sources.wikipedia_artist_extract([candidate], page), answered


def _load_artist_bio(name, librarian=None):
    """Resolve in order; provider failures are misses, never stored as a definitive no-bio answer."""
    apple_bio, apple_answered = apple_artist_bio.lookup_artist_biography(_EXTERNAL_HTTP.get, name)
    if apple_bio:
        return Loaded(
            {"bio": apple_bio, "source": "apple_music"},
            memory_ttl=_ARTIST_BIO_CACHE_TTL,
            persist=True,
        )

    deezer_bio, deezer_answered = deezer_artist_bio.lookup_artist_biography(_EXTERNAL_HTTP, name)
    if deezer_bio:
        return Loaded(
            {"bio": deezer_bio, "source": "deezer"},
            memory_ttl=_ARTIST_BIO_CACHE_TTL if apple_answered else 60,
            persist=apple_answered,
        )

    catalogs_answered = apple_answered and deezer_answered
    wikipedia_bio, wikipedia_answered = _load_wikipedia_artist_bio(name)
    if wikipedia_bio:
        return Loaded(
            {"bio": wikipedia_bio, "source": "wikipedia"},
            memory_ttl=_ARTIST_BIO_NEGATIVE_TTL if catalogs_answered else 60,
        )

    answered = catalogs_answered and wikipedia_answered
    token = album_catalog.token_for(librarian)
    if token:
        data = _artist_data(librarian)
        profile, discogs_answered = artist_metadata.discogs_bio(
            _EXTERNAL_HTTP.get, name, token, discogs_id=artist_metadata.provider_id(data, name, "discogs"),
            lookup=getattr(data, "artist_lookup", None))
        if profile:
            return Loaded({"bio": profile, "source": "discogs"},
                          memory_ttl=_ARTIST_BIO_NEGATIVE_TTL if answered else 60)
        answered = answered and discogs_answered
    navidrome_bio = _navidrome_artist_bio(librarian, name) if librarian is not None else ""
    if navidrome_bio:
        # Navidrome is deliberately a final, library-only fallback; keep it in memory, not the
        # persistent provider cache, so a later library-agent update can become visible.
        return Loaded(
            {"bio": navidrome_bio, "source": "navidrome"},
            memory_ttl=_ARTIST_BIO_NEGATIVE_TTL if answered else 60,
        )

    # A definitive miss can be retried after an hour. A failed upstream lookup is retried sooner.
    return Loaded(
        {"bio": "", "source": None},
        memory_ttl=_ARTIST_BIO_NEGATIVE_TTL if answered else 60,
    )


# Artwork is optional presentation metadata; discovery works without it.
_ARTWORK_CACHE_TTL = 6 * 60 * 60
_ARTWORK_NEGATIVE_CACHE_TTL = 5 * 60
_artwork_cache = LayeredCache("album-artwork")
_archive_front_cache = LayeredCache("album-archive-front")


def _musicbrainz_album_year(artist: str, album: str):
    """Compatibility adapter for the directly testable MusicBrainz lookup."""
    return _lookup_musicbrainz_album_year(artist, album)


class AlbumYearItem(BaseModel):
    artist: str = Field(max_length=180)
    album: str = Field(max_length=180)


class AlbumYearsRequest(BaseModel):
    items: list[AlbumYearItem] = Field(max_length=60)


def cached_artist_bio(name: str):
    """Read the existing biography caches without loading or refreshing providers."""
    key = name.casefold()
    return (_artist_bio_cache.peek(key + ":library")
            or persistent_metadata.read("artist-bio:v8:" + key, _ARTIST_BIO_CACHE_TTL))


# A found release year does not change, so it is kept in the app's persistent metadata cache and
# survives restarts (the in-memory catalog cache does not). Only found years are stored: an album
# with no match may be matched later. `librarian` is the route dependency; called without it
# (direct calls, tests) the store is simply skipped.
_YEAR_STORE_TTL = album_page_sources.YEAR_STORE_TTL
_year_store_key = album_page_sources.year_store_key


def _stored_year(librarian, artist, album):
    # The artist page calls without a librarian; the attached store serves that case.
    reader = getattr(librarian, "_metadata_cache_get", None) or persistent_metadata.read
    try:
        value = reader(_year_store_key(artist, album), _YEAR_STORE_TTL)
        return album_catalog.year_of(value) if value else None
    except Exception:
        return None


def cached_album_year(librarian, artist: str, album: str):
    """Read a stored release year without calling the provider."""
    return _stored_year(librarian, artist, album)


def _store_year(librarian, artist, album, year):
    writer = getattr(librarian, "_metadata_cache_set", None) or persistent_metadata.write
    if not year:
        return
    try:
        writer(_year_store_key(artist, album), int(year))
    except Exception:
        pass


@router.post("/api/album-years")
def album_years(body: AlbumYearsRequest, librarian=Depends(get_librarian)):
    """Years for many albums with few catalog requests (MusicBrainz exact matches only).

    Each result is {"artist", "album", "year"}; an album with no exact match has year null, and an
    album whose catalog request failed is left out so the page can ask again later.
    """
    pairs = [(item.artist.strip(), item.album.strip()) for item in body.items]
    stored = {pair: _stored_year(librarian, *pair) for pair in pairs}
    years = {pair: year for pair, year in stored.items() if year}
    missing = [pair for pair in pairs if pair not in years]
    if missing:
        found = {pair: album_catalog.year_of(value) for pair, value in _lookup_musicbrainz_album_years(missing).items()}
        for pair, year in found.items():
            _store_year(librarian, pair[0], pair[1], year)
        years.update(found)
    return {"years": [
        {"artist": artist, "album": album, "year": year}
        for (artist, album), year in years.items()
    ]}


@router.get("/api/album-year")
def album_year(artist: str = "", album: str = "", librarian=Depends(get_librarian)):
    """Return a year only when an authoritative catalog has an exact album match."""
    artist = str(artist or "").strip()[:180]
    album = str(album or "").strip()[:180]
    if not artist or not album:
        raise HTTPException(status_code=400, detail="artist and album are required")

    stored = _stored_year(librarian, artist, album)
    if stored:
        return {"artist": artist, "album": album, "year": stored, "source": "cache"}

    year = album_catalog.year_of(_musicbrainz_album_year(artist, album))
    source = "MusicBrainz" if year else None

    if not year:
        year, source = album_page_sources.fallback_year(_catalog(artist, album, librarian))

    _store_year(librarian, artist, album, year)
    return {"artist": artist, "album": album, "year": year, "source": source}


def _catalog(artist, album, librarian):
    from app.api.search import current_album_context

    lookup, count = current_album_context(artist, album)

    return album_catalog.Catalog(
        persistent_metadata.read, persistent_metadata.write, _EXTERNAL_HTTP.get, artist, album,
        token=album_catalog.token_for(librarian), lookup=lookup, count=count)


_album_details_cache = LayeredCache("album-details")


@router.get("/api/album-details")
def album_details(artist: str = "", album: str = "", librarian=Depends(get_librarian)):
    """Return a carefully matched catalog album and its tracklist for the card popup.

    A complete answer (with a tracklist) is kept for a month, in memory and on disk; an album the
    catalog definitely does not have is remembered for an hour, in memory and as a store mark (K5) that
    the worker shares. A provider failure is not cached.
    """
    artist = str(artist or "").strip()[:180]
    album = str(album or "").strip()[:180]
    if not artist or not album:
        raise HTTPException(status_code=400, detail="artist and album are required")

    key = (artist.casefold(), album.casefold())

    def load():
        return album_page_sources.details_loaded(*_fetch_album_details(artist, album, librarian))

    return _album_details_cache.get_or_load(
        key, load, store_key=album_page_sources.details_store_key(artist, album), stored_ttl=_ARTWORK_CACHE_TTL)


def _fetch_album_details(artist, album, librarian=None):
    return album_page_sources.catalog_details(_catalog(artist, album, librarian))


_artist_image_cache = LayeredCache("artist-image")
_album_links_cache = LayeredCache("album-links")
_ALBUM_LINKS_TTL = 24 * 60 * 60


def _json_or_none(url, **kwargs):
    """A JSON answer from a music service, or None when it fails. Links are best effort."""
    return album_page_sources.json_or_none(_EXTERNAL_HTTP.get)(url, **kwargs)


_apple_url_cache = LayeredCache("apple-album-url")
# Efficiency K2: a stored page or link set past its 7-day TTL is served while one background refresh
# runs, for at most ten times that TTL.
_LINKS_MAX_STALE = 10 * persistent_metadata.LINKS_TTL


def _apple_search(artist: str, album: str):
    """``(exactly matching Apple Music page or None, answered)``; ``answered`` is False when the search failed."""
    data = _json_or_none("https://itunes.apple.com/search", params={
        "term": f"{artist} {album}", "entity": "album", "limit": 10})
    answered = isinstance(data, dict) and isinstance(data.get("results"), list)
    return album_links.apple_music_url(data["results"] if answered else [], artist, album), answered


def _apple_album_url(artist: str, album: str, allow_stale=False):
    """The exactly matching Apple Music album page for an artist and album, or None.

    The album page asks twice (for its links and for its description), so a found page is kept for an hour.
    """
    return _apple_album_url_state(artist, album, allow_stale)[0]


def _apple_album_url_state(artist: str, album: str, allow_stale=False):
    """``(url, stale)``; with `allow_stale` a stored page past its TTL is returned and refreshed in the background."""
    key = (artist.casefold(), album.casefold())

    def load():
        # A failed search is not remembered; an answered one without an exact match is, as an hour's
        # store mark (K5), never under the page address key.
        url, _answered = album_page_sources.apple_search_url_remembered(
            persistent_metadata.read, persistent_metadata.write, artist, album, lambda: _apple_search(artist, album))
        return Loaded(url, memory_ttl=3600, persist=True) if url else Loaded(url)

    return _apple_url_cache.get_or_load_state(
        key, load, store_key="apple-album-url:v1:" + key[0] + ":" + key[1],
        store_ttl=persistent_metadata.LINKS_TTL, stored_ttl=3600,
        max_stale=_LINKS_MAX_STALE if allow_stale else None)


_album_description_cache = LayeredCache("album-description")
_APPLE_PAGE_HEADERS = album_page_sources.APPLE_PAGE_HEADERS


def _apple_description(artist: str, album: str):
    """Apple Music's notes as ``({"paragraphs", "source", "url"}, answered)``.

    Only an exactly matching Apple Music page is read, and only albums Apple has written notes for
    have any. ``answered`` is False when a fetch failed, so the caller does not remember the miss.
    """
    # A stale page address is fine here: the page itself is fetched now, and a failed fetch is not cached.
    url = _apple_album_url(artist, album, allow_stale=True)
    if not url:
        return dict(album_page_sources.EMPTY_DESCRIPTION), True
    return album_page_sources.apple_notes(_EXTERNAL_HTTP.get, artist, album, url)


def _wikipedia_description(artist: str, album: str):
    """The album's Wikipedia lead as ``(description or None, answered)``."""
    return album_page_sources.wikipedia_description_remembered(
        persistent_metadata.read, persistent_metadata.write, _EXTERNAL_HTTP.get, artist, album)


def album_description(artist: str, album: str) -> dict:
    """The album's description: Apple Music's editorial notes, else its Wikipedia lead, else empty.

    The answer is ``{"paragraphs", "source", "url"}`` (Wikipedia adds ``license``). A failed fetch is
    not cached, so the next visit retries.
    """
    key = (artist.casefold(), album.casefold())

    def load():
        return album_page_sources.load_description(
            lambda: _apple_description(artist, album), lambda: _wikipedia_description(artist, album))

    return _album_description_cache.get_or_load(
        key, load, store_key=album_page_sources.description_store_key(artist, album),
        accept_stored=lambda stored: bool(stored and stored.get("paragraphs")),
        stored_ttl=album_page_sources.DESCRIPTION_TTL)


def cached_album_description(artist: str, album: str):
    """Read the existing description caches without loading or refreshing providers."""
    return (_album_description_cache.peek((artist.casefold(), album.casefold()))
            or persistent_metadata.read(album_page_sources.description_store_key(artist, album),
                                        album_page_sources.DESCRIPTION_TTL))


@router.get("/api/album-description")
def album_description_route(artist: str = "", album: str = ""):
    artist, album = artist.strip()[:180], album.strip()[:180]
    if not artist or not album:
        raise HTTPException(status_code=400, detail="artist and album are required")
    return album_description(artist, album)


# Reviews: up to three outlets' own summary lines, each with a link to the full review. Every outlet
# is asked at once and the page waits only for a short deadline. A full set, or one where every
# outlet replied, is kept for a week; a partial one (an outlet failed or was slow) only for ten
# minutes, so a flaky outlet neither hides its review for long nor is asked again on every visit.
_REVIEWS_TTL = 7 * 24 * 60 * 60
_REVIEWS_PARTIAL_TTL = 10 * 60
# Efficiency K2 (owner decision 2026-11-17): a stored review list or outlet answer past its TTL is
# served for up to 70 days while one background refresh asks again.
_REVIEWS_MAX_STALE = 70 * 24 * 60 * 60
_REVIEWS_DEADLINE = 6.0
_review_cache = LayeredCache("album-reviews")
_review_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="album-reviews")
# The outlets, their stored answers and failure marks live in `album_review_sources`, shared with the worker's
# owned prefetch (efficiency K3); the names below keep the route's call sites and tests as they were.
_WORDPRESS_REVIEW_SITES = album_review_sources.WORDPRESS_REVIEW_SITES
_SOURCE_FOUND_TTL = album_review_sources.SOURCE_FOUND_TTL
_SOURCE_MISS_TTL = album_review_sources.SOURCE_MISS_TTL
_SOURCE_FAILURE_TTL = album_review_sources.SOURCE_FAILURE_TTL
OutletResting = album_review_sources.OutletResting
_guardian_text = album_review_sources.guardian_text


def _review_get(*args, **kwargs):
    return _EXTERNAL_HTTP.get(*args, **kwargs)


def _guardian_key():
    return os.environ.get("GUARDIAN_API_KEY", "").strip()


def _pitchfork_review(artist: str, album: str):
    return album_review_sources.pitchfork_review(_review_get, artist, album)


def _guardian_review(artist: str, album: str):
    """The Guardian's album review: through the artist's tag when it has one, else by text search."""
    return album_review_sources.guardian_review(
        _review_get, persistent_metadata.read, persistent_metadata.write, _guardian_key(), artist, album)


def _wordpress_review(name: str, site: str, artist: str, album: str):
    return album_review_sources.wordpress_review(_review_get, name, site, artist, album)


def _ask_outlet(store_key, ask):
    """``ask()`` and store its answer; a failure is stored only as a short failure mark (K4), then re-raised.

    It runs in the pool thread, so an outlet that fails after the route's deadline is marked too.
    """
    return album_review_sources.ask_outlet(persistent_metadata.read, persistent_metadata.write, store_key, ask)


def _stored_or_ask(store_key: str, ask, allow_stale=False, stale=None):
    """Return a stored outlet/source answer (with optional K2 stale serving) or call ``_ask_outlet``."""
    if allow_stale and persistent_metadata.can_read_age():
        stored, age = persistent_metadata.read_with_age(store_key, _REVIEWS_MAX_STALE) or (None, None)
        if isinstance(stored, dict) and "review" in stored:
            if album_review_sources.answer_is_fresh(stored, age):
                return stored["review"]
            stale_refresh.REFRESHER.submit(("album-review-source", store_key), lambda: _ask_outlet(store_key, ask))
            if stale is not None:
                stale.append(time.time() - age)
            return stored["review"]
        return _ask_outlet(store_key, ask)
    fresh, review = album_review_sources.fresh_stored_answer(persistent_metadata.read, store_key)
    if fresh:
        return review
    return _ask_outlet(store_key, ask)


def _outlet_review(name: str, artist: str, album: str, ask, allow_stale=False, stale=None):
    """The outlet's review (or None) from its own stored answer, else ``ask()``; an exception is not stored.

    With `allow_stale` (efficiency K2), a stored answer past its TTL but under 70 days old is returned at
    once, when it was stored is added to `stale`, and one background ``ask()`` replaces it; a failed ask
    leaves it.
    """
    store_key = album_review_sources.outlet_store_key(name, artist, album)
    return _stored_or_ask(store_key, ask, allow_stale, stale)


def _critiquebrainz_reviews(mbid: str, allow_stale=False, stale=None) -> list:
    """CritiqueBrainz reviews for ``mbid`` using the shared K2/K4 outlet store."""
    store_key = album_review_sources.critiquebrainz_store_key(mbid)
    ask = lambda: album_review_sources.critiquebrainz_review(_review_get, mbid)
    return _stored_or_ask(store_key, ask, allow_stale, stale) or []


def _review_sources(artist: str, album: str, allow_stale=False, stale=None):
    """The source lookups in display order, each a no-argument callable returning a review or None.

    The Guardian is left out without a key, so a missing key is never stored as "no review". With
    `allow_stale`, an outlet's stale answer may be used; when it was checked is then added to `stale`.
    """
    asks = [("Pitchfork", lambda: _pitchfork_review(artist, album))]
    if _guardian_key():
        asks.append(("The Guardian", lambda: _guardian_review(artist, album)))
    if album_review_sources.arabic_review_eligible(artist, album):
        hibr = album_review_sources.HIBR_SITE
        asks.append((hibr[0], lambda: _wordpress_review(*hibr, artist, album)))
    asks += [(name, lambda n=name, site=site: _wordpress_review(n, site, artist, album))
             for name, site in _WORDPRESS_REVIEW_SITES]
    return [lambda n=name, ask=ask: _outlet_review(n, artist, album, ask, allow_stale, stale) for name, ask in asks]


def cached_album_reviews(artist: str, album: str, mbid: str):
    """Read the assembled reviews without scheduling a refresh."""
    key = (artist.casefold(), album.casefold(), mbid)
    return (_review_cache.peek(key)
            or persistent_metadata.read(album_review_sources.list_store_key(artist, album, mbid),
                                        _REVIEWS_MAX_STALE))


def album_reviews_for(artist: str, album: str, mbid: str = "") -> dict:
    """``{"critiquebrainz": [...], "reviews": [{"source", "quote", "url"}, ...]}`` with at most three press entries.

    ``retryable`` is added when an outlet failed or was too slow and fewer than three were found;
    the browser does not keep such an answer. A stored list past its 7-day TTL is answered at once and
    refreshed in the background, for up to 70 days (efficiency K2); such an answer, or one built from a
    stale outlet answer, carries ``fetched_at`` (UTC, the oldest answer it used).
    """
    clean_mbid = mbid.strip()[:40]
    key = (artist.casefold(), album.casefold(), clean_mbid)
    return _review_cache.get_or_load(
        key, lambda: _load_album_reviews(artist, album, allow_stale=True, mbid=clean_mbid),
        store_key=album_review_sources.list_store_key(artist, album, clean_mbid),
        store_ttl=_REVIEWS_TTL,
        accept_stored=lambda stored: bool(stored and (stored.get("reviews") or stored.get("critiquebrainz"))),
        stored_ttl=3600, max_stale=_REVIEWS_MAX_STALE,
        refresh=lambda: _load_album_reviews(artist, album, mbid=clean_mbid),
        stale_fetched_at=True)


def _load_album_reviews(artist: str, album: str, allow_stale=False, mbid: str = ""):
    """The reviews as a `Loaded`. A list built from any stale outlet answer is kept in memory briefly and
    not stored, so it is never stamped as fresh; the outlets' own refreshes fill the store. It states the
    oldest stale answer's time as ``fetched_at``."""
    stale = []
    futures = [_review_pool.submit(source) for source in _review_sources(artist, album, allow_stale, stale)]
    cb_future = (
        _review_pool.submit(lambda: _critiquebrainz_reviews(mbid, allow_stale, stale))
        if mbid else None
    )
    all_futures = futures + ([cb_future] if cb_future is not None else [])
    done, pending = wait(all_futures, timeout=_REVIEWS_DEADLINE)
    found, failed = [], bool(pending)
    for future in futures:
        if future not in done:
            future.cancel()
            found.append(None)
            continue
        try:
            found.append(future.result())
        except Exception:
            found.append(None)
            failed = True
    cb_reviews, cb_failed = [], False
    if cb_future is not None:
        if cb_future not in done:
            cb_future.cancel()
            cb_failed = True
        else:
            try:
                cb_reviews = cb_future.result() or []
            except Exception:
                cb_failed = True
    value, partial = album_review_sources.stored_list_value(
        found, failed, critiquebrainz=cb_reviews, cb_failed=cb_failed)
    short = partial or bool(stale)
    if stale:
        value = with_fetched_at(value, min(stale))
    return Loaded(value, memory_ttl=_REVIEWS_PARTIAL_TTL if short else 3600,
                  persist=bool(value["reviews"] or value.get("critiquebrainz")) and not short)


@router.get("/api/album-reviews")
def album_reviews_route(artist: str = "", album: str = "", mbid: str = ""):
    artist, album, mbid = artist.strip()[:180], album.strip()[:180], mbid.strip()[:40]
    if not artist or not album:
        raise HTTPException(status_code=400, detail="artist and album are required")
    return album_reviews_for(artist, album, mbid=mbid) if mbid else album_reviews_for(artist, album)


@router.get("/api/album-links")
def album_page_links(artist: str = "", album: str = "", mbid: str = "", librarian=Depends(get_librarian)):
    """The album's own page on each music service that could be matched exactly.

    A service that is missing from the answer had no exact match (or did not answer); the page keeps
    its search link for that service.
    """
    artist, album, mbid = artist.strip()[:180], album.strip()[:180], mbid.strip()[:40]
    if not artist or not album:
        raise HTTPException(status_code=400, detail="artist and album are required")
    key = (artist.casefold(), album.casefold(), mbid)
    return _album_links_cache.get_or_load(
        key, lambda: _load_album_links(artist, album, mbid, allow_stale=True, librarian=librarian),
        store_key="album-links:v1:" + "|".join(key),
        store_ttl=persistent_metadata.LINKS_TTL, stored_ttl=_ALBUM_LINKS_TTL,
        max_stale=_LINKS_MAX_STALE, refresh=lambda: _load_album_links(artist, album, mbid, librarian=librarian),
        stale_fetched_at=True)


def _load_album_links(artist: str, album: str, mbid: str, allow_stale=False, librarian=None):
    """The links as a `Loaded`. A set that used a stale Apple page is kept for minutes and not stored."""
    return album_page_sources.load_album_links(
        artist, album, mbid, apple=lambda: _apple_album_url_state(artist, album, allow_stale),
        json_get=lambda *a, **k: _json_or_none(*a, **k), mb_get=lambda *a, **k: _EXTERNAL_HTTP.get(*a, **k),
        read=persistent_metadata.read, write=persistent_metadata.write, catalog=_catalog(artist, album, librarian))


_ARTIST_PHOTO_STORES: dict[str, artist_photo_sources.ArtistPhotoChoiceStore] = {}
_ARTIST_PHOTO_LOCK = threading.Lock()


def _get_artist_photo_store(librarian=Depends(get_librarian)) -> artist_photo_sources.ArtistPhotoChoiceStore:
    root = str(librarian.DATA_DIR / "artist_photo_choices.json")
    with _ARTIST_PHOTO_LOCK:
        if root not in _ARTIST_PHOTO_STORES:
            _ARTIST_PHOTO_STORES[root] = artist_photo_sources.ArtistPhotoChoiceStore(
                librarian.DATA_DIR / "artist_photo_choices.json"
            )
        return _ARTIST_PHOTO_STORES[root]


class ArtistPhotoChoiceBody(BaseModel):
    name: str
    artwork_url: str
    source: str = "Custom"


def _artist_data(librarian):
    from app.api.search import owned_view

    if hasattr(librarian, "_discovery_settings_read"):
        return owned_view(librarian).data
    return None


def _owned_artist_portrait(data, name):
    from discovery.search.artist_identity import page_identity


    if data is None or data.artist_lookup is None:
        return None
    exact, _, _ = data.artist_lookup.match(name)
    if len(exact) != 1:
        return None
    return page_identity(data.artist_identities, next(iter(exact)), data.original_artists).get("portrait")


@router.get("/api/artist-image")
def artist_image(
    name: str = "",
    store: artist_photo_sources.ArtistPhotoChoiceStore = Depends(_get_artist_photo_store),
    librarian=Depends(get_librarian),
):
    """Prefer the owner choice and local portrait before remote photos."""
    name = name.strip()[:180]
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    chosen = store.get(name) if isinstance(store, artist_photo_sources.ArtistPhotoChoiceStore) else None
    if chosen is not None:
        return {
            "artwork_url": chosen["artwork_url"],
            "image_kind": "artist",
            "source": chosen["source"],
            "matched_artist": name,
            "chosen": True,
        }
    data = _artist_data(librarian)
    cached_portrait = _owned_artist_portrait(data, name)
    if cached_portrait:
        portrait_url = cached_portrait.get("url")
        if isinstance(portrait_url, str) and portrait_url.startswith("/api/library/artists/"):
            return {"artwork_url": portrait_url, "image_kind": "artist", "source": "Wikimedia Commons",
                    "matched_artist": name, "source_url": cached_portrait["source_url"]}
    providers = _photo_providers(data, name)
    key = album_page_sources.artist_image_store_key(name, providers.get("mbid"))
    return _artist_image_cache.get_or_load(
        key, lambda: album_page_sources.load_artist_image(_EXTERNAL_HTTP.get, name, **providers), store_key=key,
        accept_stored=_has_artwork, stored_ttl=_ARTWORK_CACHE_TTL)


@router.get("/api/artist-image/options")
def artist_image_options(
    name: str = "",
    librarian=Depends(get_librarian),
    store: artist_photo_sources.ArtistPhotoChoiceStore = Depends(_get_artist_photo_store),
):
    """All available artist photo candidates in provider priority order."""
    name = name.strip()[:180]
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    chosen = store.get(name) if isinstance(store, artist_photo_sources.ArtistPhotoChoiceStore) else None
    options = artist_photo_sources.load_artist_image_options(
        _EXTERNAL_HTTP.get, name, **_photo_providers(_artist_data(librarian), name))
    body = {"artist": name, "chosen": chosen, "options": options}
    return Response(
        content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/artist-image/choices")
def artist_image_choices(
    store: artist_photo_sources.ArtistPhotoChoiceStore = Depends(_get_artist_photo_store),
):
    """Every owner artist photo pick, keyed by casefolded artist name."""
    body = {"choices": store.all()}
    return Response(
        content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.put("/api/artist-image/choice")
def set_artist_image_choice(
    body: ArtistPhotoChoiceBody,
    store: artist_photo_sources.ArtistPhotoChoiceStore = Depends(_get_artist_photo_store),
):
    """Store the owner's chosen photo for an artist."""
    name = body.name.strip()[:180]
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    try:
        entry = store.set(name, body.artwork_url, body.source)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": name, "artwork_url": entry["artwork_url"], "source": entry["source"]}


@router.delete("/api/artist-image/choice")
def clear_artist_image_choice(
    name: str = "",
    store: artist_photo_sources.ArtistPhotoChoiceStore = Depends(_get_artist_photo_store),
):
    """Remove the owner's chosen photo so automatic lookup is used again."""
    name = name.strip()[:180]
    if not name:
        raise HTTPException(status_code=400, detail="name is required")
    store.clear(name)
    return {"name": name, "artwork_url": None}


_has_artwork = album_page_sources.has_artwork


def _photo_providers(data, name):
    return {"mbid": artist_metadata.provider_id(data, name, "mbid"),
            "ytmusic": ArtistClient(_EXTERNAL_HTTP.post), "lookup": getattr(data, "artist_lookup", None)}


_QUERY_PUNCTUATION = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u2013": "-",
    "\u2014": "-",
})


def _search_query_text(value: str) -> str:
    """Fold typographic punctuation from MusicBrainz into ASCII for catalog searches."""
    return value.translate(_QUERY_PUNCTUATION)


def _fallback_album_artwork(artist: str, album: str) -> tuple[dict | None, bool]:
    """An exact-match cover from Apple Music, else Qobuz. Returns ``(result, had_error)``."""
    cached = _catalog(artist, album, None).cached("apple")
    if cached and cached.get("artwork_url"):
        return {**{k: v for k, v in cached.items() if k != "tracks"}, "image_kind": "album",
                "source": "Apple Music"}, False
    had_error = False
    query = f"{_search_query_text(artist)} {_search_query_text(album)}".strip()
    try:
        response = _EXTERNAL_HTTP.get("https://itunes.apple.com/search", params={
            "term": query, "entity": "album", "limit": 10})
        response.raise_for_status()
        found = select_apple_artwork(response.json().get("results") or [], artist, album)
        if found:
            return found, False
    except Exception:
        had_error = True
    try:
        response = _EXTERNAL_HTTP.get(
            "https://www.qobuz.com/us-en/search", params={"q": query},
            headers=_APPLE_PAGE_HEADERS, follow_redirects=True)
        response.raise_for_status()
        found = select_qobuz_artwork(parse_qobuz_albums(response.text), artist, album)
        if found:
            return found, False
    except Exception:
        had_error = True
    return None, had_error


@router.get("/api/artwork")
def album_artwork(artist: str = "", album: str = "", rgid: str = ""):
    artist = artist.strip()[:180]
    album = album.strip()[:180]
    if not artist and not album:
        raise HTTPException(status_code=400, detail="artist or album is required")

    key = (artist.casefold(), album.casefold())
    result = _artwork_cache.get_or_load(
        key, lambda: _load_album_artwork(artist, album), store_key="album-artwork:v2:" + key[0] + ":" + key[1],
        accept_stored=_has_artwork, stored_ttl=_ARTWORK_CACHE_TTL)
    rgid = rgid.strip().lower()
    if result["artwork_url"] or not (artist and album and MBID_PATTERN.fullmatch(rgid)):
        return result

    try:
        url = _archive_front_cache.get_or_load(rgid, lambda: _load_archive_front(rgid))
    except (ArchiveUnavailable, httpx.HTTPError):
        return {**result, "retryable": True}
    if not url:
        return result
    return {
        "artwork_url": url, "image_kind": "album", "source": "Cover Art Archive",
        "matched_artist": artist, "matched_album": album, "year": result.get("year"),
    }


def _load_archive_front(rgid: str) -> Loaded:
    url = cover_archive_front(lambda target, **kw: _EXTERNAL_HTTP.head(target, timeout=6.0, **kw), rgid)
    return Loaded(url, memory_ttl=_ARTWORK_CACHE_TTL if url else _ARTWORK_NEGATIVE_CACHE_TTL)


def _search_deezer_artwork(term: str):
    query = urlencode({"q": term, "limit": 12})
    return deezer_gate.search_results(_EXTERNAL_HTTP.get, "https://api.deezer.com/search/album?" + query)


def _load_album_artwork(artist: str, album: str):
    result = {"artwork_url": None, "image_kind": "album", "source": "Deezer"}
    provider_failed = False
    search_artist = _search_query_text(artist)
    search_album = _search_query_text(album)
    try:
        albums = _search_deezer_artwork(f"{search_artist} {search_album}".strip())
        result = select_album_artwork(albums, artist, album) or result
        if not result["artwork_url"] and artist and album and '"' not in search_artist + search_album:
            # The fielded search can find releases ranked outside the plain-text results;
            # filter by exact artist so tribute acts cannot match, while still allowing remasters/editions.
            albums = _search_deezer_artwork(f'artist:"{search_artist}" album:"{search_album}"')
            match = select_album_artwork(exact_artist_matches(albums, artist), artist, album)
            if match and match["artwork_url"]:
                result = match
    except Exception:
        provider_failed = True

    # Do not perform a serialized MusicBrainz lookup here: it rate-limits
    # requests and can delay artwork by several seconds. Deezer release dates
    # are shown when available; missing years must never delay the cover.
    # Deezer does not have the album (or failed): ask Apple Music, then Qobuz, for an exact match.
    if not result["artwork_url"] and artist and album:
        fallback, fallback_failed = _fallback_album_artwork(artist, album)
        if fallback:
            result = fallback
        elif fallback_failed:
            provider_failed = True

    # An artist photo is only a valid answer when no album was requested; using it
    # for a missing album made one picture appear on several albums of an artist.
    if not result["artwork_url"] and artist and not album:
        try:
            loaded_artist = album_page_sources.load_artist_image(
                _EXTERNAL_HTTP.get, artist, **_photo_providers(None, artist))
            if loaded_artist.value.get("artwork_url"):
                result = {**loaded_artist.value, "year": result.get("year")}
        except Exception:
            provider_failed = True

    found = bool(result.get("artwork_url"))
    if not found and provider_failed:
        # A provider outage or quota error must not poison the negative cache for five minutes.
        # Tell the browser this result is transient so it can retry with backoff.
        result["retryable"] = True
        return Loaded(result)
    return Loaded(result, memory_ttl=_ARTWORK_CACHE_TTL if found else _ARTWORK_NEGATIVE_CACHE_TTL, persist=found)


