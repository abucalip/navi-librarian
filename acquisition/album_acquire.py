"""Search slskd for an album and queue a source with guarded fallback."""

import json
from pathlib import Path

import httpx

from acquisition import search_diagnostics
from acquisition.monitor_payload import prepare_candidate_for_monitor
from integrations.slskd import search as slskd_search
from integrations.slskd import search_polling


def acquire_album_impl(
    artist: str,
    album: str,
    metadata_json: str = "{}",
    auto_queue: bool = True,
    *,
    services,
) -> str:
    """Search for an album and return the legacy JSON acquisition response."""
    if not artist.strip() or not album.strip():
        return json.dumps({"ok": False, "error": "Artist and album are required."})
    try:
        metadata = json.loads(metadata_json or "{}")
        if not isinstance(metadata, dict):
            metadata = {}
    except (ValueError, TypeError):
        metadata = {}
    try:
        base_url, api_key, settings = services["slskd_config"]()
    except ValueError as exc:
        message = str(exc)
        services["update_status"](
            artist, album, "settings_required",
            {"message": message, "metadata": metadata},
        )
        return json.dumps({"ok": False, "status": "settings_required", "artist": artist,
                           "album": album, "message": message}, ensure_ascii=False)
    priority = settings.get("quality_priority", services["settings_defaults"]["quality_priority"])
    headers = {"X-API-KEY": api_key}
    search_queries = slskd_search.search_queries(artist, album)
    try:
        search_result = search_polling.collect_search_responses(
            search_queries,
            base_url,
            headers,
            http_client=services["http_client"],
            monotonic=services["monotonic"],
            sleep=services["sleep"],
            new_search_id=services["new_search_id"],
            response_items=slskd_search.response_items,
        )
        search_id = search_result["search_id"]
        payload_by_peer = search_result["payload_by_peer"]
        expected_track_count = slskd_search.expected_track_count(metadata)
        candidates = services["extract_candidates"](
            list(payload_by_peer.values()), artist, album, priority,
            expected_track_count=expected_track_count,
        )
        candidate_diagnostics = search_diagnostics.candidate_diagnostics(candidates)
        if not candidates:
            return _handle_no_candidates(artist, album, metadata, search_result, services=services)
        clear_candidates = [candidate for candidate in candidates if candidate["clear_match"]]
        if not auto_queue:
            return json.dumps({
                "ok": True, "status": "review_required", "artist": artist, "album": album,
                "search_id": search_id, "candidates": candidates[:10],
                "message": "Candidate review was requested explicitly.",
            }, ensure_ascii=False)
        if not clear_candidates:
            best = candidates[0]
            message = "Potential files were found, but none met the relaxed artist, album, and track-count checks. You can try again later."
            services["update_status"](
                artist, album, "no_matches",
                {"message": message, "search_id": search_id, "metadata": metadata,
                 "candidate_count": len(candidates),
                 "best_candidate_reason": best.get("eligibility_reason"),
                 "candidate_diagnostics": candidate_diagnostics},
            )
            return json.dumps({
                "ok": True, "status": "no_matches", "artist": artist, "album": album,
                "search_id": search_id, "candidate_count": len(candidates),
                "candidate_diagnostics": candidate_diagnostics,
                "message": message,
            }, ensure_ascii=False)

        return _attempt_queue_candidates(
            artist, album, base_url, headers, settings, metadata,
            clear_candidates, candidate_diagnostics, services=services,
        )
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        message = f"slskd request failed: {type(exc).__name__}"
        services["update_status"](
            artist, album, "slskd_error",
            {"message": message, "detail": str(exc)[:300], "metadata": metadata},
        )
        return json.dumps({
            "ok": False, "status": "slskd_error", "artist": artist, "album": album,
            "message": message, "detail": str(exc)[:300],
        }, ensure_ascii=False)


def _handle_no_candidates(artist, album, metadata, search_result, *, services):
    """Persist and return the diagnostics for a search with no candidates."""
    search_id = search_result["search_id"]
    payload_by_peer = search_result["payload_by_peer"]
    reported_file_count = search_result["reported_file_count"]
    reported_response_count = search_result["reported_response_count"]
    search_attempts = search_result["search_attempts"]
    response_count = len(payload_by_peer)
    audio_file_count = search_diagnostics.count_audio_files(payload_by_peer)
    path_diagnostics = services["path_match_diagnostics"](
        list(payload_by_peer.values()), artist, album
    )
    message = search_diagnostics.no_match_message(
        response_count=response_count,
        audio_file_count=audio_file_count,
        reported_response_count=reported_response_count,
        reported_file_count=reported_file_count,
        search_attempts=search_attempts,
    )
    services["update_status"](
        artist, album, "no_matches",
        {
            "message": message, "search_id": search_id, "metadata": metadata,
            "peer_responses_seen": response_count, "audio_files_seen": audio_file_count,
            "slskd_reported_response_count": reported_response_count,
            "slskd_reported_file_count": reported_file_count,
            "search_queries_attempted": search_attempts,
            "path_diagnostics": path_diagnostics,
        },
    )
    return json.dumps({
        "ok": True, "status": "no_matches", "artist": artist, "album": album,
        "search_id": search_id, "message": message,
        "peer_responses_seen": response_count, "audio_files_seen": audio_file_count,
        "slskd_reported_response_count": reported_response_count,
        "slskd_reported_file_count": reported_file_count,
        "search_queries_attempted": search_attempts,
        "path_diagnostics": path_diagnostics,
    }, ensure_ascii=False)


def _attempt_queue_candidates(
    artist, album, base_url, headers, settings, metadata,
    clear_candidates, candidate_diagnostics, *, services,
):
    """Queue one source at a time and confirm cleanup before falling back."""
    failures = []
    uncertain = None
    for candidate in clear_candidates[:10]:
        selected_files = [
            {"filename": item["filename"], "size": item["size"]}
            for item in candidate["files"]
        ]
        try:
            queue = services["queue_candidate_unless_dismissed"](
                artist, album, base_url, headers, candidate["username"], selected_files
            )
            if queue is None:
                return json.dumps({
                    "ok": False, "status": "dismissed", "artist": artist, "album": album,
                    "message": "This acquisition was dismissed before a source could be queued.",
                }, ensure_ascii=False)
        except httpx.HTTPError as exc:
            queue_error_action = services["queue_failure_action"](exc)
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if queue_error_action == "retry_source":
                failures.append({
                    "username": candidate["username"],
                    "folder": candidate["folder"],
                    "http_status": status_code,
                    "error": "source_rejected",
                    "detail": str(exc)[:200],
                })
                continue
            if queue_error_action == "fatal":
                message = (
                    f"slskd rejected the queue request with HTTP {status_code}; "
                    "check the API key and its permissions."
                )
                services["update_status"](
                    artist, album, "slskd_error",
                    {"message": message, "http_status": status_code,
                     "metadata": metadata, "attempts": failures},
                )
                return json.dumps({
                    "ok": False, "status": "slskd_error", "artist": artist,
                    "album": album, "http_status": status_code,
                    "attempts": failures, "message": message,
                }, ensure_ascii=False)
            # A timeout or server error can happen after slskd accepted
            # the queue request. Monitor this peer before considering a
            # fallback, otherwise two sources could download the album.
            candidate_for_monitor = prepare_candidate_for_monitor(
                candidate, clear_candidates[clear_candidates.index(candidate) + 1:10]
            )
            services["start_import_watcher"](
                artist, album, candidate_for_monitor, settings, metadata
            )
            return json.dumps({
                "ok": True, "status": "queued_unconfirmed",
                "artist": artist, "album": album,
                "source_username": candidate["username"],
                "folder": candidate["folder"],
                "message": (
                    "The queue request returned an HTTP error, so its outcome "
                    "is uncertain. Monitoring this source before attempting "
                    "another peer to avoid duplicate downloads."
                ),
            }, ensure_ascii=False)
        except (ValueError, TypeError) as exc:
            failures.append({
                "username": candidate["username"],
                "folder": candidate["folder"],
                "error": type(exc).__name__,
            })
            continue

        candidate_for_monitor = prepare_candidate_for_monitor(
            candidate, clear_candidates[clear_candidates.index(candidate) + 1:10]
        )
        start_state = services["candidate_start_state"](
            base_url, headers, candidate_for_monitor, timeout=8
        )
        if start_state is False:
            # Do not try another peer until the previous queue attempt is
            # confirmed stopped and its exact partial folder is safe to clean.
            download_root = Path(str(
                settings.get("slskd_downloads_path")
                or services["settings_defaults"]["slskd_downloads_path"]
            )).expanduser()
            if not services["cancel_and_clean_source"](
                download_root, candidate_for_monitor, base_url, headers
            ):
                services["update_status"](
                    artist, album, "source_switch_failed", {
                        "source_username": candidate.get("username"),
                        "folder": candidate.get("folder"),
                        "error": (
                            "The queued source did not start, but its transfers "
                            "or partial files could not be safely confirmed and "
                            "cleaned. No further source was queued."
                        ),
                    },
                )
                return json.dumps({
                    "ok": False, "status": "source_switch_failed",
                    "artist": artist, "album": album,
                    "message": (
                        "The first source did not start, and cleanup could not "
                        "be confirmed. Check the acquisition status before retrying."
                    ),
                }, ensure_ascii=False)
            failures.append({
                "username": candidate["username"],
                "folder": candidate["folder"],
                "error": "download_did_not_start",
            })
            continue
        if start_state is None:
            uncertain = candidate
            break
        services["start_import_watcher"](
            artist, album, candidate_for_monitor, settings, metadata
        )
        return json.dumps({
            "ok": True, "status": "queued",
            "artist": artist, "album": album,
            "source_username": candidate["username"],
            "folder": candidate["folder"],
            "file_count": len(selected_files),
            "quality_summary": candidate["quality_summary"],
            "upload_speed": candidate["upload_speed"],
            "fallback_attempts": failures,
            "message": "Download started from the best clear match. The album will be moved into the music library when all files finish.",
        }, ensure_ascii=False)

    if uncertain is not None:
        candidate_for_monitor = prepare_candidate_for_monitor(
            uncertain, clear_candidates[clear_candidates.index(uncertain) + 1:10]
        )
        services["start_import_watcher"](
            artist, album, candidate_for_monitor, settings, metadata
        )
        return json.dumps({
            "ok": True, "status": "queued_unconfirmed",
            "artist": artist, "album": album,
            "source_username": uncertain["username"],
            "folder": uncertain["folder"],
            "fallback_attempts": failures,
            "message": "slskd accepted the queue request, but its transfer state could not be verified. Monitoring this source to avoid duplicate downloads.",
        }, ensure_ascii=False)

    message = "None of the matching sources started a download. Check slskd/peer availability and try again."
    services["update_status"](
        artist, album, "queue_failed",
        {"message": message, "attempts": failures, "metadata": metadata,
         "candidate_diagnostics": candidate_diagnostics},
    )
    return json.dumps({
        "ok": False, "status": "queue_failed", "artist": artist, "album": album,
        "attempts": failures, "candidate_diagnostics": candidate_diagnostics,
        "message": message,
    }, ensure_ascii=False)
