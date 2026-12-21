"""Daily similar-artist precompute, run by the worker (efficiency W2; SEARCH_CONTRACT section 7, P3b).

``run_once`` is the worker scheduler's ``similar_precompute`` entry. It builds its own owned index for the
run, synchronously and into a local variable (the web process keeps its own index in ``app/api/search.py``),
then calls ``discovery/search/similar_precompute.run_precompute`` from the stored cursor. The index is
dropped when the run returns. Results go through the discovery list store, which the web already reads.

When the library cannot be read the run returns ``worker_schedule.NOT_READY``, so the day is not marked
done and the scheduler tries again after the entry's retry delay (30 minutes), as the old web loop did.

This module also owns the parts of the artist-page network that do not need the metadata routes
(``network_kwargs``), so the worker never imports ``app.api.metadata``.
"""
from __future__ import annotations

from pathlib import Path
import logging
import os
import resource
import sys
import time

from app import worker_schedule
from app.services import worker_status
from discovery import store as discovery_store
from discovery.identity import load_identities
from discovery.library_snapshot import build_library_snapshot
from discovery.search.index import build_owned_data, fetch_song_inventory
from discovery.search.merge import OwnedKeys
from discovery.search.network import artist_network
from discovery.search.similar_precompute import run_precompute
from integrations.keyed_artists import KeyedArtists
from integrations.ytmusic.client import ArtistClient
from intelligence.store.artist_crosswalk import load_crosswalk
from settings.service import discogs_generation, discogs_token_and_source, navidrome_generation

logger = logging.getLogger(__name__)

CURSOR = "similar-precompute-cursor"
RETRY_SECONDS = 1800.0           # the old web loop's check interval: an unusable library is retried this often


def snapshot_lists(librarian, generation, *, force=False):
    """Artists and albums from the library snapshot, keyed by Navidrome generation (SEARCH_CONTRACT 5.2)."""
    suffix = f":navidrome{generation}"

    def read(name):
        return None if force else librarian._discovery_read_list(name + suffix)

    def write(name, payload):
        librarian._discovery_write_list(name + suffix, payload)

    snapshot = build_library_snapshot(librarian.api_call, librarian.items, read, write)
    return snapshot["artists"], snapshot["albums"]


def cache_reader(librarian):
    """Reader for provider cache entries. The store wraps each entry as ``{"payload": entry, ...}``."""

    def read(name):
        stored = librarian._discovery_read_list(name)
        return stored.get("payload") if isinstance(stored, dict) else None

    return read


def network_kwargs(librarian) -> dict:
    """The artist-network arguments shared by the artist page and the precompute (cache, identity, keys)."""

    def navidrome_mbid(artist_id):
        # One read-only Navidrome call per artist; the library tags MBIDs on many artists.
        artist = librarian.api_call("getArtist", id=artist_id).get("artist", {})
        return artist.get("musicBrainzId") or None

    return {
        "keyed": KeyedArtists(),
        "ytmusic": ArtistClient(read=getattr(librarian, "_metadata_cache_get", None),
                                write=getattr(librarian, "_metadata_cache_set", None)),
        "cache_read": cache_reader(librarian),
        "cache_write": librarian._discovery_write_list,
        "navidrome_mbid": navidrome_mbid,
        "discogs_token": discogs_token_and_source(librarian._discovery_settings_read, os.environ)[0],
        "discogs_gen": discogs_generation(librarian._discovery_settings_read),
    }


def precompute_network(librarian):
    """The network for the similar section only. Popularity and the bio feed other sections, never called here."""
    return artist_network(
        popularity=lambda mbids, can_cache: {},
        bio=lambda name: None,
        **network_kwargs(librarian),
    )


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024    # bytes on macOS, KiB on Linux


def build_owned(librarian):
    """Build the owned data for one run, synchronously, or None when the library cannot be read."""
    started = time.monotonic()
    generation = navidrome_generation(librarian._discovery_settings_read)
    try:
        artists, albums = snapshot_lists(librarian, generation)
        songs = fetch_song_inventory(librarian.api_call, librarian.items)
        identities = load_identities(
            lambda prefix: discovery_store.read_prefix(librarian.DISCOVERY_DB, prefix), generation,
        )
        # Use the same verified spellings as the web index without running a provider refresh.
        directory = getattr(librarian, "DATA_DIR", None)
        crosswalk = None
        if isinstance(directory, Path):
            crosswalk = lambda gen: load_crosswalk(directory / "intelligence.sqlite3", gen)
        data = build_owned_data(generation=generation, built_at=time.time(), artists=artists,
                                albums=albums, songs=songs, identities=identities, load_crosswalk=crosswalk)
    except Exception as exc:
        # Bounded diagnostics: the error type only, never provider details.
        logger.warning("Owned index for the precompute could not be built (%s)", type(exc).__name__)
        return None
    logger.info("Owned index for the precompute: %s artists, %s songs, built in %.1f s, peak RSS %.0f MB",
                len(data.artists), data.song_count, time.monotonic() - started, _peak_rss_mb())
    return data


def read_cursor(librarian) -> int:
    """Where the last pass stopped: the position in the owned artist list (0 when missing or malformed)."""
    stored = librarian._discovery_read_list(CURSOR)
    payload = stored.get("payload") if isinstance(stored, dict) else None
    position = payload.get("next", 0) if isinstance(payload, dict) else 0
    return position if isinstance(position, int) else 0


def _report(counts, total):
    left = counts.get("not_reached", 0)
    empty = counts.get("unavailable", 0) + counts.get("failed", 0)
    detail = (f"{worker_status.count(total - left, 'artist')}: {counts.get('complete', 0):,} complete, "
              f"{counts.get('partial', 0):,} partial, {empty:,} without data.")
    if left:
        worker_status.outcome("limited", f"{detail} Stopped at the 6-hour limit.")
    else:
        worker_status.outcome("done", detail)


def run_once(librarian, stop=None):
    """One precompute pass from the stored cursor; ``NOT_READY`` when the owned library cannot be read."""
    data = build_owned(librarian)
    if data is None:
        return worker_schedule.NOT_READY
    artists = list(data.artists)
    start = read_cursor(librarian)

    def show(position):
        if artists:
            worker_status.progress(item=artists[position % len(artists)]["name"], done=position, total=len(artists))

    def advance(position):
        librarian._discovery_write_list(CURSOR, {"next": position})
        show(position)

    show(start)
    counts = run_precompute(
        artists, precompute_network(librarian), OwnedKeys(data),
        start=start, on_progress=advance, stop=stop,
    )
    _report(counts, len(artists))
    logger.info("Similar-artist precompute finished: %s", counts)
    return counts
