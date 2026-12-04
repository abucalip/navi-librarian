"""Acquisition status payloads, monitor recovery, and live slskd progress."""

import json
import threading

from acquisition import lifecycle
from integrations.slskd import transfers


def live_download_progress(job, *, services):
    """Return live slskd progress and a delta-based speed estimate."""
    candidate = job.get("candidate") or {}
    expected_files = candidate.get("files") or []
    username = candidate.get("username")
    if not expected_files or not username:
        return None

    try:
        base_url, api_key, _ = services["slskd_config"]()
        tracked = services["download_transfer_files"](
            base_url, {"X-API-KEY": api_key}, username
        )
    except Exception:
        retained = sum(1 for item in expected_files if item.get("retained"))
        return {
            "available": False,
            "total_tracks": len(expected_files),
            "remaining_tracks": len(expected_files) - retained,
            "completed_tracks": retained,
            "percent": None,
            "speed_bytes_per_second": None,
        }

    expected_by_name, tracked_by_name = (
        transfers.match_expected_transfer_records(expected_files, tracked)
    )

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
    return {
        "available": True,
        "total_tracks": total_tracks,
        "completed_tracks": min(completed, total_tracks),
        "remaining_tracks": max(0, total_tracks - completed),
        "percent": percent,
        "total_size_bytes": total_bytes if total_bytes else None,
        "remaining_size_bytes": max(0, total_bytes - transferred_bytes) if total_bytes else None,
        "speed_bytes_per_second": speed,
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
        thread_factory(
            target=services["watcher_entry"],
            args=(job["artist"], job["album"], candidate, settings, identity),
            name="navidrome-import-recovery",
            daemon=True,
        ).start()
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
