"""Per-track download telemetry, slow-track auto-switch, and recovery controls."""
from __future__ import annotations

import os
import re
import threading

import httpx

from acquisition import multi_peer
from acquisition.lifecycle import queue_failure_action
from integrations.slskd import transfers

AUTO_SWITCH_SPEED_THRESHOLD_BPS = 102_400  # 100 KB/s
AUTO_SWITCH_SLOW_DURATION_SECONDS = 10.0
AUTO_SWITCH_GRACE_SECONDS = 10.0

_COMPLETED_STATES = {"succeeded", "completed"}
_ACTIVE_STATES = {"inprogress", "transferring", "downloading"}
_QUEUED_STATES = {"queued", "requested", "initializing"}


def basename_key(filename: str) -> str:
    return str(filename or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()


def parse_track_display(filename: str) -> tuple[str, str]:
    """Return (track_number, clean_title) from a remote filename."""
    base = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = os.path.splitext(base)[0]
    match = re.match(r"^\s*(\d{1,3})\s*[-._)\s]+\s*(.+)$", stem)
    if match:
        return match.group(1).zfill(2), match.group(2).strip()
    return "", stem.strip() or base


def _extract_speed_bps(item: dict) -> int:
    for key in ("averageSpeed", "speed", "bytesPerSecond"):
        val = item.get(key)
        if val is not None:
            try:
                return max(0, int(float(val)))
            except (TypeError, ValueError):
                pass
    return 0


def _extract_transferred(item: dict, size: int, is_completed: bool) -> int:
    transferred = 0
    for key in ("bytesTransferred", "bytesDownloaded", "downloadedBytes", "transferredBytes"):
        if item.get(key) is not None:
            try:
                transferred = max(0, int(item[key]))
                break
            except (TypeError, ValueError):
                pass
    if is_completed and size:
        return size
    return min(transferred, size) if size else transferred


class SlowTrackTracker:
    """Track per-track download start times and sustained <100 KB/s intervals."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._first_active: dict[tuple[str, str, str, str], float] = {}
        self._slow_since: dict[tuple[str, str, str, str], float] = {}
        self._in_flight: set[tuple[str, str, str]] = set()
        self._auto_switched: set[tuple[str, str, str]] = set()

    def observe(
        self,
        artist_key: str,
        album_key: str,
        track_id: str,
        peer: str,
        *,
        is_active: bool,
        speed_bps: int,
        now: float,
        auto_switch_enabled: bool,
    ) -> tuple[int, int | None, bool]:
        """Update slow-track timers.

        Returns (slow_seconds, auto_switch_in_seconds, should_trigger_auto_switch).
        """
        key = (artist_key, album_key, track_id, peer.casefold())
        job_track = (artist_key, album_key, track_id)
        with self._lock:
            if not is_active:
                self._slow_since.pop(key, None)
                return 0, None, False

            started = self._first_active.setdefault(key, now)
            if now - started < AUTO_SWITCH_GRACE_SECONDS:
                self._slow_since.pop(key, None)
                return 0, None, False

            if speed_bps >= AUTO_SWITCH_SPEED_THRESHOLD_BPS:
                self._slow_since.pop(key, None)
                return 0, None, False

            slow_start = self._slow_since.setdefault(key, now)
            slow_seconds = max(0, int(now - slow_start))
            remaining = max(0, int(AUTO_SWITCH_SLOW_DURATION_SECONDS - (now - slow_start)))
            should_trigger = (
                auto_switch_enabled
                and (now - slow_start) >= AUTO_SWITCH_SLOW_DURATION_SECONDS
                and job_track not in self._in_flight
                and job_track not in self._auto_switched
            )
            if should_trigger:
                self._in_flight.add(job_track)
            return slow_seconds, (remaining if auto_switch_enabled else None), should_trigger

    def finish_auto_switch(self, artist_key: str, album_key: str, track_id: str, *, succeeded: bool) -> None:
        job_track = (artist_key, album_key, track_id)
        with self._lock:
            self._in_flight.discard(job_track)
            if succeeded:
                self._auto_switched.add(job_track)

    def reset_track(self, artist_key: str, album_key: str, track_id: str) -> None:
        job_track = (artist_key, album_key, track_id)
        with self._lock:
            self._in_flight.discard(job_track)
            self._auto_switched.discard(job_track)
            for key in [k for k in self._first_active if k[:3] == job_track]:
                self._first_active.pop(key, None)
            for key in [k for k in self._slow_since if k[:3] == job_track]:
                self._slow_since.pop(key, None)


def build_track_progress_list(
    job: dict,
    expected_files: list[dict],
    tracked_by_peer: dict[str, list[dict]],
    *,
    now: float,
    tracker: SlowTrackTracker | None,
    auto_switch_enabled: bool,
    on_auto_switch=None,
) -> list[dict]:
    """Build per-track progress items and optionally trigger slow-track auto-switch."""
    candidate = job.get("candidate") or {}
    main_peer = str(candidate.get("username") or "")
    artist_key = str(job.get("artist_key") or "")
    album_key = str(job.get("album_key") or "")

    # Pre-index tracked transfers by (peer.casefold(), basename_key)
    indexed: dict[tuple[str, str], dict] = {}
    for peer_name, records in tracked_by_peer.items():
        peer_key = peer_name.casefold()
        _, matched = transfers.match_expected_transfer_records(expected_files, records)
        for name, rec in matched.items():
            indexed[(peer_key, name)] = rec

    rows: list[dict] = []
    for item in expected_files:
        filename = str(item.get("filename") or "")
        track_id = basename_key(filename)
        if not track_id:
            continue
        track_num, title = parse_track_display(filename)
        peer = str(item.get("peer_override") or main_peer)
        alt_peer = bool(item.get("peer_override") and peer.casefold() != main_peer.casefold())
        try:
            size = max(0, int(item.get("size") or 0))
        except (TypeError, ValueError):
            size = 0

        if item.get("skipped"):
            rows.append({
                "id": track_id,
                "track_number": track_num,
                "title": title,
                "filename": filename,
                "size_bytes": size,
                "transferred_bytes": 0,
                "percent": 0.0,
                "speed_bytes_per_second": 0,
                "state": "skipped",
                "raw_state": "Skipped",
                "transfer_id": None,
                "peer": peer,
                "alt_peer": alt_peer,
                "slow_seconds": 0,
                "auto_switch_in_seconds": None,
                "note": str(item.get("note") or "Skipped"),
            })
            continue

        if item.get("unassigned"):
            rows.append({
                "id": track_id,
                "track_number": track_num,
                "title": title,
                "filename": filename,
                "size_bytes": size,
                "transferred_bytes": 0,
                "percent": 0.0,
                "speed_bytes_per_second": 0,
                "state": "queued",
                "raw_state": "Pending",
                "transfer_id": None,
                "peer": "",
                "alt_peer": False,
                "slow_seconds": 0,
                "auto_switch_in_seconds": None,
                "note": str(item.get("note") or "Waiting for fastest peer"),
            })
            continue

        if item.get("retained"):
            rows.append({
                "id": track_id,
                "track_number": track_num,
                "title": title,
                "filename": filename,
                "size_bytes": size,
                "transferred_bytes": size,
                "percent": 100.0,
                "speed_bytes_per_second": 0,
                "state": "done",
                "raw_state": "Succeeded",
                "transfer_id": None,
                "peer": peer,
                "alt_peer": alt_peer,
                "slow_seconds": 0,
                "auto_switch_in_seconds": None,
                "note": str(item.get("note") or "Retained"),
            })
            continue

        rec = indexed.get((peer.casefold(), track_id)) or {}
        raw_state = str(rec.get("state") or "")
        tokens = transfers.state_tokens(raw_state)
        is_failed = bool(tokens & transfers.FAILED_TOKENS)
        is_done = bool((tokens & _COMPLETED_STATES) and not is_failed)
        is_active = bool((tokens & _ACTIVE_STATES) and not is_failed and not is_done)
        is_queued = bool((tokens & _QUEUED_STATES) and not is_failed and not is_done and not is_active)

        size = size or max(0, int(rec.get("size") or 0))
        transferred = _extract_transferred(rec, size, is_done)
        if size and transferred >= size and not is_failed:
            is_done = True
            is_active = False
        pct = round(min(100.0, max(0.0, transferred / size * 100.0)), 1) if size else (100.0 if is_done else 0.0)
        speed_bps = 0 if is_done or is_failed else _extract_speed_bps(rec)

        slow_seconds = 0
        auto_switch_in = None
        if tracker is not None:
            slow_seconds, auto_switch_in, should_trigger = tracker.observe(
                artist_key, album_key, track_id, peer,
                is_active=is_active,
                speed_bps=speed_bps,
                now=now,
                auto_switch_enabled=auto_switch_enabled,
            )
            if should_trigger and on_auto_switch is not None:
                on_auto_switch(job["artist"], job["album"], track_id)

        if is_done:
            norm_state = "done"
        elif is_failed:
            norm_state = "failed"
        elif is_active and slow_seconds > 0:
            norm_state = "slow"
        elif is_active:
            norm_state = "downloading"
        elif is_queued or not raw_state:
            norm_state = "queued"
        else:
            norm_state = "downloading"

        rows.append({
            "id": track_id,
            "track_number": track_num,
            "title": title,
            "filename": filename,
            "size_bytes": size,
            "transferred_bytes": transferred,
            "percent": pct,
            "speed_bytes_per_second": speed_bps,
            "state": norm_state,
            "raw_state": raw_state or "Queued",
            "transfer_id": rec.get("id"),
            "peer": peer,
            "alt_peer": alt_peer,
            "slow_seconds": slow_seconds,
            "auto_switch_in_seconds": auto_switch_in if norm_state == "slow" else None,
            "note": str(item.get("note") or ""),
        })
    return rows


def _find_job(runtime, artist: str, album: str) -> dict | None:
    from recommendation.music_key import music_key

    identity = (music_key(artist), music_key(album))
    for job in runtime.list_jobs():
        if (job["artist_key"], job["album_key"]) == identity:
            return job
    return None


def list_track_candidates(runtime, artist: str, album: str, track_id: str) -> dict:
    """Return ranked alternate peer candidates for a single track in an active download."""
    job = _find_job(runtime, artist, album)
    if not job or job.get("status") != "downloading":
        return {"ok": False, "error": "Active downloading job not found."}
    candidate = job.get("candidate") or {}
    files = candidate.get("files") or []
    target = next((f for f in files if basename_key(f.get("filename")) == track_id.casefold()), None)
    if not target:
        return {"ok": False, "error": "Track not found in this download."}

    current_peer = str(target.get("peer_override") or candidate.get("username") or "").casefold()
    options = []
    seen_peers = {current_peer}
    reputation = getattr(runtime, "peer_reputation", None)
    active_peers = getattr(runtime, "active_peers", None)
    job_id = f"{job.get('artist_key', '')}:{job.get('album_key', '')}"

    for peer in candidate.get("fallback_candidates") or []:
        username = str(peer.get("username") or "").strip()
        if not username or username.casefold() in seen_peers:
            continue
        if not multi_peer.are_candidates_format_compatible(candidate, peer):
            continue
        match = multi_peer.match_track_in_files(target, peer.get("files") or [])
        if not match:
            continue
        seen_peers.add(username.casefold())
        adv_speed = int(peer.get("upload_speed") or 0)
        score = reputation.score_peer(username, advertised_speed=adv_speed) if reputation is not None else None
        busy_other = active_peers.active_job_count(username, exclude_job=job_id) if active_peers is not None else 0
        options.append({
            "username": username,
            "filename": match.get("filename"),
            "size": int(match.get("size") or 0),
            "folder": str(peer.get("folder") or ""),
            "has_free_upload_slot": bool(peer.get("has_free_upload_slot", True)),
            "queue_length": int(peer.get("queue_length") or 0),
            "upload_speed": int(score.effective_speed_bps) if (score and score.observed) else adv_speed,
            "in_cooldown": bool(score.in_cooldown) if score else False,
            "busy_other_jobs": busy_other,
            "quality_summary": list(peer.get("quality_summary") or []),
        })

    options.sort(key=lambda o: (
        o["in_cooldown"],
        o["busy_other_jobs"] > 0,
        not o["has_free_upload_slot"],
        o["queue_length"],
        -o["upload_speed"],
    ))
    return {"ok": True, "track_id": track_id.casefold(), "candidates": options}


def swap_track_source(
    runtime,
    artist: str,
    album: str,
    track_id: str,
    *,
    target_username: str | None = None,
    target_filename: str | None = None,
    target_size: int | None = None,
    auto: bool = False,
    http_client=httpx,
) -> dict:
    """Cancel one track on its current peer and enqueue it from another peer."""
    track_key = track_id.casefold()
    with runtime.transition_lock:
        job = _find_job(runtime, artist, album)
        if not job or job.get("status") != "downloading":
            return {"ok": False, "error": "Active downloading job not found."}
        candidate = dict(job.get("candidate") or {})
        files = [dict(f) for f in (candidate.get("files") or [])]
        idx = next((i for i, f in enumerate(files) if basename_key(f.get("filename")) == track_key), None)
        if idx is None:
            return {"ok": False, "error": "Track not found in this download."}

        target_file = files[idx]
        old_peer = str(target_file.get("peer_override") or candidate.get("username") or "")

        options = list_track_candidates(runtime, artist, album, track_key).get("candidates", [])
        chosen = next((option for option in options
                       if (not target_username or option["username"] == target_username)
                       and (not target_filename or option["filename"] == target_filename)), None)
        if not chosen or target_file.get("retained") or not multi_peer.valid_inventory(candidate):
            return {"ok": False, "error": "No verified alternate peer available for this track."}
        target_username = chosen["username"]
        target_filename = chosen["filename"]
        target_size = chosen["size"]
        candidate.setdefault("intended_tracks", multi_peer.album_keys(files))

        base_url, api_key, _ = runtime.slskd_config()
        headers = {"X-API-KEY": api_key}
        if not multi_peer.available_on_peer(base_url, headers, target_username, target_filename,
                                            runtime.download_transfer_files):
            return {"ok": False, "error": "Alternate transfer already present or unavailable."}
        if old_peer and not target_file.get("unassigned"):
            # Guardrail: cancel and confirm before enqueueing on a new peer.
            if not multi_peer.cancel_peer_track_transfer(
                    base_url, headers, old_peer, target_file["filename"],
                    download_transfer_files=runtime.download_transfer_files, http_client=http_client):
                return {"ok": False, "error": f"Could not confirm cancellation on {old_peer}; aborted swap to avoid duplicate downloads."}

        queue_payload = [{"filename": target_filename, "size": int(target_size or target_file.get("size") or 0)}]
        uncertain = False
        try:
            transfers.queue_download_files(base_url, headers, target_username, queue_payload, http_client=http_client)
        except httpx.HTTPError as exc:
            if queue_failure_action(exc) != "uncertain":
                return {"ok": False, "error": f"Could not enqueue track on {target_username}: {type(exc).__name__}"}
            uncertain = True
        except Exception as exc:
            return {"ok": False, "error": f"Could not enqueue track on {target_username}: {type(exc).__name__}"}

        target_file["peer_override"] = target_username
        target_file["filename"] = target_filename
        if target_size:
            target_file["size"] = int(target_size)
        target_file["skipped"] = False
        target_file["unassigned"] = False
        target_file["note"] = "Auto-switched (<100 KB/s for 10s)" if auto else "Swapped source"
        if uncertain:
            target_file["note"] = "Monitoring unconfirmed queue request"
        files[idx] = target_file
        candidate["files"] = files
        peer_folders = dict(candidate.get("peer_folders") or {})
        remote_dir = str(target_filename).replace("\\", "/")
        if "/" in remote_dir:
            peer_folders[target_username.casefold()] = remote_dir.rsplit("/", 1)[0].rsplit("/", 1)[-1]
        candidate["peer_folders"] = peer_folders
        active_peers_list = list(candidate.get("active_peers") or [str(candidate.get("username") or "")])
        if all(p.casefold() != target_username.casefold() for p in active_peers_list):
            active_peers_list.append(target_username)
        candidate["active_peers"] = active_peers_list
        if target_username.casefold() != str(candidate.get("username") or "").casefold():
            candidate["multi_peer"] = True

        details = dict(job.get("details") or {})
        runtime.save_job(artist, album, "downloading", details, candidate=candidate, settings=job.get("settings"))
        if hasattr(runtime, "slow_track_tracker"):
            runtime.slow_track_tracker.reset_track(job["artist_key"], job["album_key"], track_key)
        if auto and old_peer and hasattr(runtime, "record_peer_strike"):
            runtime.record_peer_strike(artist, album, old_peer)

    return {
        "ok": True,
        "status": "swapped",
        "track_id": basename_key(target_filename),
        "peer": target_username,
        "auto": auto,
        "message": f"Switched track to {target_username}.",
    }


def retry_track(runtime, artist: str, album: str, track_id: str, *, http_client=httpx) -> dict:
    """Re-enqueue a single track on its current peer."""
    track_key = track_id.casefold()
    with runtime.transition_lock:
        job = _find_job(runtime, artist, album)
        if not job or job.get("status") != "downloading":
            return {"ok": False, "error": "Active downloading job not found."}
        candidate = dict(job.get("candidate") or {})
        files = [dict(f) for f in (candidate.get("files") or [])]
        idx = next((i for i, f in enumerate(files) if basename_key(f.get("filename")) == track_key), None)
        if idx is None:
            return {"ok": False, "error": "Track not found in this download."}

        target_file = files[idx]
        peer = str(target_file.get("peer_override") or candidate.get("username") or "")
        if not peer:
            return {"ok": False, "error": "No peer associated with this track."}

        base_url, api_key, _ = runtime.slskd_config()
        headers = {"X-API-KEY": api_key}
        if target_file.get("unassigned") and target_file.get("skipped"):
            target_file["skipped"] = False
            target_file["note"] = "Waiting for assignment"
            candidate["files"] = files
            runtime.save_job(artist, album, "downloading", dict(job.get("details") or {}),
                             candidate=candidate, settings=job.get("settings"))
            return {"ok": True, "status": "retried", "track_id": track_key, "peer": peer}
        if target_file.get("retained") or target_file.get("unassigned") or not multi_peer.available_on_peer(
                base_url, headers, peer, target_file["filename"], runtime.download_transfer_files):
            return {"ok": False, "error": "Track is already present or unavailable for retry."}
        queue_payload = [{"filename": target_file["filename"], "size": int(target_file.get("size") or 0)}]
        try:
            transfers.queue_download_files(base_url, headers, peer, queue_payload, http_client=http_client)
        except Exception as exc:
            return {"ok": False, "error": f"Could not retry track: {type(exc).__name__}"}

        target_file["skipped"] = False
        target_file["note"] = "Retried"
        files[idx] = target_file
        candidate["files"] = files
        runtime.save_job(artist, album, "downloading", dict(job.get("details") or {}), candidate=candidate, settings=job.get("settings"))
        if hasattr(runtime, "slow_track_tracker"):
            runtime.slow_track_tracker.reset_track(job["artist_key"], job["album_key"], track_key)

    return {"ok": True, "status": "retried", "track_id": track_key, "peer": peer, "message": "Track re-queued."}


def skip_track(runtime, artist: str, album: str, track_id: str, *, http_client=httpx) -> dict:
    """Cancel a single track on slskd and mark it skipped in the album inventory."""
    track_key = track_id.casefold()
    with runtime.transition_lock:
        job = _find_job(runtime, artist, album)
        if not job or job.get("status") != "downloading":
            return {"ok": False, "error": "Active downloading job not found."}
        candidate = dict(job.get("candidate") or {})
        files = [dict(f) for f in (candidate.get("files") or [])]
        idx = next((i for i, f in enumerate(files) if basename_key(f.get("filename")) == track_key), None)
        if idx is None:
            return {"ok": False, "error": "Track not found in this download."}

        target_file = files[idx]
        peer = str(target_file.get("peer_override") or candidate.get("username") or "")
        base_url, api_key, _ = runtime.slskd_config()
        headers = {"X-API-KEY": api_key}
        if peer and not target_file.get("unassigned"):
            if not multi_peer.cancel_peer_track_transfer(
                    base_url, headers, peer, target_file["filename"],
                    download_transfer_files=runtime.download_transfer_files, http_client=http_client):
                return {"ok": False, "error": "Could not confirm track cancellation."}

        target_file["skipped"] = True
        target_file["note"] = "Skipped"
        files[idx] = target_file
        candidate["files"] = files
        runtime.save_job(artist, album, "downloading", dict(job.get("details") or {}), candidate=candidate, settings=job.get("settings"))

    return {"ok": True, "status": "skipped", "track_id": track_key, "message": "Track cancelled and skipped."}
