"""Read the worker's last complete ListenBrainz feedback snapshot."""

import logging
import sqlite3

from settings.service import listenbrainz_username

logger = logging.getLogger(__name__)
_FEEDBACK_TTL_SECONDS = 30 * 24 * 60 * 60


def cache_key(username):
    return f"lb:feedback:v1:{username.casefold()}"


def hated_recordings(cache_get, username):
    try:
        snapshot = cache_get(cache_key(username), ttl_seconds=_FEEDBACK_TTL_SECONDS)
    except (OSError, sqlite3.Error, ValueError) as error:
        logger.warning("ListenBrainz feedback cache read failed (%s)", type(error).__name__)
        return frozenset()
    hated = snapshot.get("hated") if isinstance(snapshot, dict) else None
    return frozenset(mbid for mbid in hated if isinstance(mbid, str)) if isinstance(hated, list) else frozenset()


def configured_hated_recordings(cache_get, settings_read):
    if settings_read is None:
        return frozenset()
    try:
        settings = settings_read()
    except Exception as error:
        # Feedback is optional input for discovery and local mix generation.
        logger.warning("ListenBrainz feedback settings read failed (%s)", type(error).__name__)
        return frozenset()
    try:
        username = listenbrainz_username(lambda: settings)
    except ValueError:
        return frozenset()
    return hated_recordings(cache_get, username)
