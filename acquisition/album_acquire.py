"""Search slskd for an album and queue a source with guarded fallback."""

import json
from pathlib import Path

import httpx

from acquisition import multi_peer, search_diagnostics
from acquisition.monitor_payload import prepare_candidate_for_monitor
from acquisition.peer_reputation import rank_candidates
from integrations.slskd import search as slskd_search
from integrations.slskd import search_polling


def _catalog_titles(metadata):
    """Use a complete ordered release tracklist when supplied with the request."""
    pending = [metadata]
    while pending:
        current = pending.pop()
        for field in ("tracks", "tracklist", "track_list", "album", "release", "metadata"):
            value = current.get(field)
            if isinstance(value, dict):
                pending.append(value)
            elif isinstance(value, list) and value and all(isinstance(row, dict) for row in value):
                titles = [row.get("title") or row.get("name") for row in value]
                if all(isinstance(title, str) and title.strip() for title in titles):
                    return [multi_peer.title_words(title) for title in titles]
    return []


def _matches_catalog(candidate, titles, artist):
    if not titles:
        return True
    keys = multi_peer.album_keys(candidate["files"])
    if len(keys) != len(titles):
        return False
    prefix = multi_peer.title_words(artist) + " "
    if all(key.startswith("|") for key in keys):
        names = [key[1:] for key in keys]
        return (sorted(names) == sorted(titles)
                or sorted(name.removeprefix(prefix) for name in names) == sorted(titles))
    ordered = sorted(keys, key=lambda key: tuple(int(n) for n in key.partition("|")[0].split(":")))
    return all(key.partition("|")[2] in (title, prefix + title)
               for key, title in zip(ordered, titles))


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
        expected_track_count = slskd_search.expected_track_count(metadata)
        titles = _catalog_titles(metadata)

        def extract(payload):
            return services["extract_candidates"](
                payload, artist, album, priority, expected_track_count=expected_track_count,
            )

        def eligible(items):
            clear_candidates = []
            for candidate in items:
                selected = dict(candidate, expected_track_count=expected_track_count or candidate.get("expected_track_count"))
                selected["intended_tracks"] = multi_peer.album_keys(selected["files"])
                if (candidate["clear_match"] and multi_peer.valid_inventory(selected)
                        and _matches_catalog(selected, titles, artist)):
                    clear_candidates.append(selected)
            return clear_candidates

        search_result = search_polling.collect_search_responses(
            search_queries,
            base_url,
            headers,
            http_client=services["http_client"],
            monotonic=services["monotonic"],
            sleep=services["sleep"],
            new_search_id=services["new_search_id"],
            response_items=slskd_search.response_items,
            has_match=lambda payload: bool(eligible(extract(payload))),
        )
        search_id = search_result["search_id"]
        payload_by_peer = search_result["payload_by_peer"]
        candidates = extract(list(payload_by_peer.values()))
        candidate_diagnostics = search_diagnostics.candidate_diagnostics(candidates)
        if not candidates:
            return _handle_no_candidates(artist, album, metadata, search_result, services=services)
        clear_candidates = eligible(candidates)
        runtime = getattr(services.get("slskd_config"), "__self__", None)
        reputation = services.get("peer_reputation") or getattr(runtime, "peer_reputation", None)
        active_peers = services.get("active_peers") or getattr(runtime, "active_peers", None)
        multi_peer_enabled = bool(
            services["multi_peer_enabled"]
            if "multi_peer_enabled" in services
            else getattr(runtime, "multi_peer_enabled", True)
        )
        job_id = f"{artist.strip().casefold()}:{album.strip().casefold()}"
        if clear_candidates and (reputation is not None or active_peers is not None):
            clear_candidates = rank_candidates(
                clear_candidates,
                reputation=reputation,
                active_peers=active_peers,
                exclude_job=job_id,
            )
        if not auto_queue:
            return json.dumps({
                "ok": True, "status": "review_required", "artist": artist, "album": album,
                "search_id": search_id, "candidates": candidates[:10],
                "message": "Candidate review was requested explicitly.",
            }, ensure_ascii=False)
        if not clear_candidates and multi_peer_enabled:
            assembled = multi_peer.assemble_partial_album_candidate(
                candidates,
                expected_track_count=expected_track_count,
            )
            if assembled is not None and _matches_catalog(assembled, titles, artist):
                clear_candidates = [assembled]
        if not clear_candidates:
            best = candidates[0]
            message = "Potential files were found, but none provided a complete, unambiguous album match. You can try again later."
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


def _primary_only(plan):
    """Keep the original seed and return never-submitted helper work to the pool."""
    if not plan.get("multi_peer"):
        return plan
    pending = dict(plan)
    pending["files"] = [
        dict(item, unassigned=True) if item.get("peer_override") else item
        for item in plan["files"]
    ]
    return pending


def _attempt_queue_candidates(
    artist, album, base_url, headers, settings, metadata,
    clear_candidates, candidate_diagnostics, *, services,
):
    """Queue one source (or a format-locked multi-peer plan) and confirm cleanup before falling back."""
    runtime = getattr(services.get("slskd_config"), "__self__", None)
    reputation = services.get("peer_reputation") or getattr(runtime, "peer_reputation", None)
    active_peers = services.get("active_peers") or getattr(runtime, "active_peers", None)
    multi_peer_enabled = bool(
        services["multi_peer_enabled"]
        if "multi_peer_enabled" in services
        else getattr(runtime, "multi_peer_enabled", True)
    )
    job_id = f"{artist.strip().casefold()}:{album.strip().casefold()}"

    failures = []
    uncertain = None
    for candidate in clear_candidates[:10]:
        fallbacks = (
            list(candidate.get("fallback_candidates") or [])
            if candidate.get("assembled_from_partials")
            else clear_candidates[clear_candidates.index(candidate) + 1:10]
        )
        if candidate.get("assembled_from_partials"):
            planned_candidate = dict(candidate)
            initial_queues = {}
            main_user = str(candidate["username"])
            for item in planned_candidate.get("files") or []:
                owner = str(item.get("peer_override") or main_user)
                initial_queues.setdefault(owner, []).append({
                    "filename": item["filename"], "size": int(item.get("size") or 0),
                })
        elif multi_peer_enabled and fallbacks:
            planned_candidate, initial_queues = multi_peer.build_multi_peer_plan(
                candidate,
                fallbacks,
                reputation=reputation,
                active_peers=active_peers,
                exclude_job=job_id,
            )
        else:
            planned_candidate = prepare_candidate_for_monitor(candidate, fallbacks)
            initial_queues = {
                candidate["username"]: [
                    {"filename": item["filename"], "size": item["size"]}
                    for item in candidate["files"]
                ]
            }

        selected_files = initial_queues.get(candidate["username"]) or [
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
            candidate_for_monitor = _primary_only(planned_candidate)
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

        primary_probe = dict(planned_candidate, files=selected_files)
        start_state = services["candidate_start_state"](
            base_url, headers, primary_probe, timeout=8
        )
        if start_state is False:
            # Do not try another peer until the previous queue attempt is
            # confirmed stopped and its exact partial folder is safe to clean.
            download_root = Path(str(
                settings.get("slskd_downloads_path")
                or services["settings_defaults"]["slskd_downloads_path"]
            )).expanduser()
            if not services["cancel_and_clean_source"](
                download_root, primary_probe, base_url, headers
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
            uncertain = _primary_only(planned_candidate)
            break

        # Queue helper peers' initial batches when multi-peer is active.
        failed_helpers = set()
        for helper_peer, helper_files in initial_queues.items():
            if helper_peer.casefold() == str(candidate["username"]).casefold():
                continue
            try:
                queued_helper = services["queue_candidate_unless_dismissed"](
                    artist, album, base_url, headers, helper_peer, helper_files
                )
                if queued_helper is None:
                    return json.dumps({
                        "ok": False, "status": "dismissed", "artist": artist, "album": album,
                        "message": "This acquisition was dismissed before helper sources could be queued.",
                    }, ensure_ascii=False)
            except httpx.HTTPError as exc:
                if services["queue_failure_action"](exc) in {"retry_source", "fatal"}:
                    failed_helpers.add(helper_peer.casefold())
                # Monitor an uncertain submission on its original peer.
            except (ValueError, TypeError):
                failed_helpers.add(helper_peer.casefold())

        if failed_helpers:
            rebuilt_files = []
            for item in planned_candidate.get("files") or []:
                owner = str(item.get("peer_override") or "").strip().casefold()
                if owner and owner in failed_helpers:
                    inventory = planned_candidate["peer_inventories"].get(candidate["username"].casefold(), [])
                    original = multi_peer.match_track_in_files(item, inventory)
                    updated_item = dict(original or item)
                    updated_item.pop("peer_override", None)
                    updated_item["unassigned"] = True
                    updated_item["note"] = "Waiting for fastest peer"
                    rebuilt_files.append(updated_item)
                else:
                    rebuilt_files.append(item)
            planned_candidate["files"] = rebuilt_files
            planned_candidate["active_peers"] = [
                p for p in (planned_candidate.get("active_peers") or [])
                if p.casefold() not in failed_helpers
            ]
            planned_candidate["multi_peer"] = len(planned_candidate["active_peers"]) > 1

        if active_peers is not None:
            active_peers.set_job_peers(
                job_id,
                planned_candidate.get("active_peers") or [candidate["username"]],
            )

        services["start_import_watcher"](
            artist, album, planned_candidate, settings, metadata
        )
        active_peer_names = planned_candidate.get("active_peers") or [candidate["username"]]
        return json.dumps({
            "ok": True, "status": "queued",
            "artist": artist, "album": album,
            "source_username": candidate["username"],
            "active_peers": active_peer_names,
            "multi_peer": bool(planned_candidate.get("multi_peer")),
            "assembled_from_partials": bool(planned_candidate.get("assembled_from_partials")),
            "folder": candidate["folder"],
            "file_count": len(planned_candidate.get("files") or selected_files),
            "quality_summary": candidate["quality_summary"],
            "upload_speed": candidate["upload_speed"],
            "fallback_attempts": failures,
            "message": (
                f"Multi-peer download started across {len(active_peer_names)} sources. "
                "The album will be moved into the music library when all files finish."
                if len(active_peer_names) > 1
                else "Download started from the best clear match. The album will be moved into the music library when all files finish."
            ),
        }, ensure_ascii=False)

    if uncertain is not None:
        candidate_for_monitor = uncertain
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
