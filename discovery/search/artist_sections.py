"""Network sections of the artist page: ``bio`` and ``missing_albums`` (contract sections 3.3 and 3.8).

Identity: the owned artist's MusicBrainz MBID comes from Navidrome when the library tags it
(``getArtist``), and otherwise from an exact name match. Albums come from MusicBrainz and
Last.fm, deduplicated; the list is ordered by ListenBrainz listen counts.

Each network section runs on its own thread under one artist-page deadline. A section that has
not finished by then is reported ``deadline``; a failed one ``source_failed``.

``similar`` fuses Last.fm and ListenBrainz radio (contract section 7). Its raw records are cached
for seven days; owned filtering runs on every read.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any

from integrations.keyed_artists import ATLAS, KeyedArtists
from discovery.search.artist_facts import album_counts
from discovery.search.box_sets import box_set_ownership_index
from discovery.search.cache import (
    SIMILAR_TTL_SECONDS, provider_cache_key, read_cached, read_or_revalidate, run_noting_stale, with_fetched_at,
    write_cached,
)
from discovery.search.index import OwnedData
from discovery.search.merge import OwnedKeys, same_entity
from discovery.search.normalize import album_match_key, normalize_key
from discovery.search.query import artwork_url
from intelligence.editions.ownership import edition_awareness_enabled, edition_match
from discovery.search.providers import (
    DISCOGS_ATTRIBUTION,
    DeezerSearch,
    YouTubeMusicSearch,
    YTMUSIC,
    DiscogsSearch,
    ListenBrainzRadio,
    MusicBrainzSearch,
    ProviderError,
)
from discovery.search.runner import SEARCH_DEADLINE_SECONDS
from discovery.search.similar import DEEZER, LISTENBRAINZ, SIMILAR_LIMIT, fuse_similar
from discovery.missing_essentials import missing_essentials
from discovery.search.top_songs import top_songs

MISSING_ALBUMS_LIMIT = 50
CATALOG_LIMIT = 20
BIO_SOURCE = "wikidata"
# Tag lookups per artist page: the seed plus this many top unowned candidates (MusicBrainz is 1 req/s).
TAG_LOOKUP_LIMIT = 4
TAG_DISPLAY_LIMIT = 8
TAG_TTL_SECONDS = 30 * 24 * 60 * 60


@dataclass
class ArtistNetwork:
    """The network side of the artist page. Built per request; the limiter is shared."""

    musicbrainz: MusicBrainzSearch
    # Called with the release-group MBIDs and a ``can_cache`` check. The callable must not write
    # its results to a cache unless ``can_cache()`` is true at the moment of writing.
    popularity: Callable[[list[str], Callable[[], bool]], Mapping[str, Mapping[str, Any]]]
    bio: Callable[[str], str | Mapping[str, Any] | None]
    cache_read: Callable[[str], Any]
    cache_write: Callable[[str, Any], None]
    # Navidrome's MBID for an artist ID, or None when the library does not tag it.
    navidrome_mbid: Callable[[str], str | None] | None = None
    # Deezer's tracklist for ``(artist, album)``, supplied by the route adapter (it owns the HTTP client).
    deezer_tracks: Callable[[str, str], list[dict[str, Any]]] | None = None
    # The release year of ``(artist, album)`` from the catalogue lookups, supplied by the route adapter.
    album_year: Callable[[str, str], int | None] | None = None
    # Apple Music's editorial notes for ``(artist, album)``, supplied by the route adapter.
    album_description: Callable[[str, str], dict[str, Any]] | None = None
    # ListenBrainz radio, which needs the artist's MBID. None when the source is not wired.
    listenbrainz: ListenBrainzRadio | None = None
    # Shared 30-day cached ListenBrainz top recordings fetcher (LB-17/LB-30).
    top_recordings: Callable[..., list[dict[str, Any]] | None] | None = None
    # Deezer fallback for top songs and similar artists when ListenBrainz has no data or no MBID.
    deezer: DeezerSearch | None = None
    ytmusic: YouTubeMusicSearch | None = None
    keyed: KeyedArtists | None = None
    # Discogs styles join the shared tags when a token is saved. ``discogs_generation`` keys their cache entries.
    discogs: DiscogsSearch | None = None
    discogs_generation: int = 0
    sources: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    clock: Callable[[], float] = time.monotonic
    deadline_seconds: float = SEARCH_DEADLINE_SECONDS
    # Efficiency K2: ``submit(key, refresh)`` runs one background refresh. When set, a provider row
    # past its TTL (under ten times it) is served at once and refreshed; None keeps today's expiry.
    refresh_submit: Callable[[str, Callable[[], None]], bool] | None = None


def _cached_records(network: ArtistNetwork, key: str, fetch, remaining, cancelled, *, note_stale: bool = True):
    """Return cached records for ``key`` or fetch and cache them. Late answers are not cached.

    ``note_stale=False`` keeps a stale row out of the section's ``fetched_at`` (see ``read_or_revalidate``).
    """

    def fetch_and_store(remaining, cancelled):
        records = fetch(remaining=remaining, cancelled=cancelled)
        if remaining() > 0 and not cancelled.is_set():
            write_cached(network.cache_write, key, records, time.time())
        return records

    hit = read_or_revalidate(
        network.cache_read, key, submit=network.refresh_submit, refetch=fetch_and_store, note_stale=note_stale,
    )
    if hit is not None:
        return hit
    return fetch_and_store(remaining, cancelled)


def resolve_identity(
    network: ArtistNetwork,
    name: str,
    artist_id: str | None,
    *,
    remaining,
    cancelled,
    known_mbid: str | None = None,
) -> str | None:
    """The artist's MBID: the stored identity when known, else Navidrome's tag, else the first
    exact-name MusicBrainz match.

    The name lookup shares the search cache entry for the same name. A stale name row does not set a
    section's ``fetched_at``: the MBID is not shown, and the job that looks it up first varies.
    """
    if known_mbid:
        return known_mbid
    if network.navidrome_mbid is not None and artist_id:
        try:
            tagged = network.navidrome_mbid(artist_id)
        except Exception:
            tagged = None  # A failed tag read falls back to the name lookup.
        if tagged:
            return tagged

    key = normalize_key(name)
    records = _cached_records(
        network,
        provider_cache_key("musicbrainz", 0, key, "artist"),
        lambda remaining, cancelled: network.musicbrainz.artists(name, remaining=remaining, cancelled=cancelled),
        remaining,
        cancelled,
        note_stale=False,
    )
    for record in records:
        if record["key"] == key and record["mbid"]:
            return record["mbid"]
    return None


def _owned_match(album: dict[str, Any], owned_albums: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The owned album (an ``owned_albums`` item) a provider album describes: same release-group MBID or name+year."""
    rg = album.get("release_group_mbid")
    if rg:
        for entry in owned_albums:
            if entry.get("release_group_mbid") == rg:
                return entry
    key = album_match_key(album["name"])
    for entry in owned_albums:
        if album_match_key(entry["name"]) == key and (
            album["year"] is None or entry["year"] is None or album["year"] == entry["year"]
        ):
            return entry
    return None


def album_catalog(
    network: ArtistNetwork,
    name: str,
    artist_id: str | None,
    owned: OwnedKeys,
    owned_albums: list[dict[str, Any]],
    *,
    remaining,
    cancelled,
    progress: dict | None = None,
    known_mbid: str | None = None,
    box_set_owned: Mapping[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Every album MusicBrainz lists for this artist, plus owned albums it does not list.

    Each item has ``owned``; owned items also carry the library ``id``, ``key`` and artwork. Most
    listened first (ListenBrainz). ``progress`` receives ``items`` as soon as the album list is
    known, before popularity is looked up, so a caller that runs out of time can still return a
    partial list.
    """
    mbid = resolve_identity(
        network, name, artist_id, remaining=remaining, cancelled=cancelled, known_mbid=known_mbid,
    )
    mb_albums: list[dict[str, Any]] = []
    if mbid is not None:
        mb_albums = _cached_records(
            network,
            provider_cache_key("musicbrainz", 0, f"artist-mbid:{mbid}", "studio-albums"),
            lambda remaining, cancelled: network.musicbrainz.albums_by_artist(
                mbid, remaining=remaining, cancelled=cancelled
            ),
            remaining,
            cancelled,
        )

    unique: list[dict[str, Any]] = []
    for album in mb_albums:
        match = next((seen for seen in unique if same_entity(album, seen)), None)
        if match is None:
            unique.append({**album, "sources": [album["source"]]})
        elif album["source"] not in match["sources"]:
            match["sources"].append(album["source"])

    artist_key = normalize_key(name)
    seen_owned: set[str] = set()
    edition_aware = edition_awareness_enabled()
    for album in unique:
        album["owned_flag"] = owned.owns(album)
        if not album["owned_flag"] and box_set_owned:
            via = box_set_owned.get(album_match_key(album["name"]))
            if via is not None:
                album["owned_flag"] = True
                album["owned_via"] = via
        entry = (_owned_match(album, owned_albums) or owned.owned_album(album)) if album["owned_flag"] else None
        album["owned_entry"] = entry
        if edition_aware:
            # Display only: the owned flag above is never changed by edition information.
            album["owned_edition"] = edition_match(album, owned_albums).as_dict()
        if entry is not None:
            seen_owned.add(entry["key"])
    # Owned albums the providers do not list (live albums, compilations) still belong on the page.
    for entry in owned_albums:
        if entry["key"] not in seen_owned:
            unique.append({
                "name": entry["name"], "year": entry["year"], "release_group_mbid": None,
                "sources": ["navidrome"], "owned_entry": entry,
            })

    def shape(stats: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
        return _shape_items(unique, stats, artist=name, artist_key=artist_key)

    if progress is not None:
        progress["catalog"] = shape({})

    def can_cache() -> bool:
        return remaining() > 0 and not cancelled.is_set()

    try:
        stats = network.popularity(
            [a["release_group_mbid"] for a in unique if a["release_group_mbid"]],
            can_cache,
        )
    except Exception:
        # Popularity only orders the list and labels its source; without it the list is still valid.
        stats = {}
    return shape(stats)


ESSENTIAL_ALBUMS_LIMIT = 5
ESSENTIAL_ALBUM_MIN_PLAYCOUNT = 100
ESSENTIAL_ALBUM_MIN_LISTENERS = 25


def unowned_only(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``missing_albums`` view of a catalog: albums the library does not own."""
    keep = ("name", "year", "key", "release_group_mbid", "popularity", "popularity_source", "listeners", "sources", "essential")
    return [{k: item[k] for k in keep} for item in catalog if not item["owned"]][:MISSING_ALBUMS_LIMIT]


def missing_albums(
    network: ArtistNetwork,
    name: str,
    artist_id: str | None,
    owned: OwnedKeys,
    *,
    remaining,
    cancelled,
    progress: dict | None = None,
    known_mbid: str | None = None,
    box_set_owned: Mapping[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Albums MusicBrainz or Last.fm lists for this artist that the library does not own."""
    return unowned_only(album_catalog(
        network, name, artist_id, owned, [],
        remaining=remaining, cancelled=cancelled, progress=progress, known_mbid=known_mbid,
    ))


def _shape_items(
    albums: list[dict[str, Any]],
    stats: Mapping[str, Mapping[str, Any]],
    *,
    artist: str,
    artist_key: str,
) -> list[dict[str, Any]]:
    """Catalog items with ListenBrainz listen counts where known, most listened first."""
    items = []
    for album in albums:
        mbid_album = album["release_group_mbid"]
        # "playcount" is the total listen count; "listeners" is the number of users.
        counts = (stats.get(mbid_album) or {}) if mbid_album else {}
        listens = counts.get("playcount")
        listen_source = "listenbrainz" if listens is not None else None
        sources = list(album["sources"]) + (["listenbrainz"] if listen_source == "listenbrainz" else [])
        entry = album.get("owned_entry")
        items.append({
            "name": album["name"],
            "year": album["year"],
            "release_group_mbid": mbid_album,
            "popularity": listens,
            "listeners": counts.get("listeners"),
            "popularity_source": listen_source,
            "sources": sources,
            "rank": album.get("rank"),
            "owned": bool(album.get("owned_flag")) or entry is not None,
            "artist": artist,
            "key": entry["key"] if entry else f"{artist_key}/{normalize_key(album['name'])}",
            "id": entry.get("id") if entry else None,
            "artwork_url": (entry.get("artwork_url") or (artwork_url(entry["id"]) if entry.get("id") else None)) if entry else None,
        })
        if "owned_edition" in album:
            items[-1]["owned_edition"] = album["owned_edition"]
        if "owned_via" in album:
            items[-1]["owned_via"] = album["owned_via"]
    items.sort(key=lambda i: (
        -(i["popularity"] if i["popularity"] is not None else -1),
        i["rank"] is None,
        i["rank"] or 0,
        i["year"] is None,
        i["year"] or 0,
        i["name"].casefold(),
    ))
    return _apply_essential_albums(items)


def _is_essential_candidate(item: Mapping[str, Any]) -> bool:
    if item.get("popularity_source") != "listenbrainz":
        return False
    playcount = item.get("popularity")
    if not isinstance(playcount, int) or isinstance(playcount, bool) or playcount < ESSENTIAL_ALBUM_MIN_PLAYCOUNT:
        return False
    listeners = item.get("listeners")
    if listeners is not None and (
        not isinstance(listeners, int) or isinstance(listeners, bool) or listeners < ESSENTIAL_ALBUM_MIN_LISTENERS
    ):
        return False
    return True


def _apply_essential_albums(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark up to 5 top ListenBrainz albums as essential and place them first.

    If every qualifying essential album is already owned, the discovery intent
    does not apply and no albums are marked essential.
    """
    candidates = [item for item in items if _is_essential_candidate(item)][:ESSENTIAL_ALBUMS_LIMIT]
    essential_ids: set[int] = set()
    if candidates and not all(item.get("owned") for item in candidates):
        essential_ids = {id(item) for item in candidates}
    for item in items:
        item["essential"] = id(item) in essential_ids
    if essential_ids:
        items.sort(key=lambda i: not i["essential"])
    return items


def _tag_records(network: ArtistNetwork, key: str, fetch, *, remaining, cancelled, seed: bool):
    """``(tags, hit_deadline)`` for one tag-like lookup (MusicBrainz tags, Discogs styles).

    ``tags`` is None when the lookup failed; a failure contributes no tags and is not cached.
    ``hit_deadline`` is True when the call was rate-limited, so the section is incomplete.
    Only the seed artist's rows are served stale (K2); a candidate's expired row is a miss, as
    before, so a page of stale candidates cannot queue more lookups than it used to make.
    """

    def fetch_and_store(remaining, cancelled):
        records = fetch(remaining=remaining, cancelled=cancelled)
        if remaining() > 0 and not cancelled.is_set():
            write_cached(network.cache_write, key, records, time.time())
        return records

    if seed:
        hit = read_or_revalidate(
            network.cache_read, key, submit=network.refresh_submit, refetch=fetch_and_store,
            positive_ttl=TAG_TTL_SECONDS,
        )
    else:
        hit = read_cached(network.cache_read, key, time.time(), positive_ttl=TAG_TTL_SECONDS)
    if hit is not None:
        return {record["name"] for record in hit}, False
    try:
        records = fetch_and_store(remaining, cancelled)
    except ProviderError as exc:
        return None, exc.state == "rate_limited"
    except Exception:
        return None, False
    return {record["name"] for record in records}, False


def _tags_for(
    network: ArtistNetwork, mbid: str, *, remaining, cancelled, seed: bool = False,
) -> tuple[set[str] | None, bool]:
    """MusicBrainz tags for one MBID, as ``(tags, hit_deadline)`` (see ``_tag_records``)."""
    key = provider_cache_key("musicbrainz", 0, f"artist-tags:{mbid}", "tags")
    return _tag_records(
        network, key, lambda **budget: network.musicbrainz.artist_tags(mbid, **budget),
        remaining=remaining, cancelled=cancelled, seed=seed,
    )


def _styles_for(
    network: ArtistNetwork, name: str, *, remaining, cancelled, seed: bool = False,
) -> tuple[set[str] | None, bool]:
    """Discogs styles of one artist, as ``(styles, hit_deadline)``; same rules as ``_tags_for``."""
    if network.discogs is None:
        return set(), False
    key = provider_cache_key("discogs", network.discogs_generation, f"artist-styles:{normalize_key(name)}", "styles")
    return _tag_records(
        network, key, lambda **budget: network.discogs.artist_styles(name, **budget),
        remaining=remaining, cancelled=cancelled, seed=seed,
    )


def make_seed_tag_lookups(
    network: ArtistNetwork,
    name: str,
    *,
    remaining,
    cancelled,
) -> tuple[Callable[[str], tuple[set[str] | None, bool]], Callable[[], tuple[set[str] | None, bool]]]:
    """Per-page memoized seed tag/style lookups so ``tags`` and ``similar`` never fetch them twice concurrently."""
    tags_lock = threading.Lock()
    tags_cache: dict[str, tuple[set[str] | None, bool]] = {}
    styles_lock = threading.Lock()
    styles_cache: list[tuple[set[str] | None, bool]] = []

    def seed_tags_once(mbid: str) -> tuple[set[str] | None, bool]:
        with tags_lock:
            if mbid not in tags_cache:
                tags_cache[mbid] = _tags_for(network, mbid, remaining=remaining, cancelled=cancelled, seed=True)
            return tags_cache[mbid]

    def seed_styles_once() -> tuple[set[str] | None, bool]:
        with styles_lock:
            if not styles_cache:
                styles_cache.append(_styles_for(network, name, remaining=remaining, cancelled=cancelled, seed=True))
            return styles_cache[0]

    return seed_tags_once, seed_styles_once


def similar_items(
    network: ArtistNetwork,
    name: str,
    artist_id: str | None,
    owned: OwnedKeys,
    *,
    remaining,
    cancelled,
    known_mbid: str | None = None,
    refresh: bool = False,
    seed_tags_lookup: Callable[[str], tuple[set[str] | None, bool]] | None = None,
    seed_styles_lookup: Callable[[], tuple[set[str] | None, bool]] | None = None,
) -> dict[str, Any]:
    """The ``similar`` section object. Raises when no source produced an answer.

    A source that fails while another answers gives a partial section (``source_failed``, with
    the other source's items). Only a complete fetch is cached, so a failure is never a hit.
    Shared tags (MusicBrainz) add to the ranking; a tag lookup rate-limited or out of time makes
    the section incomplete with reason ``deadline``. ``refresh`` skips the cached records (used
    by the daily precompute).
    """
    mbid = resolve_identity(
        network, name, artist_id, remaining=remaining, cancelled=cancelled, known_mbid=known_mbid,
    )
    key = f"similar:{mbid or 'none'}:{normalize_key(name)}:deezer0:listenbrainz0"
    records = None if refresh else read_cached(
        network.cache_read, key, time.time(), positive_ttl=SIMILAR_TTL_SECONDS,
    )
    if records is None:
        records, failed, attempted = [], 0, 0
        if network.listenbrainz is not None and mbid:
            attempted += 1
            try:
                records += [
                    {"source": LISTENBRAINZ, **record}
                    for record in network.listenbrainz.similar(mbid, remaining=remaining, cancelled=cancelled)
                ]
            except Exception:
                failed += 1
        if not records and network.deezer is not None:
            attempted += 1
            try:
                records += [
                    {"source": DEEZER, **record}
                    for record in network.deezer.similar(name, remaining=remaining, cancelled=cancelled)
                ]
            except Exception:
                failed += 1
        if not records and network.ytmusic is not None:
            attempted += 1
            try:
                records += [
                    {"source": YTMUSIC, **row}
                    for row in network.ytmusic.fetch(name, "related", lookup=owned.artist_lookup,
                                                     remaining=remaining, cancelled=cancelled)
                ]
            except ProviderError:
                failed += 1
        if not records and network.keyed and network.keyed.enabled:
            attempted += 1
            result = network.keyed.fetch(name, "related", lookup=owned.artist_lookup,
                                         remaining=remaining, cancelled=cancelled, cache_only=refresh)
            if result is None:
                failed += 1
            else:
                source, rows = result
                records = [{"source": source, **row} for row in rows]
        if attempted == 0:
            return {"section": "similar", "available": False, "complete": False,
                    "reason": "source_disabled", "items": []}
        if failed == attempted:
            raise ProviderError("failed")
        complete = failed == 0
        fetched = True
    else:
        complete = True
        fetched = False

    seed_tags: set[str] = set()
    candidate_styles: dict[str, set[str]] = {}
    tags_hit_deadline = False
    if mbid:
        if seed_tags_lookup is not None:
            seed_tags, tags_hit_deadline = seed_tags_lookup(mbid)
        else:
            seed_tags, tags_hit_deadline = _tags_for(network, mbid, remaining=remaining, cancelled=cancelled, seed=True)
        seed_tags = seed_tags or set()
    if seed_styles_lookup is not None:
        seed_styles, hit = seed_styles_lookup()
    else:
        seed_styles, hit = _styles_for(network, name, remaining=remaining, cancelled=cancelled, seed=True)
    tags_hit_deadline = tags_hit_deadline or hit
    seed_styles = seed_styles or set()
    seed_tags = seed_tags | seed_styles
    candidate_tags: dict[str, set[str]] = {}
    if seed_tags:
        # Only the top unowned candidates with an MBID are looked up; the rest have no shared-tag score.
        ranked = fuse_similar(records, name, mbid, owned, limit=SIMILAR_LIMIT)
        looked_up = [
            (item["mbid"], item["name"]) for item in ranked if not item["owned"] and item["mbid"]
        ][:TAG_LOOKUP_LIMIT]
        for candidate_mbid, candidate_name in looked_up:
            tags, hit = _tags_for(network, candidate_mbid, remaining=remaining, cancelled=cancelled)
            tags_hit_deadline = tags_hit_deadline or hit
            styles, hit = _styles_for(network, candidate_name, remaining=remaining, cancelled=cancelled)
            tags_hit_deadline = tags_hit_deadline or hit
            if styles:
                candidate_styles[candidate_mbid] = styles
            combined = (tags or set()) | (styles or set())
            if combined:
                candidate_tags[candidate_mbid] = combined

    items = fuse_similar(
        records, name, mbid, owned, seed_tags=seed_tags, candidate_tags=candidate_tags,
        seed_styles=seed_styles, candidate_styles=candidate_styles,
    )
    # Commit the fetched records when every provider answered, even if a tag lookup was rate-limited:
    # tags are cached on their own and the ranking is recomputed on every request, so the records are
    # whole. A failed provider leaves the previous entry in place (contract 5.2). Without this, a gate
    # that keeps refusing tag lookups made every page fetch the records again (docs/plans/efficiency.md, M2).
    # MusicAtlas results remain request-local pending confirmation of storage terms.
    deferred = refresh and network.keyed and ATLAS in network.keyed.enabled
    cacheable = records[0]["source"] != ATLAS if records else not deferred
    if fetched and cacheable and complete and remaining() > 0 and not cancelled.is_set():
        write_cached(network.cache_write, key, records, time.time())
    if complete and not tags_hit_deadline:
        return _available("similar", "items", items)
    return {
        "section": "similar", "available": True, "complete": False,
        "reason": "source_failed" if not complete else "deadline", "items": items,
    }


def _available(name: str, payload_key: str, payload: Any) -> dict[str, Any]:
    return {"section": name, "available": True, "complete": True, "reason": None, payload_key: payload}


def _incomplete(name: str, reason: str, payload_key: str) -> dict[str, Any]:
    empty = None if payload_key in ("bio", "year", "description") else []
    return {
        "section": name, "available": False, "complete": False,
        "reason": reason, payload_key: empty,
    }


def tag_items(
    network: ArtistNetwork,
    name: str,
    artist_id: str | None,
    *,
    remaining,
    cancelled,
    known_mbid: str | None = None,
    library_genre: str | None = None,
    seed_tags_lookup: Callable[[str], tuple[set[str] | None, bool]] | None = None,
    seed_styles_lookup: Callable[[], tuple[set[str] | None, bool]] | None = None,
) -> dict[str, Any]:
    """The ``tags`` section: the artist's MusicBrainz tags and Discogs styles, library genre first."""
    mbid = resolve_identity(
        network, name, artist_id, remaining=remaining, cancelled=cancelled, known_mbid=known_mbid,
    )
    names: list[str] = [library_genre.casefold()] if library_genre else []
    incomplete = False
    if mbid:
        if seed_tags_lookup is not None:
            tags, hit = seed_tags_lookup(mbid)
        else:
            tags, hit = _tags_for(network, mbid, remaining=remaining, cancelled=cancelled, seed=True)
        incomplete = incomplete or hit
        names += sorted(tags or ())
    if seed_styles_lookup is not None:
        styles, hit = seed_styles_lookup()
    else:
        styles, hit = _styles_for(network, name, remaining=remaining, cancelled=cancelled, seed=True)
    incomplete = incomplete or hit
    names += sorted(styles or ())
    unique = list(dict.fromkeys(names))[:TAG_DISPLAY_LIMIT]
    items = [{"name": tag} for tag in unique]
    if incomplete:
        return {"section": "tags", "available": True, "complete": False, "reason": "deadline", "items": items}
    return _available("tags", "items", items)


def iter_network_sections(
    network: ArtistNetwork,
    name: str,
    artist_id: str | None,
    owned_data: OwnedData | None,
    known_mbid: str | None = None,
    owned_album_items: list[dict[str, Any]] | None = None,
    library_genre: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Run ``bio``, ``tags``, ``top_songs``, ``albums``, ``missing_albums`` and ``similar`` under one deadline.

    ``albums`` and ``missing_albums`` come from one catalog fetch. Sections are yielded as they finish.
    """
    owned = OwnedKeys(owned_data)
    cancelled = threading.Event()
    deadline_at = network.clock() + network.deadline_seconds

    def remaining() -> float:
        return deadline_at - network.clock()

    def bio_job() -> dict[str, Any]:
        result = network.bio(name)
        if isinstance(result, Mapping):
            text = result.get("bio") or result.get("text")
            source = result.get("source") or BIO_SOURCE
        else:
            # Older injected callers that return only text remain compatible.
            text, source = result, BIO_SOURCE
        if not text:
            return _available("bio", "bio", None)
        return _available("bio", "bio", {"text": text, "source": source})

    progress: dict[str, Any] = {}
    identity_lock = threading.Lock()
    identity: dict[str, str | None] = {}

    def mbid_once() -> str | None:
        """The artist's MBID, looked up once for every job (three jobs asking at once would queue behind MusicBrainz's limiter)."""
        with identity_lock:
            if "mbid" not in identity:
                identity["mbid"] = resolve_identity(
                    network, name, artist_id, remaining=remaining, cancelled=cancelled, known_mbid=known_mbid,
                )
            return identity["mbid"]

    def catalog_job() -> dict[str, Any]:
        box_owned = box_set_ownership_index(owned_data, artist_id, name) if owned_data is not None else {}
        catalog = album_catalog(
            network, name, artist_id, owned, owned_album_items or [],
            remaining=remaining, cancelled=cancelled, progress=progress, known_mbid=mbid_once(),
            box_set_owned=box_owned,
        )
        return {"albums": catalog}

    seed_tags_once, seed_styles_once = make_seed_tag_lookups(
        network, name, remaining=remaining, cancelled=cancelled,
    )

    def similar_job() -> dict[str, Any]:
        return similar_items(
            network, name, artist_id, owned,
            remaining=remaining, cancelled=cancelled, known_mbid=mbid_once(),
            seed_tags_lookup=seed_tags_once, seed_styles_lookup=seed_styles_once,
        )

    def tags_job() -> dict[str, Any]:
        return tag_items(
            network, name, artist_id,
            remaining=remaining, cancelled=cancelled, known_mbid=mbid_once(), library_genre=library_genre,
            seed_tags_lookup=seed_tags_once, seed_styles_lookup=seed_styles_once,
        )

    def top_songs_job() -> dict[str, Any]:
        return top_songs(
            network, name, artist_id, owned_data,
            mbid=mbid_once(), remaining=remaining, cancelled=cancelled,
        )

    def missing_essentials_job() -> dict[str, Any]:
        return missing_essentials(
            network, name, owned_data,
            mbid=mbid_once(), remaining=remaining, cancelled=cancelled,
        )

    jobs = {
        "bio": ("bio", bio_job),
        "top_songs": ("items", top_songs_job),
        "missing_essentials": ("items", missing_essentials_job),
        "tags": ("items", tags_job),
        "catalog": ("items", catalog_job),
        "similar": ("items", similar_job),
    }
    pool = ThreadPoolExecutor(max_workers=len(jobs))
    try:
        # Each job notes the stale rows it serves; its sections then state the oldest as ``fetched_at`` (K2).
        pending = {pool.submit(run_noting_stale, job): section for section, (_, job) in jobs.items()}
        while pending:
            done, _ = wait(set(pending), timeout=max(0.0, remaining()), return_when=FIRST_COMPLETED)
            if not done:
                # The deadline passed: every section still running is reported ``deadline``.
                for section in pending.values():
                    yield from _failed_sections(section, "deadline", jobs, progress)
                return
            for future in done:
                section = pending.pop(future)
                try:
                    result, oldest = future.result()
                except Exception:
                    yield from _failed_sections(section, "source_failed", jobs, progress)
                    continue
                if section == "catalog":
                    catalog = result["albums"]
                    albums = _available("albums", "items", catalog[:CATALOG_LIMIT])
                    counts = album_counts(catalog)
                    if counts:
                        # Index theme data list "Owned 5 of 9": provider-listed albums, owned and total.
                        albums["owned_count"], albums["album_count"] = counts
                    yield with_fetched_at(albums, oldest)
                    missing = _available("missing_albums", "items", unowned_only(catalog))
                    missing["count"] = sum(not item["owned"] for item in catalog)
                    yield with_fetched_at(missing, oldest)
                else:
                    yield with_fetched_at(result, oldest)
    finally:
        cancelled.set()
        pool.shutdown(wait=False, cancel_futures=True)


def _failed_sections(section: str, reason: str, jobs, progress) -> Iterator[dict[str, Any]]:
    """Section objects for a job that failed or ran out of time."""
    if section != "catalog":
        yield _incomplete(section, reason, jobs[section][0])
        return
    partial = progress.get("catalog") if reason == "deadline" else None
    for target in ("albums", "missing_albums"):
        if partial is None:
            yield _incomplete(target, reason, "items")
        else:
            # The list was known in time; only popularity was still pending.
            items = partial[:CATALOG_LIMIT] if target == "albums" else unowned_only(partial)
            yield {"section": target, "available": True, "complete": False, "reason": "deadline", "items": items}


def network_sections(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
    """Every network section, collected. See ``iter_network_sections`` for the streaming form."""
    return {section["section"]: section for section in iter_network_sections(*args, **kwargs)}
