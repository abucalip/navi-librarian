"""Validation and queueing for a user-reviewed slskd candidate."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from acquisition.multi_peer import album_keys, valid_inventory
from integrations.slskd.transfers import queue_download_files


def normalize_reviewed_candidate_files(
    files: Any,
    quality_summary_json: str = "[]",
) -> tuple[list[dict[str, Any]] | None, list[Any], str | None]:
    """Validate the reviewed file list and normalize its queue payload.

    Conversion errors such as a malformed size propagate to the caller for
    JSON error mapping.
    """
    if not isinstance(files, list) or not files:
        return None, [], "files_json must be a non-empty JSON list."

    try:
        quality_summary = json.loads(quality_summary_json or "[]")
        if not isinstance(quality_summary, list):
            quality_summary = []
    except (ValueError, TypeError):
        quality_summary = []

    normalized = []
    for item in files:
        if not isinstance(item, dict) or not item.get("filename"):
            return None, quality_summary, "Each file requires a filename."
        normalized.append({
            "filename": str(item["filename"]),
            "size": int(item.get("size") or 0),
        })
    return normalized, quality_summary, None


def queue_reviewed_candidate(
    username: str,
    files_json: str,
    artist: str = "",
    album: str = "",
    folder: str = "",
    quality_summary_json: str = "[]",
    *,
    services,
) -> str:
    """Queue the reviewed files and start monitoring when given an album identity."""
    http_client = services["http_client"]
    try:
        files = json.loads(files_json)
        normalized, quality_summary, validation_error = normalize_reviewed_candidate_files(
            files, quality_summary_json
        )
        if validation_error:
            return json.dumps({"ok": False, "error": validation_error})
        intended = album_keys(normalized)
        if not valid_inventory({"files": normalized, "intended_tracks": intended}):
            return json.dumps({"ok": False, "error": "Duplicate or ambiguous album tracks."})
        base_url, api_key, settings = services["slskd_config"]()
        queue_download_files(
            base_url, {"X-API-KEY": api_key}, username, normalized, http_client=http_client
        )
        import_started = False
        if artist.strip() and album.strip():
            candidate = {
                "username": username,
                "folder": folder or Path(normalized[0]["filename"].replace("\\", "/")).parent.name,
                "files": normalized,
                "intended_tracks": intended,
                "quality_summary": quality_summary,
            }
            services["start_import_watcher"](artist.strip(), album.strip(), candidate, settings)
            import_started = True
        return json.dumps({
            "ok": True, "status": "queued",
            "username": username, "file_count": len(normalized),
            "import_monitor_started": import_started,
            "message": "Candidate queued. The album will be moved into the library after all files finish." if import_started else "Candidate queued.",
        }, ensure_ascii=False)
    except (http_client.HTTPError, ValueError, TypeError) as exc:
        return json.dumps({
            "ok": False, "error": f"Could not queue candidate ({type(exc).__name__}).",
            "detail": str(exc)[:300],
        }, ensure_ascii=False)
