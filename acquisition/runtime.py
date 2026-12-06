"""Shared acquisition state and dependency wiring for track and album jobs."""

import json
import sqlite3
import threading
import time
from functools import partial

import httpx

from acquisition import completion, lifecycle, multi_peer_staging, orchestration, state, track_controls
from acquisition.candidate_start import candidate_start_state
from acquisition.cleanup import clean_acquisition_source
from acquisition.import_files import import_matched_album_files
from acquisition.import_service import import_completed_source_locked
from acquisition.peer_reputation import ActivePeerRegistry, PeerReputationStore, rank_candidates
from acquisition.progress_snapshots import ProgressSnapshots
from acquisition.source_switch import switch_to_next_source_locked
from discovery import store
from integrations.slskd import search, transfers
from integrations.slskd.quality import quality_tier
from recommendation.music_key import music_key
from settings.service import slskd_config


class AcquisitionRuntime:
    """Bind both kinds of jobs to the same database and transition lock."""

    def __init__(self, *, db_path, music_dir, settings_read, settings_defaults):
        self._db_path = db_path
        self._music_dir = music_dir
        self._settings_read = settings_read
        self.settings_defaults = settings_defaults
        # Serializes dismissal with source switches and final import transitions.
        self.transition_lock = threading.RLock()
        self.active_requests = set()
        self.progress_snapshots = ProgressSnapshots()
        self.slow_track_tracker = track_controls.SlowTrackTracker()
        self.auto_switch_enabled = True
        self.multi_peer_enabled = True
        self.peer_reputation = PeerReputationStore(db_path)
        self.active_peers = ActivePeerRegistry()
        self._coordinators_lock = threading.Lock()
        self._coordinators = {}

    def register_coordinator(self, artist, album, coordinator):
        identity = (music_key(artist), music_key(album))
        with self._coordinators_lock:
            self._coordinators[identity] = coordinator

    def unregister_coordinator(self, artist, album):
        identity = (music_key(artist), music_key(album))
        with self._coordinators_lock:
            self._coordinators.pop(identity, None)

    def record_peer_strike(self, artist, album, peer, *, speed_bps=0):
        identity = (music_key(artist), music_key(album))
        with self._coordinators_lock:
            coordinator = self._coordinators.get(identity)
        if coordinator is not None:
            return coordinator.record_external_strike(peer, speed_bps=speed_bps)
        self.peer_reputation.record_slow_switch(peer, speed_bps=speed_bps)
        return False

    def rank_candidates(self, candidates, *, exclude_job=None):
        return rank_candidates(
            candidates,
            reputation=self.peer_reputation,
            active_peers=self.active_peers,
            exclude_job=exclude_job,
        )

    def trigger_auto_switch_async(self, artist, album, track_id):
        def _run():
            key_artist = music_key(artist)
            key_album = music_key(album)
            succeeded = False
            try:
                res = track_controls.swap_track_source(
                    self, artist, album, track_id, auto=True,
                )
                succeeded = bool(res.get("ok"))
            finally:
                self.slow_track_tracker.finish_auto_switch(
                    key_artist, key_album, track_id, succeeded=succeeded,
                )

        threading.Thread(
            target=_run,
            name="slskd-slow-track-autoswitch",
            daemon=True,
        ).start()

    @property
    def music_dir(self):
        return self._music_dir()

    def _state_services(self):
        path = self._db_path()
        return {
            "init": partial(store.init_discovery_db, path),
            "db_path": path,
            "music_key": music_key,
            "clock": time.time,
        }

    def list_jobs(self):
        return state.list_jobs(services=self._state_services())

    def save_job(self, artist, album, status, details=None, candidate=None, settings=None):
        return state.save_job(
            artist, album, status, details, candidate=candidate, settings=settings,
            services=self._state_services(),
        )

    def reactivate_dismissed(self, artist, album, metadata=None):
        return state.reactivate_dismissed_job(artist, album, metadata, services=self._state_services())

    def is_dismissed(self, artist, album):
        identity = (music_key(artist), music_key(album))
        return any(
            (job["artist_key"], job["album_key"]) == identity and job["status"] == "dismissed"
            for job in self.list_jobs()
        )

    def update_status(self, artist, album, status, details=None):
        path = self._db_path()
        return state.update_status(artist, album, status, details, services={
            "transition_lock": self.transition_lock,
            "is_dismissed": self.is_dismissed,
            "save_job": self.save_job,
            "music_key": music_key,
            "feedback_rows": partial(store.read_feedback_rows, path),
            "save_feedback": partial(store.save_feedback, path, music_key=music_key, now_fn=time.time),
            "clock": time.time,
        })

    def slskd_config(self):
        return slskd_config(self._settings_read)

    def request_skip(self, artist, album):
        path = self._db_path()
        return orchestration.request_skip_acquisition_source(
            artist, album,
            initialize=partial(store.init_discovery_db, path),
            transition_lock=self.transition_lock,
            connect=lambda: sqlite3.connect(path, timeout=10),
            music_key=music_key, lifecycle=lifecycle, now=time.time, json_module=json,
        )

    def skip_requested(self, artist, album):
        identity = (music_key(artist), music_key(album))
        for job in self.list_jobs():
            if (job["artist_key"], job["album_key"]) == identity:
                return bool((job.get("details") or {}).get("skip_requested"))
        return False

    @staticmethod
    def path_match_diagnostics(payload, artist, album, limit=10):
        return search.path_match_diagnostics(
            payload, artist, album, limit,
            music_key=music_key, album_path_match=search.album_path_match,
        )

    @staticmethod
    def extract_candidates(payload, artist, album, priority, expected_track_count=None):
        return search.extract_candidates(
            payload, artist, album, priority, expected_track_count,
            music_key=music_key, album_path_match=search.album_path_match,
            quality_tier=quality_tier, track_identity=partial(search.track_identity, music_key=music_key),
        )

    @staticmethod
    def download_transfer_files(base_url, headers, username):
        return transfers.download_transfer_files(base_url, headers, username, http_client=httpx)

    def candidate_start_state(self, base_url, headers, candidate, timeout=8):
        return candidate_start_state(
            base_url, headers, candidate, timeout,
            download_transfer_files=self.download_transfer_files,
            http_client=httpx, http_error_types=(httpx.HTTPError,),
            monotonic=time.monotonic, sleep=time.sleep,
        )

    def queue_candidate_unless_dismissed(self, artist, album, base_url, headers, username, files):
        return orchestration.queue_candidate_unless_dismissed(
            artist, album, transition_lock=self.transition_lock, is_dismissed=self.is_dismissed,
            queue_source=partial(transfers.queue_download_files, base_url, headers, username, files, http_client=httpx),
        )

    @staticmethod
    def inspect_completed_album(download_root, candidate):
        if multi_peer_staging.is_multi_peer_candidate(candidate):
            return multi_peer_staging.inspect_multi_peer_album(download_root, candidate)
        return completion.inspect_completed_album(
            download_root, candidate, safe_folder_name=completion.safe_folder_name,
            filename_key=completion.filename_key, match_files=completion.match_completed_album_files,
        )

    def locate_completed_album(self, download_root, candidate):
        return self.inspect_completed_album(download_root, candidate)["path"]

    def cancel_and_clean_source(self, download_root, candidate, base_url, headers, *, retained=None):
        def _clean_one(root, cand, url, hdrs, *, retained=None):
            return clean_acquisition_source(
                root, cand, url, hdrs,
                safe_folder_name=completion.safe_folder_name,
                download_transfer_files=self.download_transfer_files,
                http_client=httpx, retained=retained,
            )

        if multi_peer_staging.is_multi_peer_candidate(candidate):
            return multi_peer_staging.clean_multi_peer_sources(
                download_root, candidate, base_url, headers,
                clean_single_source=_clean_one, retained=retained,
            )
        return _clean_one(download_root, candidate, base_url, headers, retained=retained)

    def switch_source(self, artist, album, candidate, settings, download_root, headers, reason):
        switch = partial(
            switch_to_next_source_locked, artist, album, candidate, settings, download_root, headers, reason,
            get_slskd_config=self.slskd_config, lifecycle=lifecycle,
            cleanup_source=self.cancel_and_clean_source, update_status=self.update_status, http_client=httpx,
            candidate_start_state=self.candidate_start_state, save_job=self.save_job,
            list_jobs=self.list_jobs, music_key=music_key,
        )
        return orchestration.switch_source_unless_dismissed(
            artist, album, transition_lock=self.transition_lock,
            is_dismissed=self.is_dismissed, switch_source=switch,
        )

    def import_completed_source(self, artist, album, source, music_root, candidate):
        import_source = partial(
            import_completed_source_locked, artist, album, source, music_root, candidate,
            safe_folder_name=completion.safe_folder_name, update_status=self.update_status,
            import_matched_album_files=partial(
                import_matched_album_files, match_files=completion.match_completed_album_files,
            ),
            now=time.time,
        )
        return orchestration.import_source_unless_dismissed(
            artist, album, transition_lock=self.transition_lock,
            is_dismissed=self.is_dismissed, import_source=import_source,
        )
