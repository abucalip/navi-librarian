"""Injected acquisition watcher lifecycle; no app/MCP initialization on import."""
from contextlib import nullcontext
from pathlib import Path
import time

import httpx

from acquisition import multi_peer
from acquisition.progress_accounting import observe_progress
from integrations.slskd.transfers import FAILED_TOKENS, state_tokens


FAILED_TRACK_MAX_RETRIES = 3
FAILED_TRACK_RETRY_INTERVAL = 30
# After retries are spent, keep watching so a manual retry in the slskd UI can
# still rescue the album before the source is declared failed.
FAILED_TRACK_GRACE_SECONDS = 15 * 60


def _state_rank(value):
    tokens = state_tokens(value)
    if tokens & {"succeeded", "completed"} and not tokens & FAILED_TOKENS:
        return 3
    if tokens & FAILED_TOKENS:
        return 0
    return 2


def watch_and_import_album(artist, album, candidate, settings, *, services):
    """Poll one queued acquisition and import only a strictly verified completed folder.

    Application I/O and state transitions are injected by the legacy adapter so
    the loop can be tested without starting MCP or FastAPI.
    """
    MUSIC_DIR = services["music_dir"]
    _discovery_reconcile_interrupted_import = services["reconcile_interrupted_import"]
    _slskd_config = services["slskd_config"]
    _DISCOVERY_SETTINGS_DEFAULTS = services["settings_defaults"]
    _discovery_is_dismissed = services["is_dismissed"]
    _discovery_skip_requested = services["skip_requested"]
    _discovery_switch_to_next_source = services["switch_to_next_source"]
    _discovery_locate_completed_album = services["locate_completed_album"]
    _discovery_import_completed_source = services["import_completed_source"]
    _slskd_download_transfer_files = services["download_transfer_files"]
    _discovery_update_acquisition_status = services["update_status"]
    _discovery_inspect_completed_album = services["inspect_completed_album"]
    clock = services.get("clock", time)
    queue_files = services.get("queue_files")
    http_client = services.get("http_client", httpx)
    runtime = getattr(services.get("slskd_config"), "__self__", None)
    reputation = services.get("peer_reputation") or getattr(runtime, "peer_reputation", None)
    active_peers = services.get("active_peers") or getattr(runtime, "active_peers", None)
    save_job = services.get("save_job") or getattr(runtime, "save_job", None)
    list_jobs = services.get("list_jobs") or getattr(runtime, "list_jobs", None)
    transition_lock = getattr(runtime, "transition_lock", None) or nullcontext()

    def current_candidate():
        if list_jobs is None:
            return None
        from recommendation.music_key import music_key
        target_id = (music_key(artist), music_key(album))
        return next((j.get("candidate") for j in list_jobs()
                     if (j.get("artist_key"), j.get("album_key")) == target_id), None)

    job_id = f"{str(artist).strip().casefold()}:{str(album).strip().casefold()}"
    coordinator = services.get("multi_peer_coordinator") or multi_peer.MultiPeerCoordinator(
        reputation=reputation,
        active_peers=active_peers,
        job_id=job_id,
    )
    if runtime is not None and hasattr(runtime, "register_coordinator"):
        runtime.register_coordinator(artist, album, coordinator)

    music_root = MUSIC_DIR.expanduser()
    if _discovery_reconcile_interrupted_import(artist, album, candidate):
        if runtime is not None and hasattr(runtime, "unregister_coordinator"):
            runtime.unregister_coordinator(artist, album)
        if active_peers is not None:
            active_peers.release_job(job_id)
        return
    base_url, api_key, current_settings = _slskd_config()
    headers = {"X-API-KEY": api_key}
    download_root = Path(str(
        (current_settings or {}).get("slskd_downloads_path")
        or settings.get("slskd_downloads_path")
        or _DISCOVERY_SETTINGS_DEFAULTS["slskd_downloads_path"]
    )).expanduser()

    def _expected_maps(cand):
        active_items = [
            item for item in cand.get("files", [])
            if not item.get("skipped") and str(item.get("filename") or "").strip()
        ]
        exp_names = {
            str(item.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
            for item in active_items
        }
        exp_sizes = {
            str(item.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold():
                max(0, int(item.get("size") or 0))
            for item in active_items
        }
        return exp_names, exp_sizes

    expected, expected_sizes = _expected_maps(candidate)
    deadline = clock.monotonic() + 48 * 60 * 60
    completed_at = None
    last_progress_at = clock.monotonic()
    last_progress_bytes = 0
    stall_detected_at = None
    switch_reason = None
    if candidate.get("switch_queue_pending"):
        # The process may have stopped on either side of the slskd POST. Reuse
        # cancellation/verification before submitting this peer's missing files.
        candidate = dict(candidate)
        prepared_peer = candidate.pop("switch_queue_pending")
        candidate["fallback_candidates"] = [prepared_peer, *candidate.get("fallback_candidates", [])]
        switch_reason = "resume_source_switch"
    source_switches = 0
    retry_attempts = {}
    last_retry_at = None
    try:
        while clock.monotonic() < deadline:
            try:
                if _discovery_is_dismissed(artist, album):
                    return
                if list_jobs is not None:
                    try:
                        persisted = current_candidate()
                        if isinstance(persisted, dict) and persisted.get("files"):
                            candidate = persisted
                            expected, expected_sizes = _expected_maps(candidate)
                    except Exception:
                        pass
                if active_peers is not None:
                    job_peers = {str(candidate.get("username") or "")}
                    for item in candidate.get("files") or []:
                        if not item.get("skipped") and not item.get("unassigned") and item.get("peer_override"):
                            job_peers.add(str(item["peer_override"]))
                    active_peers.set_job_peers(job_id, job_peers)
                if switch_reason or _discovery_skip_requested(artist, album):
                    next_candidate = _discovery_switch_to_next_source(
                        artist, album, candidate, settings, download_root, headers, switch_reason or "manual_skip"
                    )
                    if next_candidate is None:
                        return
                    switch_reason = None
                    candidate = next_candidate
                    expected, expected_sizes = _expected_maps(candidate)
                    last_progress_at = clock.monotonic()
                    last_progress_bytes = 0
                    stall_detected_at = None
                    completed_at = None
                    source_switches += 1
                    retry_attempts, last_retry_at = {}, None
                    continue
                # Filesystem completion is authoritative: slskd may prune successful
                # transfer records before this watcher polls them again.
                source = _discovery_locate_completed_album(download_root, candidate)
                if source is not None:
                    result = _discovery_import_completed_source(
                        artist, album, source, music_root, candidate
                    )
                    if result in {"dismissed", "failed", "imported"}:
                        return

                poll_peers = {str(candidate["username"])}
                for item in candidate.get("files", []):
                    override = str(item.get("peer_override") or "").strip()
                    if override and not item.get("skipped") and not item.get("unassigned"):
                        poll_peers.add(override)
                tracked_by_peer = {}
                for peer_name in poll_peers:
                    tracked_by_peer[peer_name] = _slskd_download_transfer_files(
                        base_url, headers, peer_name
                    )

                # Run multi-peer automation (work-stealing, auto-repair, queue-stall, demotion, stragglers).
                now_mono = clock.monotonic()
                if queue_files is not None:
                    planned_actions = coordinator.plan_actions(
                        candidate, tracked_by_peer, now=now_mono
                    )
                    if planned_actions:
                        # Manual swaps and slow-track automation use the same lock.
                        # Discard plans computed against an obsolete ownership snapshot.
                        with transition_lock:
                            if _discovery_is_dismissed(artist, album):
                                return
                            if list_jobs is not None and current_candidate() != candidate:
                                continue
                            updated_cand, applied = multi_peer.apply_coordinator_actions(
                                candidate,
                                planned_actions,
                                base_url=base_url,
                                headers=headers,
                                download_transfer_files=_slskd_download_transfer_files,
                                queue_files=queue_files,
                                http_client=http_client,
                            )
                            if applied:
                                candidate = updated_cand
                                expected, expected_sizes = _expected_maps(candidate)
                                if save_job is not None:
                                    save_job(
                                        artist, album, "downloading",
                                        {
                                            "source_username": candidate.get("username"),
                                            "active_peers": list(candidate.get("active_peers") or [candidate.get("username")]),
                                            "multi_peer": bool(candidate.get("multi_peer")),
                                            "folder": candidate.get("folder"),
                                            "quality_summary": list(candidate.get("quality_summary") or []),
                                        },
                                        candidate=candidate,
                                        settings=settings,
                                    )
                                continue

                matching_by_name = {}
                for file in candidate.get("files", []):
                    if file.get("skipped") or file.get("unassigned"):
                        continue
                    name = str(file.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
                    if file.get("retained"):
                        matching_by_name[name] = {"state": "Succeeded"}
                        continue
                    owner = str(file.get("peer_override") or "").strip() or str(candidate["username"])
                    for item in tracked_by_peer.get(owner) or []:
                        item_name = str(item.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
                        if item_name != name:
                            continue
                        previous = matching_by_name.get(name)
                        # Prefer completed, then live, then failed records so a retried
                        # track is not masked by its stale errored predecessor.
                        if previous is None or (
                            _state_rank(item.get("state")) >= _state_rank(previous.get("state"))
                        ):
                            matching_by_name[name] = item

                states = {
                    str(item.get("state") or "").replace("_", "").casefold()
                    for item in matching_by_name.values()
                }
                current_bytes = 0
                for item in matching_by_name.values():
                    for key in ("bytesTransferred", "bytesDownloaded", "downloadedBytes", "transferredBytes"):
                        try:
                            if item.get(key) is not None:
                                current_bytes += max(0, int(item[key]))
                                break
                        except (TypeError, ValueError):
                            pass
                progress = observe_progress(
                    current_bytes, last_progress_bytes, last_progress_at,
                    stall_detected_at, now_mono,
                )
                last_progress_bytes = progress["last_progress_bytes"]
                last_progress_at = progress["last_progress_at"]
                stall_detected_at = progress["stall_detected_at"]
                stalled_for = progress["stalled_for"]
                failed_names = sorted(
                    name for name, item in matching_by_name.items()
                    if state_tokens(item.get("state")) & FAILED_TOKENS
                )
                if failed_names:
                    now = clock.monotonic()
                    retryable = [n for n in failed_names
                                 if retry_attempts.get(n, 0) < FAILED_TRACK_MAX_RETRIES]
                    if (retryable and queue_files is not None and (
                            last_retry_at is None
                            or now - last_retry_at >= FAILED_TRACK_RETRY_INTERVAL)):
                        files_by_peer = {}
                        for item in candidate.get("files", []):
                            bname = str(item.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
                            if bname in retryable and not item.get("skipped") and not item.get("unassigned"):
                                owner = str(item.get("peer_override") or candidate["username"])
                                files_by_peer.setdefault(owner, []).append(item)
                        last_retry_at = now
                        for name in retryable:
                            retry_attempts[name] = retry_attempts.get(name, 0) + 1
                        retried_count = 0
                        for owner, owner_files in files_by_peer.items():
                            retried_count += len(owner_files)
                            try:
                                with transition_lock:
                                    if _discovery_is_dismissed(artist, album):
                                        return
                                    if list_jobs is not None and current_candidate() != candidate:
                                        continue
                                    retry_files = [
                                        {"filename": f["filename"], "size": f["size"]}
                                        for f in owner_files if multi_peer.available_on_peer(
                                            base_url, headers, owner, f["filename"], _slskd_download_transfer_files)
                                    ]
                                    if retry_files:
                                        queue_files(base_url, headers, owner, retry_files)
                            except Exception:
                                pass  # counted as an attempt; the next poll re-evaluates
                        _discovery_update_acquisition_status(artist, album, "downloading", {
                            "source_username": candidate.get("username"),
                            "folder": candidate.get("folder"),
                            "quality_summary": list(candidate.get("quality_summary") or []),
                            "failed_tracks": failed_names,
                            "track_retries": dict(retry_attempts),
                            "message": f"Retrying {retried_count} failed track(s) from the same source.",
                        })
                    elif (not retryable or queue_files is None) and (
                            last_retry_at is None
                            or now - last_retry_at >= FAILED_TRACK_GRACE_SECONDS):
                        if candidate.get("fallback_candidates"):
                            switch_reason = "failed_tracks"
                            continue
                        _discovery_update_acquisition_status(artist, album, "download_failed", {
                            "source_username": candidate["username"],
                            "states": sorted(states),
                            "failed_tracks": failed_names,
                        })
                        return
                    # Allow same-peer retries their grace period.
                    stalled_for = 0
                if (stalled_for >= 120 and candidate.get("fallback_candidates")
                        and not (expected == matching_by_name.keys() and all(
                            _state_rank(item.get("state")) == 3 for item in matching_by_name.values()))):
                    if stall_detected_at is None:
                        stall_detected_at = clock.time()
                        _discovery_update_acquisition_status(artist, album, "downloading", {
                            "source_username": candidate.get("username"),
                            "folder": candidate.get("folder"),
                            "quality_summary": list(candidate.get("quality_summary") or []),
                            "zero_progress_seconds": int(stalled_for),
                            "stall_detected_at": stall_detected_at,
                            "skip_countdown_seconds": 15,
                            "fallback_count": len(candidate.get("fallback_candidates") or []),
                            "source_switches": source_switches,
                            "message": "No download progress for 2 minutes. Switching automatically in 15 seconds unless skipped manually.",
                        })
                    skip_requested = _discovery_skip_requested(artist, album)
                    if skip_requested or clock.time() - stall_detected_at >= 15:
                        switch_reason = "manual_skip" if skip_requested else "zero_progress_timeout"
                        continue
                # Byte counters can reach the advertised file sizes before slskd
                # switches transfers to succeeded/completed. Use them as completion
                # evidence too, while still requiring the files on disk before import.
                has_unassigned = any(
                    item.get("unassigned") and not item.get("skipped")
                    for item in candidate.get("files", [])
                )
                all_transfers_complete = bool(expected) and not has_unassigned and all(
                    name in matching_by_name and (
                        _state_rank(matching_by_name[name].get("state")) == 3
                        or (
                            expected_sizes.get(name, 0) > 0
                            and any(
                                matching_by_name[name].get(key) is not None
                                and str(matching_by_name[name][key]).isdigit()
                                and int(matching_by_name[name][key]) >= expected_sizes[name]
                                for key in ("bytesTransferred", "bytesDownloaded", "downloadedBytes", "transferredBytes")
                            )
                        )
                    )
                    for name in expected
                )
                if all_transfers_complete:
                    completed_at = completed_at or clock.monotonic()
                    folder_inspection = _discovery_inspect_completed_album(download_root, candidate)
                    source = folder_inspection["path"]
                    if source is None:
                        _discovery_update_acquisition_status(artist, album, "download_complete_waiting_for_folder", {
                            "source_username": candidate["username"],
                            "downloads_path": str(download_root),
                            "downloads_path_available": download_root.is_dir(),
                            "expected_folder": candidate.get("folder"),
                            "expected_files": len(expected),
                            "matched_transfer_records": len(matching_by_name),
                            "transfer_states": sorted(states),
                            "completion_evidence": "transfer byte counters or terminal states",
                            **folder_inspection["diagnostics"],
                        })
                    else:
                        result = _discovery_import_completed_source(
                            artist, album, source, music_root, candidate
                        )
                        if result in {"dismissed", "failed", "imported"}:
                            return
                    # Keep looking for the local SMB/NFS-visible folder for up to six hours.
                    if clock.monotonic() - completed_at > 6 * 60 * 60:
                        _discovery_update_acquisition_status(artist, album, "download_complete_move_failed", {
                            "downloads_path": str(download_root),
                            "folder": candidate.get("folder"),
                        })
                        return
            except Exception as exc:
                # Preserve the actual failure reason so recurring monitor errors can
                # be diagnosed from acquisition status without attaching a debugger.
                _discovery_update_acquisition_status(artist, album, "monitor_error", {
                    "error": type(exc).__name__,
                    "error_message": str(exc)[:500],
                })
            clock.sleep(2)
        _discovery_update_acquisition_status(artist, album, "monitor_timeout", {
            "source_username": candidate["username"]
        })
    finally:
        if runtime is not None and hasattr(runtime, "unregister_coordinator"):
            runtime.unregister_coordinator(artist, album)
        if active_peers is not None:
            active_peers.release_job(job_id)
