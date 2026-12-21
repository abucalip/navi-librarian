"""Worker entry point for deferred Navidrome export of completed saved radio mixes."""

from contextlib import closing
from time import monotonic, time

from app.services import worker_status
from app.worker_schedule import NOT_READY
from discovery.radio_mixes import materialize_ready_mixes
from discovery.search.index import SongInventoryError, build_owned_data, fetch_song_inventory
from integrations.navidrome.client import items
from integrations.navidrome.playlists import PlaylistClient, PlaylistProviderError
from intelligence.store import open_readonly
from intelligence.store.radio_mixes import list_auto_export_preview_ids


class RadioMixFinalizer:
    """Watch Navidrome scan markers and export saved mixes once every track is owned."""

    def __init__(self, store_path, *, max_idle_seconds=float("inf")):
        self._store_path = store_path
        self._checkpoint = None
        self._verified_at = 0.0
        self._max_idle_seconds = max_idle_seconds

    def run_once(self, librarian, navidrome: PlaylistClient, *, worker_refresh: bool = False):
        """Check collecting mixes after a scan change; retry incomplete passes."""
        with closing(open_readonly(self._store_path)) as db:
            pending_ids = list_auto_export_preview_ids(db, navidrome.target_key)
        if not pending_ids:
            self._checkpoint = None
            worker_status.outcome("idle", "No saved mixes are waiting.")
            return None

        try:
            marker = navidrome.scan_marker()
            if marker is None:
                return NOT_READY
            checkpoint = (navidrome.target_key, marker, pending_ids)
            if (not worker_refresh and checkpoint == self._checkpoint
                    and monotonic() - self._verified_at < self._max_idle_seconds):
                worker_status.outcome("idle", "No library change since the last check.")
                return None

            self._checkpoint = None
            songs = fetch_song_inventory(navidrome.search_songs, items)
            owned = build_owned_data(
                generation=navidrome.target_key, built_at=time(), artists=(), albums=(), songs=songs,
            )
            if not materialize_ready_mixes(librarian, self._store_path, navidrome, owned, scan_marker=marker):
                return NOT_READY
        except (PlaylistProviderError, SongInventoryError):
            return NOT_READY

        self._checkpoint = checkpoint
        self._verified_at = monotonic()
        worker_status.outcome("done", "Checked the saved mixes against your library.")
        return None
