"""Switch peers while keeping verified completed tracks in the album inventory."""
from urllib.parse import quote

from acquisition.multi_peer import valid_inventory
from acquisition.retained_tracks import FallbackFolderOccupied, carry_files, plan_files


def switch_to_next_source_locked(
    artist, album, candidate, settings, download_root, headers, reason, *,
    get_slskd_config, lifecycle, cleanup_source, update_status, http_client,
    candidate_start_state, save_job, list_jobs, music_key,
):
    base_url, _, _ = get_slskd_config()
    fallbacks = list(candidate.get("fallback_candidates") or [])
    previous = next((job.get("details") or {} for job in list_jobs()
                     if job["artist_key"] == music_key(artist) and job["album_key"] == music_key(album)), {})
    safe_settings = {k: v for k, v in settings.items() if k not in {"api_key", "slskd_api_key"}}
    retained = []

    def stop(status, message):
        update_status(artist, album, status, {
            "source_username": candidate.get("username"), "reason": reason, "message": message,
            "retained_tracks": len(retained), "expected_folder": candidate.get("folder"),
        })

    def clean():
        retained.clear()
        return cleanup_source(download_root, candidate, base_url, headers, retained=retained)

    if "intended_tracks" in candidate:
        fallbacks = [peer for peer in fallbacks if valid_inventory(dict(
            peer, intended_tracks=candidate["intended_tracks"],
            expected_track_count=candidate.get("expected_track_count")))]
    if not fallbacks:
        stop("download_stalled_no_fallback", "No other complete eligible source is available.")
        return None
    if not clean():
        stop("source_switch_failed", "Could not safely cancel transfers or verify the previous folder.")
        return None
    if len(retained) == len(candidate["files"]):
        save_job(artist, album, "downloading", {
            "source_username": candidate["username"], "folder": candidate.get("folder"),
            "retained_tracks": len(retained), "message": "All tracks are ready to import.",
        }, candidate=candidate, settings=safe_settings)
        return candidate
    for index, peer in enumerate(fallbacks):
        if not lifecycle.fallback_candidate_is_usable(peer):
            continue
        plan = plan_files(lifecycle.normalized_candidate_files(peer), retained, candidate["files"])
        if plan is None:
            continue
        inventory, pending = plan
        monitor = dict(peer, files=inventory, fallback_candidates=fallbacks[index + 1:])
        if "intended_tracks" in candidate:
            monitor["intended_tracks"] = candidate["intended_tracks"]
            monitor["expected_track_count"] = candidate.get("expected_track_count")
            if not valid_inventory(monitor):
                continue
        details = {
            "source_username": peer["username"], "folder": peer.get("folder"),
            "file_count": len(inventory), "retained_tracks": len(retained),
            "unique_track_count": peer.get("unique_track_count"),
            "expected_track_count": peer.get("expected_track_count"),
            "quality_summary": list(peer.get("quality_summary") or []),
            "downloads_path": str(download_root), "previous_source_username": candidate["username"],
            "source_switch_reason": reason, "source_switches": int(previous.get("source_switches") or 0) + 1,
        }

        def persist():
            prepared = dict(monitor, switch_queue_pending=peer) if pending else monitor
            save_job(artist, album, "downloading", details, candidate=prepared, settings=safe_settings)

        try:
            carry_files(download_root, peer.get("folder"), retained, persist)
        except FallbackFolderOccupied as exc:
            if index + 1 < len(fallbacks):
                continue
            stop("source_switch_failed", str(exc))
            return None
        except OSError as exc:
            stop("source_switch_failed", str(exc))
            return None
        candidate = monitor
        if not pending:
            return monitor
        try:
            response = http_client.post(
                f"{base_url}/api/v0/transfers/downloads/{quote(str(peer['username']), safe='')}",
                headers=headers, json=pending, timeout=12)
            response.raise_for_status()
        except http_client.HTTPError as exc:
            details["queue_error"] = type(exc).__name__
        started = candidate_start_state(base_url, headers, dict(monitor, files=pending), timeout=8)
        if started is not False:
            if started is None:
                details["message"] = "Monitoring the fallback because its queue outcome is uncertain."
            save_job(artist, album, "downloading", details, candidate=monitor, settings=safe_settings)
            return monitor
        if not clean():
            stop("source_switch_failed", "Could not safely cancel and verify the fallback source.")
            return None
    stop("download_stalled_no_fallback", "No remaining peer could supply the missing tracks.")
    return None
