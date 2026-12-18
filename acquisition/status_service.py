"""Acquisition status payloads, monitor recovery, and live slskd progress."""

import json
import threading

from acquisition import lifecycle, track_controls
from integrations.slskd import transfers


def live_download_progress(job, *, services):
    """Return live slskd progress and a delta-based speed estimate."""
    candidate = job.get("candidate") or {}
    expected_files = candidate.get("files") or []
    username = candidate.get("username")
    if not expected_files or not username:
        return None

    runtime = getattr(services.get("slskd_config"), "__self__", None)

    try:
        base_url, api_key, _ = services["slskd_config"]()
        headers = {"X-API-KEY": api_key}
        peers_by_key = {str(username).strip().casefold(): str(username)}
        for item in expected_files:
            if item.get("skipped") or item.get("unassigned"):
                continue
            override = str(item.get("peer_override") or "").strip()
            if override:
                peers_by_key.setdefault(override.casefold(), override)
        peers = list(peers_by_key.values())
        tracked_by_peer = {}
        peer_errors = 0
        for peer in peers:
            try:
                tracked_by_peer[peer] = services["download_transfer_files"](base_url, headers, peer)
            except Exception:
                tracked_by_peer[peer] = []
                peer_errors += 1
        if peer_errors == len(peers):
            raise RuntimeError("all peers failed")
    except Exception:
        retained = sum(1 for item in expected_files if item.get("retained"))
        active_total = sum(1 for item in expected_files if not item.get("skipped"))
        return {
            "available": False,
            "total_tracks": active_total,
            "remaining_tracks": max(0, active_total - retained),
            "completed_tracks": retained,
            "percent": None,
            "speed_bytes_per_second": None,
        }

    # Match each non-skipped expected track against its own owning peer so
    # multi-peer downloads aggregate byte totals and speeds accurately.
    active_expected = [item for item in expected_files if not item.get("skipped")]
    expected_by_name = {}
    tracked_by_name = {}
    peer_matched_cache = {}
    for peer_name, records in tracked_by_peer.items():
        _, matched = transfers.match_expected_transfer_records(active_expected, records)
        peer_matched_cache[peer_name.casefold()] = matched

    for item in active_expected:
        bname = track_controls.basename_key(item.get("filename"))
        if not bname:
            continue
        expected_by_name[bname] = item
        if item.get("unassigned"):
            continue
        owner_peer = str(item.get("peer_override") or username).strip().casefold()
        rec = (peer_matched_cache.get(owner_peer) or {}).get(bname)
        if rec is not None:
            tracked_by_name[bname] = rec

    progress = transfers.summarize_transfer_progress(
        expected_by_name, tracked_by_name
    )
    completed = progress["completed_tracks"]
    total_bytes = progress["total_size_bytes"]
    transferred_bytes = progress["transferred_size_bytes"]
    file_byte_snapshot = progress["file_byte_snapshot"]

    now = services["monotonic"]()
    music_key = services["music_key"]
    snapshot_key = (
        str(job.get("artist_key") or music_key(job.get("artist"))),
        str(job.get("album_key") or music_key(job.get("album"))),
        str(username).casefold(),
    )
    speed = services["progress_snapshots"].estimate(
        snapshot_key,
        file_byte_snapshot,
        now,
        transfers.estimate_transfer_speed,
    )

    percent = round(min(100.0, max(0.0, transferred_bytes / total_bytes * 100.0)), 1) if total_bytes else None
    total_tracks = len(expected_by_name)
    auto_switch_enabled = bool(
        services["auto_switch_enabled"]
        if "auto_switch_enabled" in services
        else getattr(runtime, "auto_switch_enabled", True)
    )
    tracker = services.get("slow_track_tracker") or getattr(runtime, "slow_track_tracker", None)
    on_auto_switch = services.get("on_auto_switch") or getattr(runtime, "trigger_auto_switch_async", None)
    tracks = track_controls.build_track_progress_list(
        job,
        expected_files,
        tracked_by_peer,
        now=now,
        tracker=tracker,
        auto_switch_enabled=auto_switch_enabled,
        on_auto_switch=on_auto_switch,
    )
    unassigned_count = sum(1 for item in active_expected if item.get("unassigned"))
    active_peer_list = sorted(peers, key=lambda p: (p.casefold() != str(username).casefold(), p.casefold()))
    return {
        "available": True,
        "total_tracks": total_tracks,
        "completed_tracks": min(completed, total_tracks),
        "remaining_tracks": max(0, total_tracks - completed),
        "percent": percent,
        "total_size_bytes": total_bytes if total_bytes else None,
        "remaining_size_bytes": max(0, total_bytes - transferred_bytes) if total_bytes else None,
        "speed_bytes_per_second": speed,
        "main_peer": str(username),
        "active_peers": active_peer_list,
        "multi_peer": bool(candidate.get("multi_peer") or len(active_peer_list) > 1),
        "unassigned_tracks": unassigned_count,
        "fallback_count": len(candidate.get("fallback_candidates") or []),
        "auto_switch_enabled": auto_switch_enabled,
        "auto_switch_threshold_bps": track_controls.AUTO_SWITCH_SPEED_THRESHOLD_BPS,
        "auto_switch_duration_seconds": int(track_controls.AUTO_SWITCH_SLOW_DURATION_SECONDS),
        "tracks": tracks,
    }


def get_acquisition_status(*, services):
    """Return persistent acquisition state plus best-effort live download progress."""
    jobs = services["list_jobs"]()
    active = services["active"]
    thread_factory = services.get("thread_factory", threading.Thread)
    for job in jobs:
        if job["status"] == "dismissed":
            continue
        identity = (job["artist_key"], job["album_key"])
        candidate, settings = job["candidate"], job["settings"]
        if not lifecycle.should_resume_monitor(job["status"], candidate, False):
            continue
        with services["import_lock"]:
            if identity in active:
                continue
            active.add(identity)
        try:
            thread_factory(
                target=services["watcher_entry"],
                args=(job["artist"], job["album"], candidate, settings, identity),
                name="navidrome-import-recovery",
                daemon=True,
            ).start()
        except Exception:
            with services["import_lock"]:
                active.discard(identity)
            raise
    acquisitions = []
    for job in jobs:
        if job["status"] == "dismissed":
            continue
        public_job = {
            k: v for k, v in job.items()
            if k not in {"candidate", "settings", "artist_key", "album_key"}
        }
        if job["status"] in {"downloading", "download_complete_waiting_for_folder"}:
            progress = services["live_progress"](job)
            if progress is not None:
                public_job["details"] = dict(public_job.get("details") or {})
                public_job["details"]["live_progress"] = progress
        acquisitions.append(public_job)
    return json.dumps({"ok": True, "acquisitions": acquisitions}, ensure_ascii=False, indent=2)
