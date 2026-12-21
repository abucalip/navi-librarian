"""Scheduled refresh for Discair-generated local mixes (LB-29)."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from time import time

from app.services import worker_status
from app.worker_schedule import NOT_READY
from discovery.listenbrainz_feedback import configured_hated_recordings
from discovery.local_mix_inbox import save_rediscover_edition
from discovery.search.index import SongInventoryError, build_owned_data, fetch_song_inventory
from integrations.navidrome.client import items
from integrations.navidrome.playlists import PlaylistClient, PlaylistProviderError

logger = logging.getLogger(__name__)

CADENCE_SECONDS = 7 * 24 * 60 * 60


def scheduled_edition_key(now: float) -> str:
    """Return a deterministic UTC ISO-week edition key for a scheduled local mix."""
    iso = datetime.fromtimestamp(now, tz=timezone.utc).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def refresh_once(librarian, path, *, now: float | None = None):
    """Generate and sync the scheduled Rediscover your library edition.

    Returns ``NOT_READY`` when Navidrome or its song inventory is temporarily
    unavailable or sync needs a retry; returns ``None`` when Navidrome is
    unconfigured, generation is empty (prior edition retained), or the edition
    is settled (synced, saved, unlinked, or awaiting reconciliation).
    """
    when = time() if now is None else now
    try:
        navidrome = PlaylistClient(librarian._navidrome_config())
    except ValueError:
        return None

    try:
        marker = navidrome.scan_marker()
        if marker is None:
            return NOT_READY
        owned = build_owned_data(
            generation=navidrome.target_key,
            built_at=when,
            artists=(),
            albums=(),
            songs=fetch_song_inventory(navidrome.search_songs, items),
        )
    except (PlaylistProviderError, SongInventoryError) as error:
        logger.warning("Local mix inventory failed (%s)", type(error).__name__)
        return NOT_READY

    edition_key = scheduled_edition_key(when)
    try:
        result = save_rediscover_edition(
            path,
            owned,
            edition_key=edition_key,
            now=when,
            hated=configured_hated_recordings(librarian._metadata_cache_get, librarian._discovery_settings_read),
            navidrome=navidrome,
            scan_marker=marker,
        )
    except PlaylistProviderError as error:
        logger.warning("Local mix sync failed (%s)", type(error).__name__)
        return NOT_READY
    except Exception as error:
        logger.warning("Local mix generation failed (%s)", type(error).__name__)
        return NOT_READY

    if result.state in ("synced", "saved", "unlinked", "missing", "empty"):
        if result.state == "empty":
            worker_status.outcome("idle", "Not enough songs for a new mix.")
        else:
            worker_status.outcome("done", "This week's mix is saved.")
        return None
    return NOT_READY
