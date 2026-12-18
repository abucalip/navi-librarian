"""Get a single song: search, queue, watch, import and dismiss (D-016: outside the server).

Track and album jobs share the acquisition runtime's database and transition lock.
A song is one row of the acquisition table whose "album" is a synthetic name
(``track_job_album``) so every album job keeps its own identity; the row's details carry
``kind: "track"`` and the real album and title. Its candidate stores the file under
``track_file``, never ``files``, so the album watcher's restart recovery never claims it.

The policy is the owner's: the best file is chosen automatically, the song goes to the folder
the library already uses for its album (a new ``<artist>/<album>`` only when there is none),
and dismissing a song removes only its own download. See docs/archive/completed/ALBUM_PAGE_REDESIGN_PROPOSAL.md.
"""
from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import Any
from unicodedata import normalize

import httpx

from acquisition import completion, track_search
from acquisition.completion import filename_key, match_completed_album_files, safe_folder_name
from acquisition.lifecycle import queue_failure_action
from acquisition.import_hooks import notify_imported
from app.services.metadata_editor import normalize_album_dir_mbids
from acquisition.progress_accounting import observe_progress
from acquisition.track_destination import DestinationError, plan_destination
from acquisition.track_import import destination_filename, file_evidence, import_track_file, remove_published_source
from integrations.slskd import transfers
from integrations.slskd.quality import quality_tier
from integrations.slskd.search import album_path_match
from integrations.slskd.search_polling import collect_search_responses
from recommendation.music_key import music_key

KIND = "track"
FAILED_TOKENS = transfers.FAILED_TOKENS
DONE_TOKENS = {"succeeded", "completed"}
RETRY_LIMIT = 3
RETRY_INTERVAL_SECONDS = 30
FAILED_GRACE_SECONDS = 15 * 60
STALL_SECONDS = 5 * 60
WATCH_SECONDS = 48 * 60 * 60
MAX_FALLBACKS = 4
RESUMABLE = frozenset({"downloading", "download_complete_waiting_for_folder", "monitor_error"})
INBOX_BLOCKING = RESUMABLE | {"monitor_timeout", "source_switch_failed", "importing", "imported"}
# Nothing was downloaded in these states, so dismissing has no file to remove.
FILELESS = frozenset({"no_matches", "queue_failed", "settings_required", "slskd_error", "imported"})

_ACTIVE_LOCK = threading.Lock()
_ACTIVE: set[tuple[str, str]] = set()


def track_job_album(album: str, title: str) -> str:
    """The acquisition row's album name for one song of an album."""
    return f"{title} (song on {album})"


def _basename(value: Any) -> str:
    return str(value or "").replace("\\", "/").rsplit("/", 1)[-1]


def _context(job: dict[str, Any]) -> dict[str, Any]:
    details = job.get("details") or {}
    return {
        "artist": job["artist"], "job_album": job["album"],
        "album": details.get("album_name") or "", "title": details.get("track_title") or "",
        "track_number": details.get("track_number"), "year": details.get("year"),
        "inbox_source": details.get("inbox_source"), "recording_mbid": details.get("recording_mbid"),
    }


def _is_track(job: dict[str, Any]) -> bool:
    return (job.get("details") or {}).get("kind") == KIND


def _same_track(job, ctx):
    def label(value):
        return " ".join(normalize("NFC", value).casefold().split())

    saved = _context(job)
    saved_mbid, requested_mbid = saved["recording_mbid"], ctx["recording_mbid"]
    return (_is_track(job) and not (saved_mbid and requested_mbid and saved_mbid != requested_mbid)
            and all(label(saved[key]) == label(ctx[key]) for key in ("artist", "album", "title")))


def inbox_download_job(runtime, source):
    """Find a saved Inbox job that still owns the download or completed import."""
    return next((
        _context(job) for job in runtime.list_jobs()
        if job["status"] in INBOX_BLOCKING and _is_track(job)
        and job["details"].get("inbox_source") == source
    ), None)


def _find_job(runtime: Any, artist: str, job_album: str) -> dict[str, Any] | None:
    identity = (music_key(artist), music_key(job_album))
    return next((job for job in runtime.list_jobs()
                 if (job["artist_key"], job["album_key"]) == identity), None)


def _details(ctx: dict[str, Any], candidate: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    """Every status write carries the song's identity, because a write replaces the details."""
    details: dict[str, Any] = {
        "kind": KIND, "album_name": ctx["album"], "track_title": ctx["title"],
        "track_number": ctx.get("track_number"), "year": ctx.get("year"),
    }
    if ctx.get("inbox_source"):
        details.update(inbox_source=ctx["inbox_source"], recording_mbid=ctx["recording_mbid"])
    if candidate:
        file = candidate.get("track_file") or {}
        details.update({
            "source_username": candidate.get("username"), "folder": candidate.get("folder"),
            "file_name": _basename(file.get("filename")), "file_size": file.get("size"),
            "file_count": 1, "quality_summary": list(candidate.get("quality_summary") or []),
            "fallback_count": len(candidate.get("fallback_candidates") or []),
        })
    details.update(extra)
    return details


def _status(runtime: Any, ctx: dict[str, Any], status: str, candidate=None, **extra: Any) -> bool:
    return runtime.update_status(
        ctx["artist"], ctx["job_album"], status, _details(ctx, candidate, **extra),
    )


def _as_album_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """The one-file shape the shared slskd start, cleanup and folder-inspection helpers read."""
    return {
        "username": candidate["username"], "folder": candidate.get("folder") or "",
        "files": [dict(candidate["track_file"])],
        "quality_summary": list(candidate.get("quality_summary") or []),
    }


def _candidate_record(found: dict[str, Any]) -> dict[str, Any]:
    return {
        "username": found["username"], "folder": found["folder"],
        "track_file": {"filename": found["filename"], "size": found["size"]},
        "quality_summary": [found["quality_tier"]], "upload_speed": found["upload_speed"],
    }


# ---- request -------------------------------------------------------------------------------

def request_track(
    runtime: Any, artist: str, album: str, title: str,
    track_number: int | None = None, year: Any = None, metadata: dict[str, Any] | None = None,
    *, inbox_source: str | None = None, recording_mbid: str | None = None,
) -> dict[str, Any]:
    """Search slskd for one song and start downloading the best clear match."""
    artist, album, title = artist.strip(), album.strip(), title.strip()
    if not artist or not album or not title:
        return {"ok": False, "error": "Artist, album and title are required."}
    ctx = {"artist": artist, "job_album": track_job_album(album, title), "album": album,
           "title": title, "track_number": track_number, "year": year,
           "inbox_source": inbox_source, "recording_mbid": recording_mbid}
    metadata = dict(metadata or {})
    identity = (music_key(artist), music_key(ctx["job_album"]))
    lock = runtime.transition_lock
    reply = {"artist": artist, "album": ctx["job_album"]}

    with lock:
        if inbox_source and (existing := _find_job(runtime, artist, ctx["job_album"])):
            if not _same_track(existing, ctx):
                return {**reply, "ok": False, "status": "identity_conflict",
                        "message": "A different acquisition already uses this job key."}
            if existing["status"] in INBOX_BLOCKING - {"downloading", "importing", "imported"}:
                return {**reply, "ok": False, "status": "already_in_progress",
                        "message": "Check the existing download before requesting another copy."}
        if runtime.is_dismissed(artist, ctx["job_album"]) and not \
                runtime.reactivate_dismissed(artist, ctx["job_album"], metadata):
            return {**reply, "ok": False, "status": "dismissed", "message": (
                "This song is still dismissed and could not be safely reopened. Refresh Acquisitions.")}
        job = _find_job(runtime, artist, ctx["job_album"])
        status = (job or {}).get("status")
        if status in {"importing", "imported"}:
            return {**reply, "ok": False, "status": status,
                    "message": "This song is already being imported or is in the library."}
        with _ACTIVE_LOCK:
            watching = identity in _ACTIVE
        if watching or status == "downloading" or identity in runtime.active_requests:
            if status == "downloading" and not watching and (job["candidate"] or {}).get("track_file"):
                _spawn(runtime, _context(job), job["candidate"], job["settings"])
                return {**reply, "ok": True, "status": "recovery_started",
                        "message": "Resumed monitoring the saved download."}
            return {**reply, "ok": False, "status": "already_in_progress",
                    "message": "A request or download is already active for this song."}
        runtime.active_requests.add(identity)
    try:
        return _search_and_queue(runtime, ctx, metadata, reply)
    finally:
        with lock:
            runtime.active_requests.discard(identity)


def _search_and_queue(runtime: Any, ctx: dict[str, Any], metadata: dict[str, Any], reply: dict[str, Any]) -> dict[str, Any]:
    artist, album, title, job_album = ctx["artist"], ctx["album"], ctx["title"], ctx["job_album"]
    try:
        base_url, api_key, settings = runtime.slskd_config()
    except ValueError as exc:
        _status(runtime, ctx, "settings_required", message=str(exc), metadata=metadata)
        return {**reply, "ok": False, "status": "settings_required", "message": str(exc)}
    headers = {"X-API-KEY": api_key}
    priority = settings.get("quality_priority", runtime.settings_defaults["quality_priority"])
    try:
        from integrations.slskd.search import response_items

        def extract(payload):
            return track_search.extract_track_candidates(
                payload, artist, album, title, priority,
                music_key=music_key, album_path_match=album_path_match,
                quality_tier=quality_tier,
            )

        search = collect_search_responses(
            track_search.track_search_queries(artist, title, album), base_url, headers,
            http_client=httpx, monotonic=time.monotonic, sleep=time.sleep,
            new_search_id=lambda: str(uuid.uuid4()), response_items=response_items,
            has_match=extract,
        )
        found = extract(list(search["payload_by_peer"].values()))
        if not found:
            message = ("No single file clearly matching this song was found. "
                       "You can try again later.")
            _status(runtime, ctx, "no_matches", message=message, metadata=metadata,
                    search_queries_attempted=search["search_attempts"],
                    peer_responses_seen=len(search["payload_by_peer"]))
            return {**reply, "ok": True, "status": "no_matches", "message": message}

        if hasattr(runtime, "rank_candidates"):
            found = runtime.rank_candidates(
                found,
                exclude_job=f"{artist.strip().casefold()}:{job_album.strip().casefold()}",
            )
        records = [_candidate_record(item) for item in found]
        failures: list[dict[str, Any]] = []
        for index, record in enumerate(records[:10]):
            record["fallback_candidates"] = records[index + 1:index + 1 + MAX_FALLBACKS]
            file = [dict(record["track_file"])]
            try:
                queued = runtime.queue_candidate_unless_dismissed(
                    artist, job_album, base_url, headers, record["username"], file)
                if queued is None:
                    return {**reply, "ok": False, "status": "dismissed",
                            "message": "This song was dismissed before a source could be queued."}
            except httpx.HTTPError as exc:
                action = queue_failure_action(exc)
                code = getattr(getattr(exc, "response", None), "status_code", None)
                if action == "retry_source":
                    failures.append({"username": record["username"], "http_status": code})
                    continue
                if action == "fatal":
                    message = (f"slskd rejected the queue request with HTTP {code}; "
                               "check the API key and its permissions.")
                    _status(runtime, ctx, "slskd_error", message=message, metadata=metadata)
                    return {**reply, "ok": False, "status": "slskd_error", "message": message}
                _start(runtime, ctx, record, settings, metadata)
                return {**reply, "ok": True, "status": "queued_unconfirmed", "message": (
                    "The queue request returned an HTTP error, so its outcome is uncertain. "
                    "Monitoring this source before trying another.")}
            except (ValueError, TypeError):
                failures.append({"username": record["username"], "error": "invalid"})
                continue

            started = runtime.candidate_start_state(
                base_url, headers, _as_album_candidate(record), timeout=8)
            if started is False:
                download_root = Path(str(settings.get("slskd_downloads_path")
                                         or runtime.settings_defaults["slskd_downloads_path"])).expanduser()
                if not runtime.cancel_and_clean_source(
                        download_root, _as_album_candidate(record), base_url, headers):
                    message = ("The first source did not start, and cleanup could not be confirmed. "
                               "Check the acquisition status before retrying.")
                    with runtime.transition_lock:
                        if not runtime.is_dismissed(artist, job_album):
                            runtime.save_job(
                                artist, job_album, "source_switch_failed",
                                _details(ctx, record, message=message, metadata=metadata),
                                candidate=record, settings=_safe_settings(settings))
                    return {**reply, "ok": False, "status": "source_switch_failed", "message": message}
                failures.append({"username": record["username"], "error": "download_did_not_start"})
                continue
            _start(runtime, ctx, record, settings, metadata)
            return {**reply, "ok": True, "status": "queued" if started else "queued_unconfirmed",
                    "source_username": record["username"],
                    "message": "Download started. The song will be moved into the music library when it finishes."}

        message = "None of the matching sources started a download. Check slskd and try again."
        _status(runtime, ctx, "queue_failed", message=message, attempts=failures, metadata=metadata)
        return {**reply, "ok": False, "status": "queue_failed", "message": message}
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        message = f"slskd request failed: {type(exc).__name__}"
        _status(runtime, ctx, "slskd_error", message=message, detail=str(exc)[:300], metadata=metadata)
        return {**reply, "ok": False, "status": "slskd_error", "message": message}


# ---- watcher -------------------------------------------------------------------------------

def _safe_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in (settings or {}).items() if key not in {"slskd_api_key", "api_key"}}


def _start(runtime: Any, ctx: dict[str, Any], candidate: dict[str, Any], settings: dict[str, Any], metadata=None) -> bool:
    """Persist the queued download, then watch it. False when dismissed or already watched."""
    identity = (music_key(ctx["artist"]), music_key(ctx["job_album"]))
    with runtime.transition_lock:
        if runtime.is_dismissed(ctx["artist"], ctx["job_album"]):
            return False
        with _ACTIVE_LOCK:
            if identity in _ACTIVE:
                return False
        extra = {"metadata": dict(metadata)} if isinstance(metadata, dict) else {}
        runtime.save_job(
            ctx["artist"], ctx["job_album"], "downloading", _details(ctx, candidate, **extra),
            candidate=candidate, settings=_safe_settings(settings))
    return _spawn(runtime, ctx, candidate, settings)


def _spawn(runtime: Any, ctx: dict[str, Any], candidate: dict[str, Any], settings: dict[str, Any]) -> bool:
    identity = (music_key(ctx["artist"]), music_key(ctx["job_album"]))
    with _ACTIVE_LOCK:
        if identity in _ACTIVE:
            return False
        _ACTIVE.add(identity)

    def monitor_error(exc, message):
        with runtime.transition_lock:
            job = _find_job(runtime, ctx["artist"], ctx["job_album"])
            if job and job["status"] in {"imported", "importing"}:
                return  # Preserve publication evidence for the next recovery pass.
            _status(runtime, ctx, "monitor_error", candidate, error=type(exc).__name__, message=message)

    def run() -> None:
        try:
            if not _recover_track(runtime, ctx, candidate, settings):
                watch_track(runtime, ctx, candidate, settings)
        except Exception as exc:
            monitor_error(exc, "Song watcher stopped unexpectedly.")
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.discard(identity)

    try:
        threading.Thread(target=run, name="navidrome-track-" + uuid.uuid4().hex[:8], daemon=True).start()
    except Exception as exc:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(identity)
        monitor_error(exc, "Could not start the song watcher.")
        return False
    return True


def _best_record(tracked: list[dict[str, Any]], filename: str) -> dict[str, Any] | None:
    best = None
    expected = filename_key(filename.replace("\\", "/"))
    for item in tracked:
        path = str(item.get("filename") or "").replace("\\", "/")
        if "/" not in path and item.get("_transfer_directory"):
            directory = str(item["_transfer_directory"]).replace("\\", "/").rstrip("/")
            path = f"{directory}/{path}"
        if filename_key(path) != expected:
            continue
        tokens = transfers.state_tokens(item.get("state"))
        rank = 0 if tokens & FAILED_TOKENS else 3 if tokens & DONE_TOKENS else 2
        if best is None or rank >= best[0]:
            best = (rank, item)
    return best[1] if best else None


def _transferred(record: dict[str, Any] | None) -> int:
    for key in ("bytesTransferred", "bytesDownloaded", "downloadedBytes", "transferredBytes"):
        try:
            if record and record.get(key) is not None:
                return max(0, int(record[key]))
        except (TypeError, ValueError):
            pass
    return 0


def watch_track(runtime: Any, ctx: dict[str, Any], candidate: dict[str, Any], settings: dict[str, Any], *,
                clock: Any = time, poll_seconds: float = 2) -> None:
    """Poll one queued song; import it when it is complete and verified on disk."""
    artist, job_album = ctx["artist"], ctx["job_album"]
    file = candidate["track_file"]
    job = _find_job(runtime, artist, job_album)
    done = (job or {}).get("status") == "download_complete_waiting_for_folder"
    current_settings: dict[str, Any] = {}
    try:
        base_url, api_key, current_settings = runtime.slskd_config()
        headers = {"X-API-KEY": api_key}
    except ValueError:
        if not done:
            raise
    download_root = Path(str(
        (current_settings or {}).get("slskd_downloads_path")
        or settings.get("slskd_downloads_path")
        or runtime.settings_defaults["slskd_downloads_path"]
    )).expanduser().resolve()
    deadline = clock.monotonic() + WATCH_SECONDS
    last_bytes, last_progress_at = 0, clock.monotonic()
    retries, last_retry_at, failed_since = 0, None, None

    while not done and clock.monotonic() < deadline:
        try:
            if runtime.is_dismissed(artist, job_album):
                return
            tracked = runtime.download_transfer_files(base_url, headers, candidate["username"])
            record = _best_record(tracked, file["filename"])
            state = transfers.state_tokens((record or {}).get("state"))
            current = _transferred(record)
            now = clock.monotonic()
            progress = observe_progress(current, last_bytes, last_progress_at, None, now)
            last_bytes, last_progress_at = progress["last_progress_bytes"], progress["last_progress_at"]
            size = int(file["size"])
            done = bool(record) and not state & FAILED_TOKENS and (
                bool(state & DONE_TOKENS) or 0 < size <= current)
            if done:
                break

            if record and state & FAILED_TOKENS:
                failed_since = failed_since or now
                if retries < RETRY_LIMIT:
                    if last_retry_at is None or now - last_retry_at >= RETRY_INTERVAL_SECONDS:
                        retries += 1
                        last_retry_at = now
                        try:
                            transfers.queue_download_files(base_url, headers, candidate["username"],
                                                           [dict(file)], http_client=httpx)
                        except Exception:
                            pass  # counted as an attempt; the next poll re-evaluates
                        _status(runtime, ctx, "downloading", candidate, track_retries=retries,
                                message="Retrying the failed song from the same source.")
                elif last_retry_at is not None and now - last_retry_at < RETRY_INTERVAL_SECONDS:
                    pass
                elif candidate.get("fallback_candidates"):
                    candidate = _switch_source(runtime, ctx, candidate, settings, download_root, base_url, headers)
                    if candidate is None:
                        return
                    file = candidate["track_file"]
                    last_bytes, last_progress_at = 0, clock.monotonic()
                    retries, last_retry_at, failed_since = 0, None, None
                elif now - failed_since >= FAILED_GRACE_SECONDS:
                    _status(runtime, ctx, "download_failed", candidate, states=sorted(state))
                    return
            elif progress["stalled_for"] >= STALL_SECONDS and candidate.get("fallback_candidates"):
                candidate = _switch_source(runtime, ctx, candidate, settings, download_root, base_url, headers)
                if candidate is None:
                    return
                file = candidate["track_file"]
                last_bytes, last_progress_at = 0, clock.monotonic()
                retries, last_retry_at, failed_since = 0, None, None
            else:
                failed_since = None

        except Exception as exc:
            _status(runtime, ctx, "monitor_error", candidate, error=type(exc).__name__,
                    error_message=str(exc)[:500])
        clock.sleep(poll_seconds)

    if done:
        while clock.monotonic() < deadline:
            if runtime.is_dismissed(artist, job_album):
                return
            try:
                inspection = completion.inspect_completed_album(
                    download_root, _as_album_candidate(candidate), safe_folder_name=safe_folder_name,
                    filename_key=filename_key, match_files=match_completed_album_files, allow_track_layout=True)
            except OSError as exc:
                diagnostics = {"error": type(exc).__name__, "error_message": str(exc)[:500]}
            else:
                if inspection["path"] is not None:
                    import_completed_track(runtime, ctx, candidate, inspection["path"], download_root=download_root)
                    return
                diagnostics = inspection["diagnostics"]
            _status(runtime, ctx, "download_complete_waiting_for_folder", candidate,
                    downloads_path=str(download_root), **diagnostics)
            clock.sleep(poll_seconds)
    _status(runtime, ctx, "monitor_timeout", candidate)


def _switch_source(runtime, ctx, candidate, settings, download_root, base_url, headers):
    """Clean the failed source and queue the next one; None when the watcher should stop."""
    with runtime.transition_lock:
        if runtime.is_dismissed(ctx["artist"], ctx["job_album"]):
            return None
        if not runtime.cancel_and_clean_source(
                download_root, _as_album_candidate(candidate), base_url, headers):
            _status(runtime, ctx, "source_switch_failed", candidate, error=(
                "The current source could not be safely cancelled and cleaned. No other source was queued."))
            return None
        fallbacks = list(candidate.get("fallback_candidates") or [])
        while fallbacks:
            nxt = fallbacks.pop(0)
            nxt = {**nxt, "fallback_candidates": fallbacks}
            uncertain = False
            try:
                transfers.queue_download_files(base_url, headers, nxt["username"],
                                               [dict(nxt["track_file"])], http_client=httpx)
            except httpx.HTTPError as exc:
                action = queue_failure_action(exc)
                if action == "retry_source":
                    continue
                if action == "fatal":
                    code = getattr(getattr(exc, "response", None), "status_code", None)
                    _status(runtime, ctx, "slskd_error", candidate, message=(
                        f"slskd rejected the queue request with HTTP {code}; "
                        "check the API key and its permissions."))
                    return None
                uncertain = True
            except (ValueError, TypeError):
                continue
            message = (
                "The fallback queue request returned an HTTP error, so its outcome is uncertain. "
                "Monitoring this source before trying another."
                if uncertain else "Switched to the next source."
            )
            runtime.save_job(
                ctx["artist"], ctx["job_album"], "downloading",
                _details(ctx, nxt, message=message),
                candidate=nxt, settings=_safe_settings(settings))
            return nxt
        _status(runtime, ctx, "queue_failed", candidate,
                message="No other source could be queued for this song.")
        return None


def import_completed_track(runtime: Any, ctx: dict[str, Any], candidate: dict[str, Any],
                           source_folder: Path, *, download_root: Path) -> str:
    """Import the verified file unless dismissal wins; returns dismissed, failed or imported."""
    artist, job_album = ctx["artist"], ctx["job_album"]
    file = candidate["track_file"]
    with runtime.transition_lock:
        if runtime.is_dismissed(artist, job_album):
            return "dismissed"
        try:
            root = Path(runtime.music_dir).expanduser().resolve(strict=True)
            if not root.is_dir():
                raise OSError("not a directory")
        except (OSError, RuntimeError, TypeError, ValueError):
            _status(runtime, ctx, "library_mount_unavailable", candidate, source_folder=str(source_folder))
            return "failed"
        matched = None
        try:
            resolved_source = source_folder.resolve(strict=True)
        except (OSError, RuntimeError):
            resolved_source = None
        if resolved_source is not None and source_folder.is_relative_to(download_root) and resolved_source == source_folder:
            matched = match_completed_album_files(source_folder, _as_album_candidate(candidate))
        if not matched or len(matched) != 1:
            _status(runtime, ctx, "download_complete_move_failed", candidate,
                    source_folder=str(source_folder), error="The downloaded file could not be verified by name and size.")
            return "failed"
        local = next(iter(matched.values()))
        try:
            album_dir = plan_destination(root, artist, ctx["album"],
                                         safe_folder_name=safe_folder_name,
                                         music_key=music_key)
            name = destination_filename(file["filename"])
        except OSError as exc:
            _status(runtime, ctx, "download_complete_move_failed", candidate,
                    source_folder=str(source_folder), error=str(exc))
            return "failed"
        journal = {"source_folder": str(source_folder), "source_file": str(local),
                   "destination": str(album_dir / name),
                   "music_root_device": root.stat().st_dev}

        try:
            if (album_dir / name).exists() or (album_dir / name).is_symlink():
                raise FileExistsError(str(album_dir / name))
            identity, digest = file_evidence(local)
            journal.update(source_identity=identity, sha256=digest)
            if not _status(runtime, ctx, "importing", candidate, **journal):
                return "failed"
            import_track_file(local, album_dir, root, file["filename"], int(file["size"]),
                              expected_identity=identity, defer_cleanup=True)
            try:
                normalize_album_dir_mbids(album_dir)
            except Exception:
                pass
        except FileExistsError:
            _status(runtime, ctx, "destination_exists", candidate, source_folder=str(source_folder),
                    destination=str(album_dir), error="A file with this name is already in the album folder.")
            return "failed"
        except OSError as exc:
            _status(runtime, ctx, "download_complete_move_failed", candidate,
                    source_folder=str(source_folder), destination=str(album_dir), error=str(exc))
            return "failed"
        except Exception as exc:
            _status(runtime, ctx, "download_complete_move_failed", candidate,
                    source_folder=str(source_folder), destination=str(album_dir),
                    error=f"Unexpected import error ({type(exc).__name__}): {exc}")
            return "failed"
        return _finish_publication(runtime, ctx, candidate, journal, download_root)


def _finish_publication(runtime, ctx, candidate, journal, download_root):
    source = Path(journal["source_file"])
    try:
        remove_published_source(source, journal["source_identity"])
    except OSError as exc:
        journal.update(cleanup_pending=True, cleanup_error=str(exc), cleanup_retry_at=time.time() + 60)
    else:
        journal.pop("cleanup_pending", None)
        journal.pop("cleanup_error", None)
        if source.parent != download_root:
            try:
                source.parent.rmdir()
            except OSError:
                pass
    first_publication = "imported_at" not in journal
    journal.setdefault("imported_at", time.time())
    if not _status(runtime, ctx, "imported", candidate, **journal):
        return "failed"
    if first_publication:
        notify_imported(ctx["artist"], ctx["album"])
    return "imported"


def _recover_track(runtime, ctx, candidate, settings):
    """Reconcile a published song or restart a verified, interrupted copy."""
    with runtime.transition_lock:
        job = _find_job(runtime, ctx["artist"], ctx["job_album"])
        if not job:
            return False
        details = job["details"]
        if job["status"] != "importing" and not (
                job["status"] == "imported" and details.get("cleanup_pending")):
            return False
        try:
            root = Path(runtime.music_dir).expanduser().resolve(strict=True)
            folder = plan_destination(root, ctx["artist"], ctx["album"],
                                      safe_folder_name=safe_folder_name,
                                      music_key=music_key)
            dest = folder / destination_filename(candidate["track_file"]["filename"])
            downloads = Path(settings.get("slskd_downloads_path") or
                             runtime.settings_defaults["slskd_downloads_path"]).expanduser().resolve(strict=True)
            source = Path(details["source_file"])
            if (root.stat().st_dev != details["music_root_device"] or str(dest) != details["destination"]
                    or downloads not in source.parents or source.resolve() != source
                    or str(source.parent) != details["source_folder"]):
                raise OSError("Saved import paths or mount identity changed")
            journal = {key: details[key] for key in (
                "source_folder", "source_file", "destination", "music_root_device", "source_identity", "sha256")}
            try:
                identity, digest = file_evidence(dest)
            except FileNotFoundError:
                if job["status"] == "imported" or file_evidence(source) != (
                        journal["source_identity"], journal["sha256"]):
                    raise OSError("Could not verify the interrupted import")
                import_completed_track(runtime, ctx, candidate, source.parent, download_root=downloads)
                return True
            if identity[0] != root.stat().st_dev or digest != journal["sha256"]:
                raise OSError("Destination does not match the verified download")
            if job["status"] == "imported":
                journal["imported_at"] = details["imported_at"]
            _finish_publication(runtime, ctx, candidate, journal, downloads)
        except (OSError, KeyError, RuntimeError, ValueError) as exc:
            if job["status"] == "imported":
                runtime.update_status(
                    ctx["artist"], ctx["job_album"], "imported",
                    {**details, "cleanup_error": str(exc), "cleanup_retry_at": time.time() + 60})
            else:
                _status(runtime, ctx, "download_complete_move_failed", candidate,
                        source_folder=details.get("source_folder"), destination=details.get("destination"),
                        error=f"Interrupted song import requires review: {exc}")
        return True


# ---- dismiss, status ------------------------------------------------------------------------

def dismiss_track(runtime: Any, artist: str, job_album: str) -> dict[str, Any] | None:
    """Dismiss a song and remove only its own download; None when the row is not a song."""
    try:
        lock = runtime.transition_lock
        if not (probe := _find_job(runtime, artist, job_album)) or not _is_track(probe):
            return None
    except Exception:
        return None  # not a song, or the rows cannot be read: the album path decides
    with lock:
        job = _find_job(runtime, artist, job_album)
        if job is None or not _is_track(job):
            return None
        if job["status"] == "dismissed":
            return {"ok": True, "status": "dismissed", "message": "Acquisition is already dismissed."}
        ctx, candidate = _context(job), job["candidate"] or {}
        if job["status"] == "imported" and job["details"].get("cleanup_pending"):
            _recover_track(runtime, ctx, candidate, job["settings"])
            job = _find_job(runtime, artist, job_album)
            if job["details"].get("cleanup_pending"):
                return {"ok": False, "error": "Song imported; its downloaded copy still needs cleanup."}
        if job["status"] not in FILELESS:
            if not candidate.get("track_file") or not candidate.get("username"):
                return {"ok": False, "error": (
                    "The song may have a download file, but its source inventory is missing. "
                    "For safety, the card was not dismissed and no files were deleted.")}
            try:
                base_url, api_key, current = runtime.slskd_config()
                root = (current.get("slskd_downloads_path") or job["settings"].get("slskd_downloads_path")
                        or runtime.settings_defaults["slskd_downloads_path"])
                cleaned = runtime.cancel_and_clean_source(
                    root, _as_album_candidate(candidate), base_url, {"X-API-KEY": api_key})
            except Exception:
                cleaned = False
            if not cleaned:
                return {"ok": False, "error": (
                    "Could not safely cancel this song and remove its download file. Nothing was "
                    "dismissed; check the download folder and acquisition settings.")}
        runtime.update_status(
            artist, job_album, "dismissed",
            _details(ctx, candidate or None, dismissed_at=time.time(), cleanup_confirmed=True))
    return {"ok": True, "status": "dismissed",
            "message": "Song dismissed and its safely identified download file was removed."}


def _live_progress(runtime: Any, job: dict[str, Any]) -> dict[str, Any] | None:
    candidate = job.get("candidate") or {}
    file = candidate.get("track_file")
    if not file or not candidate.get("username"):
        return None
    unavailable = {"available": False, "total_tracks": 1, "remaining_tracks": 1, "completed_tracks": 0,
                   "percent": None, "speed_bytes_per_second": None}
    try:
        base_url, api_key, _ = runtime.slskd_config()
        tracked = runtime.download_transfer_files(base_url, {"X-API-KEY": api_key}, candidate["username"])
    except Exception:
        return unavailable
    expected, matched = transfers.match_expected_transfer_records([dict(file)], tracked)
    summary = transfers.summarize_transfer_progress(expected, matched)
    total, moved = summary["total_size_bytes"], summary["transferred_size_bytes"]
    key = (job["artist_key"], job["album_key"])
    speed = None
    try:
        speed = runtime.progress_snapshots.estimate(
            key, summary["file_byte_snapshot"], time.monotonic(), transfers.estimate_transfer_speed)
    except Exception:
        pass
    done = min(summary["completed_tracks"], 1)
    return {
        "available": True, "total_tracks": 1, "completed_tracks": done, "remaining_tracks": 1 - done,
        "percent": round(min(100.0, max(0.0, moved / total * 100.0)), 1) if total else None,
        "total_size_bytes": total or None,
        "remaining_size_bytes": max(0, total - moved) if total else None,
        "speed_bytes_per_second": speed,
    }


def augment_status(runtime: Any, payload: Any) -> Any:
    """Resume watchers for songs interrupted by a restart and add live progress to song cards.

    Never raises: the status payload is returned unchanged when nothing applies or on any error.
    """
    try:
        songs = [job for job in runtime.list_jobs()
                 if _is_track(job) and (job["status"] in RESUMABLE | {"importing"}
                                        or (job["status"] == "imported" and job["details"].get("cleanup_pending")
                                            and job["details"].get("cleanup_retry_at", 0) <= time.time()))]
        if not songs or not isinstance(payload, dict):
            return payload
        entries = {(item.get("artist"), item.get("album")): item
                   for item in payload.get("acquisitions") or [] if isinstance(item, dict)}
        for job in songs:
            candidate = job["candidate"] or {}
            if candidate.get("track_file") and candidate.get("username"):
                _spawn(runtime, _context(job), candidate, job["settings"])
            entry = entries.get((job["artist"], job["album"]))
            progress = _live_progress(runtime, job) if entry is not None and job["status"] in RESUMABLE - {"monitor_error"} else None
            if entry is not None and progress is not None:
                entry["details"] = {**(entry.get("details") or {}), "live_progress": progress}
    except Exception:
        pass
    return payload
