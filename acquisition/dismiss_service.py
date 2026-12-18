"""Dismiss acquisition jobs after confirming any required source cleanup."""

import json
import sqlite3

from acquisition.lifecycle import cleanup_required


def _clean_source(candidate, saved_settings, services):
    try:
        base_url, api_key, current_settings = services["slskd_config"]()
        download_root = (
            current_settings.get("slskd_downloads_path")
            or saved_settings.get("slskd_downloads_path")
            or services["settings_defaults"]["slskd_downloads_path"]
        )
        return services["cancel_and_clean_source"](
            download_root, candidate, base_url, {"X-API-KEY": api_key}
        )
    except Exception:
        return False


def dismiss_acquisition(artist, album, *, services):
    """Verify cleanup and persist dismissal under the shared transition lock."""
    services["init"]()
    music_key = services["music_key"]
    identity = (music_key(artist), music_key(album))
    clock = services["clock"]
    with services["transition_lock"], sqlite3.connect(services["db_path"], timeout=10) as db:
        row = db.execute(
            "SELECT status, details_json, candidate_json, settings_json "
            "FROM discovery_acquisitions WHERE artist_key=? AND album_key=?",
            identity,
        ).fetchone()
        if not row:
            return json.dumps({"ok": False, "error": "Acquisition not found."})
        status, details_json, candidate_json, settings_json = row
        if status == "dismissed":
            return json.dumps({
                "ok": True, "status": "dismissed", "message": "Acquisition is already dismissed."
            })
        def _load_json_dict(raw):
            try:
                parsed = json.loads(raw or "{}")
            except (ValueError, TypeError):
                return {}
            return parsed if isinstance(parsed, dict) else {}

        details = _load_json_dict(details_json)
        candidate = _load_json_dict(candidate_json)
        saved_settings = _load_json_dict(settings_json)

        files = candidate.get("files") or []
        source_cleanup_required = cleanup_required(status, details)
        if files:
            if not _clean_source(candidate, saved_settings, services):
                return json.dumps({
                    "ok": False,
                    "error": (
                        "Could not safely cancel this source and remove its download files. "
                        "Nothing was dismissed; check the download folder and acquisition settings."
                    ),
                })
        elif source_cleanup_required:
            return json.dumps({
                "ok": False,
                "error": (
                    "The acquisition may have download files, but its source file inventory is missing. "
                    "For safety, the card was not dismissed and no files were deleted."
                ),
            })

        details.update({"status": "dismissed", "dismissed_at": clock(), "cleanup_confirmed": True})
        db.execute(
            "UPDATE discovery_acquisitions SET status='dismissed', details_json=?, updated_at=? "
            "WHERE artist_key=? AND album_key=?",
            (json.dumps(details, ensure_ascii=False), clock(), *identity),
        )
        db.commit()
    return json.dumps({
        "ok": True, "status": "dismissed",
        "message": "Acquisition dismissed and its safely identified download files were removed.",
    })
