"""HTTP API for server-side audio metadata editing, MusicBrainz matching, and cover.jpg updates."""

from __future__ import annotations

import base64
import logging
import os
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.api.dependencies import get_librarian
from app.api.search import owned_view
from app.services.metadata_health import (
    TAG_HEALTH_FILTERS,
    MetadataHealthIgnoreStore,
    compute_library_tag_health,
)
from app.services.metadata_editor import (
    CAA_API_BASE,
    MetadataSnapshotStore,
    build_mb_album_diff,
    download_cover_bytes,
    extract_mbid,
    fetch_caa_covers,
    fetch_mb_release_detail,
    read_file_tags,
    resolve_music_path,
    revert_album_cover,
    search_mb_recordings,
    search_mb_releases,
    write_album_cover,
    write_file_tags,
)
from integrations.navidrome.client import NavidromeAPIError, api_call as navidrome_api_call
from settings.music_paths import default_music_dir

router = APIRouter(prefix="/api/metadata-edit")
logger = logging.getLogger(__name__)

SNAPSHOT_DB_NAME = "metadata_edit_snapshots.db"


def _music_root(librarian: Any) -> Path:
    configured = getattr(librarian, "NAVIDROME_MUSIC_DIR", None) or getattr(librarian, "MUSIC_DIR", None)
    if configured:
        return Path(configured)
    return default_music_dir(os.environ, Path.is_dir)


def _snapshot_store(librarian: Any) -> MetadataSnapshotStore:
    return MetadataSnapshotStore(Path(librarian.DATA_DIR) / SNAPSHOT_DB_NAME)


def _ignore_store(librarian: Any) -> MetadataHealthIgnoreStore:
    return MetadataHealthIgnoreStore(Path(librarian.DATA_DIR) / SNAPSHOT_DB_NAME)


def _navidrome_call(librarian: Any, method: str, **params: Any) -> dict[str, Any]:
    if hasattr(librarian, "api_call"):
        return librarian.api_call(method, **params)
    return navidrome_api_call(method, librarian._navidrome_config, **params)


def _trigger_navidrome_scan(librarian: Any) -> bool:
    try:
        _navidrome_call(librarian, "startScan")
        return True
    except Exception:  # pylint: disable=broad-exception-caught
        logger.warning("Failed to trigger Navidrome startScan after metadata edit", exc_info=True)
        return False


def _related_navidrome_album_ids(librarian: Any, album_id: str) -> list[str]:
    """Return all Navidrome album IDs merged into ``album_id`` in the owned index."""
    try:
        view = owned_view(librarian)
    except Exception:  # pylint: disable=broad-exception-caught
        return [album_id]
    data = getattr(view, "data", None)
    album_id_map = getattr(data, "album_id_map", None) or {}
    if not album_id_map:
        return [album_id]
    canonical = album_id_map.get(album_id, album_id)
    related = [canonical] + [src for src, target in album_id_map.items() if target == canonical]
    if album_id not in related:
        related.insert(0, album_id)
    # Preserve order while deduplicating.
    return list(dict.fromkeys(related))


def _candidate_song_ids_for_stale_album(
    librarian: Any,
    album_id: str,
    album_ids: list[str],
    store: MetadataSnapshotStore,
) -> list[str]:
    """Collect known Navidrome song IDs for an album whose album_id may have changed on rescan."""
    candidates: list[str] = []
    snap = store.peek_latest_snapshot(f"album:{album_id}")
    if snap:
        for sid in snap.get("song_ids") or []:
            if sid and sid not in candidates:
                candidates.append(str(sid))
    try:
        view = owned_view(librarian)
    except Exception:  # pylint: disable=broad-exception-caught
        view = None
    data = getattr(view, "data", None) if view is not None else None
    if data is not None:
        id_set = set(album_ids)
        for song in getattr(data, "songs", None) or []:
            if str(song.get("albumId") or "") in id_set:
                sid = str(song.get("id") or "")
                if sid and sid not in candidates:
                    candidates.append(sid)
                    if len(candidates) >= 3:
                        break
    return candidates[:3]


def _resolve_stale_album_response(
    librarian: Any,
    album_id: str,
    album_ids: list[str],
) -> dict[str, Any] | None:
    """Recover the current Navidrome album when tag edits caused Navidrome to assign a new album ID."""
    store = _snapshot_store(librarian)
    aliased = store.get_alias(album_id)
    if aliased and aliased != album_id:
        try:
            return _navidrome_call(librarian, "getAlbum", id=aliased)
        except NavidromeAPIError:
            pass

    for song_id in _candidate_song_ids_for_stale_album(librarian, album_id, album_ids, store):
        try:
            song_resp = _navidrome_call(librarian, "getSong", id=song_id)
        except NavidromeAPIError:
            continue
        new_album_id = str((song_resp.get("song") or {}).get("albumId") or "")
        if not new_album_id or new_album_id == album_id:
            continue
        try:
            album_resp = _navidrome_call(librarian, "getAlbum", id=new_album_id)
        except NavidromeAPIError:
            continue
        store.record_alias(album_id, new_album_id)
        return album_resp
    return None


def _load_album_tracks(librarian: Any, album_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    album_ids = _related_navidrome_album_ids(librarian, album_id)
    album: dict[str, Any] = {}
    songs: list[dict[str, Any]] = []
    seen_song_ids: set[str] = set()
    for idx, aid in enumerate(album_ids):
        try:
            resp = _navidrome_call(librarian, "getAlbum", id=aid)
        except NavidromeAPIError as exc:
            if idx == 0 and aid == album_id:
                recovered = _resolve_stale_album_response(librarian, album_id, album_ids)
                if recovered is None:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                resp = recovered
            else:
                continue
        alb = resp.get("album") or {}
        if not album:
            album = alb
        for song in alb.get("song") or []:
            sid = str(song.get("id") or "")
            if sid and sid in seen_song_ids:
                continue
            if sid:
                seen_song_ids.add(sid)
            songs.append(song)
    if not songs:
        raise HTTPException(status_code=404, detail="Album has no songs in Navidrome")

    if len(album_ids) > 1:
        songs.sort(
            key=lambda s: (
                int(s.get("discNumber") or 0),
                int(s.get("track") or 0),
                str(s.get("path") or ""),
            )
        )

    root = _music_root(librarian).resolve()
    loaded: list[dict[str, Any]] = []
    for song in songs:
        raw_path = song.get("path") or ""
        try:
            full_path = resolve_music_path(root, raw_path, require_exists=True)
            tags = read_file_tags(full_path)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rel_path = str(full_path.relative_to(root))
        loaded.append(
            {
                "song_id": str(song.get("id") or ""),
                "relative_path": rel_path,
                "filename": full_path.name,
                "full_path": full_path,
                "duration_sec": int(song.get("duration") or 0),
                "tags": tags,
            }
        )
    return album, loaded


def _album_folder_rel(tracks: list[dict[str, Any]]) -> str:
    first_rel = tracks[0]["relative_path"]
    parent = str(Path(first_rel).parent)
    return "" if parent == "." else parent


class AlbumTrackEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    song_id: str
    disc_number: str | None = None
    track_number: str | None = None
    title: str | None = None
    artist: str | None = None
    composer: str | None = None
    mb_recording_id: str | None = None


class ManualAlbumEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    album: str | None = None
    album_artist: str | None = None
    date: str | None = None
    original_date: str | None = None
    genre: str | None = None
    label: str | None = None
    catalog_number: str | None = None
    release_type: str | None = None
    mb_release_id: str | None = None
    tracks: list[AlbumTrackEdit] = Field(default_factory=list)


class ManualSongEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    artist: str | None = None
    composer: str | None = None
    track_number: str | None = None
    disc_number: str | None = None
    mb_recording_id: str | None = None


class MBMatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    release_mbid: str
    track_mapping: dict[str, str] = Field(default_factory=dict)
    excluded_song_ids: set[str] = Field(default_factory=set)


class MBApplyRequest(MBMatchRequest):
    selected_album_fields: list[str] = Field(default_factory=list)
    selected_track_fields: list[str] = Field(default_factory=list)
    update_cover: bool = False


class CoverUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    caa_url: str | None = None
    image_base64: str | None = None


class TagHealthIgnoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ignored: bool = True


class TagHealthBulkIgnoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    album_ids: list[str] = Field(min_length=1, max_length=200)
    ignored: bool = True


class TagHealthAutoMatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    album_ids: list[str] = Field(min_length=1, max_length=25)
    min_score: int = Field(default=90, ge=70, le=100)
    dry_run: bool = False
    update_cover: bool = False


@router.get("/album/{album_id}")
def get_album_metadata(album_id: str, librarian=Depends(get_librarian)):
    album, tracks = _load_album_tracks(librarian, album_id)
    store = _snapshot_store(librarian)
    resolved_album_id = str(album.get("id") or album_id)
    first_tags = tracks[0]["tags"]
    return {
        "album_id": resolved_album_id,
        "folder_path": _album_folder_rel(tracks),
        "album": first_tags.get("album") or album.get("name") or "",
        "album_artist": first_tags.get("album_artist") or album.get("artist") or "",
        "date": first_tags.get("date") or (str(album.get("year")) if album.get("year") else ""),
        "original_date": first_tags.get("original_date") or "",
        "genre": first_tags.get("genre") or album.get("genre") or "",
        "label": first_tags.get("label") or "",
        "catalog_number": first_tags.get("catalog_number") or "",
        "release_type": first_tags.get("release_type") or "",
        "mb_release_id": first_tags.get("mb_release_id") or "",
        "can_revert_metadata": store.has_snapshot_for_album("album", resolved_album_id),
        "can_revert_cover": store.has_snapshot_for_album("cover", resolved_album_id),
        "tracks": [
            {
                "song_id": t["song_id"],
                "filename": t["filename"],
                "relative_path": t["relative_path"],
                "disc_number": t["tags"].get("disc_number") or "",
                "track_number": t["tags"].get("track_number") or "",
                "title": t["tags"].get("title") or "",
                "artist": t["tags"].get("artist") or "",
                "composer": t["tags"].get("composer") or "",
                "mb_recording_id": t["tags"].get("mb_recording_id") or "",
                "duration_sec": int(t.get("duration_sec") or 0),
            }
            for t in tracks
        ],
    }


@router.post("/album/{album_id}")
def save_album_metadata(album_id: str, body: ManualAlbumEditRequest, librarian=Depends(get_librarian)):
    _, tracks = _load_album_tracks(librarian, album_id)
    store = _snapshot_store(librarian)

    album_updates = {
        k: v
        for k, v in body.model_dump(exclude={"tracks"}, exclude_unset=True).items()
        if v is not None
    }
    track_edits_by_id = {t.song_id: t.model_dump(exclude={"song_id"}, exclude_unset=True) for t in body.tracks}

    snapshot_files: list[dict[str, Any]] = []
    updated_count = 0
    for trk in tracks:
        merged = dict(album_updates)
        if trk["song_id"] in track_edits_by_id:
            for k, v in track_edits_by_id[trk["song_id"]].items():
                if v is not None:
                    merged[k] = v
        if not merged:
            continue
        prev = write_file_tags(trk["full_path"], merged)
        snapshot_files.append({"relative_path": trk["relative_path"], "tags": prev})
        updated_count += 1

    if snapshot_files:
        store.save_snapshot(
            f"album:{album_id}",
            {"files": snapshot_files, "song_ids": [t["song_id"] for t in tracks if t.get("song_id")]},
        )

    scan_triggered = _trigger_navidrome_scan(librarian)
    return {"ok": True, "updated_files": updated_count, "scan_triggered": scan_triggered}


@router.post("/album/{album_id}/revert")
def revert_album_metadata(album_id: str, librarian=Depends(get_librarian)):
    store = _snapshot_store(librarian)
    snap = store.pop_latest_snapshot_for_album("album", album_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="No metadata snapshot available to revert")
    root = _music_root(librarian)
    restored = 0
    for item in snap.get("files") or []:
        full_path = resolve_music_path(root, item["relative_path"], require_exists=True)
        write_file_tags(full_path, item["tags"])
        restored += 1
    scan_triggered = _trigger_navidrome_scan(librarian)
    return {"ok": True, "restored_files": restored, "scan_triggered": scan_triggered}


@router.get("/song/{song_id}")
def get_song_metadata(song_id: str, librarian=Depends(get_librarian)):
    try:
        resp = _navidrome_call(librarian, "getSong", id=song_id)
    except NavidromeAPIError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    song = resp.get("song") or {}
    raw_path = song.get("path") or ""
    root = _music_root(librarian).resolve()
    try:
        full_path = resolve_music_path(root, raw_path, require_exists=True)
        tags = read_file_tags(full_path)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rel_path = str(full_path.relative_to(root))

    store = _snapshot_store(librarian)
    return {
        "song_id": song_id,
        "relative_path": rel_path,
        "filename": full_path.name,
        "title": tags.get("title") or song.get("title") or "",
        "artist": tags.get("artist") or song.get("artist") or "",
        "composer": tags.get("composer") or "",
        "track_number": tags.get("track_number") or "",
        "disc_number": tags.get("disc_number") or "",
        "mb_recording_id": tags.get("mb_recording_id") or "",
        "can_revert": store.has_snapshot(f"song:{song_id}"),
    }


@router.post("/song/{song_id}")
def save_song_metadata(song_id: str, body: ManualSongEditRequest, librarian=Depends(get_librarian)):
    try:
        resp = _navidrome_call(librarian, "getSong", id=song_id)
    except NavidromeAPIError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    song = resp.get("song") or {}
    raw_path = song.get("path") or ""
    root = _music_root(librarian).resolve()
    try:
        full_path = resolve_music_path(root, raw_path, require_exists=True)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rel_path = str(full_path.relative_to(root))

    updates = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if updates:
        prev = write_file_tags(full_path, updates)
        _snapshot_store(librarian).save_snapshot(f"song:{song_id}", {"relative_path": rel_path, "tags": prev})

    scan_triggered = _trigger_navidrome_scan(librarian)
    return {"ok": True, "scan_triggered": scan_triggered}


@router.post("/song/{song_id}/revert")
def revert_song_metadata(song_id: str, librarian=Depends(get_librarian)):
    store = _snapshot_store(librarian)
    snap = store.pop_latest_snapshot(f"song:{song_id}")
    if snap is None:
        raise HTTPException(status_code=404, detail="No song snapshot available to revert")
    full_path = resolve_music_path(_music_root(librarian), snap["relative_path"], require_exists=True)
    write_file_tags(full_path, snap["tags"])
    scan_triggered = _trigger_navidrome_scan(librarian)
    return {"ok": True, "scan_triggered": scan_triggered}


TagScope = Literal["album", "song"]


@router.get("/{kind}/{target}/history")
def list_tag_history(
    kind: TagScope, target: str, before: int | None = Query(None, gt=0),
    limit: int = Query(20, ge=1, le=100), librarian=Depends(get_librarian),
):
    revisions = _snapshot_store(librarian).tag_history(kind, target, before=before, limit=limit)
    return {"revisions": revisions}


@router.get("/{kind}/{target}/history/{revision}")
def get_tag_revision(kind: TagScope, target: str, revision: int, librarian=Depends(get_librarian)):
    rows = _snapshot_store(librarian).tag_history(kind, target, revision=revision)
    if not rows:
        raise HTTPException(status_code=404, detail="Tag revision not found")
    return rows[0]


@router.post("/{kind}/{target}/history/{revision}/restore")
def restore_tag_revision(kind: TagScope, target: str, revision: int, librarian=Depends(get_librarian)):
    files = get_tag_revision(kind, target, revision, librarian)["files"]
    if kind == "album":
        _, tracks = _load_album_tracks(librarian, target)
        paths = {track["relative_path"] for track in tracks}
    else:
        paths = {get_song_metadata(target, librarian)["relative_path"]}
    # Validate every target and back up current tags before the first write.
    if not files or any(item["relative_path"] not in paths for item in files):
        raise HTTPException(status_code=409, detail="Revision files no longer belong to this target")
    root = _music_root(librarian)
    try:
        targets = [resolve_music_path(root, item["relative_path"], require_exists=True) for item in files]
        backup = [{"relative_path": item["relative_path"], "tags": read_file_tags(path)}
                  for path, item in zip(targets, files, strict=True)]
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=409, detail="Cannot read all revision files") from exc
    snapshot = {"files": backup, "song_ids": [t["song_id"] for t in tracks]} if kind == "album" else backup[0]
    _snapshot_store(librarian).save_snapshot(f"{kind}:{target}", snapshot)
    for path, item in zip(targets, files, strict=True):
        write_file_tags(path, item["tags"])
    return {"ok": True, "restored_files": len(files), "scan_triggered": _trigger_navidrome_scan(librarian)}


def _local_release_context(librarian: Any, album_id: str | None) -> dict[str, Any] | None:
    clean_id = str(album_id or "").strip()
    if not clean_id:
        return None
    try:
        album, tracks = _load_album_tracks(librarian, clean_id)
        first_tags = tracks[0]["tags"]
        return {
            "album": first_tags.get("album") or album.get("name") or "",
            "album_artist": first_tags.get("album_artist") or album.get("artist") or "",
            "date": first_tags.get("date") or (str(album.get("year")) if album.get("year") else ""),
            "barcode": first_tags.get("barcode") or "",
            "label": first_tags.get("label") or "",
            "catalog_number": first_tags.get("catalog_number") or "",
            "track_count": len(tracks),
        }
    except HTTPException:
        pass
    try:
        view = owned_view(librarian)
        data = getattr(view, "data", None)
        for alb in getattr(data, "albums", None) or ():
            if str(alb.get("id") or "") == clean_id:
                return {
                    "album": alb.get("name") or "",
                    "album_artist": alb.get("artist") or "",
                    "date": str(alb.get("year") or ""),
                    "track_count": int(alb.get("song_count") or 0) or None,
                }
    except Exception:  # pylint: disable=broad-exception-caught
        return None
    return None


def _evaluate_suggested_match(
    album: dict[str, Any],
    tracks: list[dict[str, Any]],
    *,
    min_candidate_score: int = 60,
    min_confident_score: int = 85,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Find the best MusicBrainz candidate for an album and evaluate timing match."""
    first_tags = tracks[0]["tags"]
    title = (first_tags.get("album") or album.get("name") or "").strip()
    artist = (first_tags.get("album_artist") or album.get("artist") or "").strip()
    query = " ".join(part for part in (artist, title) if part)
    if not query:
        return None, None
    context = {
        "album": title,
        "album_artist": artist,
        "date": first_tags.get("date") or (str(album.get("year")) if album.get("year") else ""),
        "barcode": first_tags.get("barcode") or "",
        "label": first_tags.get("label") or "",
        "catalog_number": first_tags.get("catalog_number") or "",
        "track_count": len(tracks),
    }
    candidates = search_mb_releases(query=query, limit=5, local_context=context)
    if not candidates:
        return None, None
    top = candidates[0]
    score = int(top.get("match_score") or 0)
    if score < min_candidate_score:
        return None, None

    matched_tracks: int | None = None
    max_delta: int | None = None
    diff: dict[str, Any] | None = None
    confident = False
    if int(top.get("track_count") or 0) == len(tracks) and top.get("mbid"):
        try:
            mb_release = fetch_mb_release_detail(top["mbid"])
            diff = build_mb_album_diff(tracks, mb_release)
            matched_tracks = sum(1 for td in diff["track_diffs"] if td["matched"])
            deltas = [abs(td["duration_delta_sec"]) for td in diff["track_diffs"] if td.get("duration_delta_sec") is not None]
            max_delta = max(deltas) if deltas else None
            confident = (
                score >= min_confident_score
                and matched_tracks == len(tracks)
                and (max_delta is None or max_delta <= 3)
            )
        except (ValueError, httpx.HTTPError):
            diff = None

    suggestion = {
        **top,
        "matched_tracks": matched_tracks,
        "total_tracks": len(tracks),
        "max_duration_delta_sec": max_delta,
        "confident": confident,
    }
    return suggestion, diff


@router.get("/musicbrainz/releases")
def search_musicbrainz_releases(
    query: str | None = Query(default=None),
    mbid: str | None = Query(default=None),
    album_id: str | None = Query(default=None),
    librarian=Depends(get_librarian),
):
    local_context = _local_release_context(librarian, album_id)
    try:
        return {"releases": search_mb_releases(query=query, mbid_or_url=mbid, local_context=local_context)}
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"MusicBrainz lookup failed: {exc}") from exc


@router.get("/album/{album_id}/suggested-match")
def get_album_suggested_match(album_id: str, librarian=Depends(get_librarian)):
    album, tracks = _load_album_tracks(librarian, album_id)
    try:
        suggestion, _ = _evaluate_suggested_match(album, tracks)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"MusicBrainz lookup failed: {exc}") from exc
    return {"album_id": str(album.get("id") or album_id), "suggestion": suggestion}


@router.get("/musicbrainz/recordings")
def search_musicbrainz_recordings(query: str = Query(min_length=1)):
    try:
        return {"recordings": search_mb_recordings(query=query)}
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"MusicBrainz recording lookup failed: {exc}") from exc


@router.get("/album/{album_id}/musicbrainz-diff")
def get_musicbrainz_album_diff(
    album_id: str,
    release_mbid: str = Query(min_length=1),
    librarian=Depends(get_librarian),
):
    return preview_musicbrainz_album(album_id, MBMatchRequest(release_mbid=release_mbid), librarian)


@router.post("/album/{album_id}/musicbrainz-diff")
def preview_musicbrainz_album(album_id: str, body: MBMatchRequest, librarian=Depends(get_librarian)):
    _, tracks = _load_album_tracks(librarian, album_id)
    return _release_diff(tracks, body)


def _release_diff(tracks, body: MBMatchRequest):
    try:
        mb_release = fetch_mb_release_detail(body.release_mbid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"MusicBrainz fetch failed: {exc}") from exc
    try:
        return build_mb_album_diff(
            tracks, mb_release, track_mapping=body.track_mapping, excluded_song_ids=body.excluded_song_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/album/{album_id}/musicbrainz-apply")
def apply_musicbrainz_album(album_id: str, body: MBApplyRequest, librarian=Depends(get_librarian)):
    if not (body.selected_album_fields or body.selected_track_fields or body.update_cover):
        return {"ok": True, "updated_files": 0, "cover_updated": False, "scan_triggered": False}

    _, tracks = _load_album_tracks(librarian, album_id)
    diff = _release_diff(tracks, body)
    unmatched = sum(not track["matched"] and not track["excluded"] for track in diff["track_diffs"])
    if unmatched:
        raise HTTPException(
            status_code=409,
            detail=f"Could not safely match {unmatched} of {len(tracks)} owned tracks. "
                   "No files were changed. Choose the correct release or edit tags manually.",
        )

    allow_album = set(body.selected_album_fields)
    allow_track = set(body.selected_track_fields)

    album_updates = {
        d["field"]: d["proposed"]
        for d in diff["album_diffs"]
        if d["field"] in allow_album
    }

    store = _snapshot_store(librarian)
    snapshot_files: list[dict[str, Any]] = []
    for trk, td in zip(tracks, diff["track_diffs"], strict=True):
        if td["excluded"]:
            continue
        merged = dict(album_updates)
        merged.update({fd["field"]: fd["proposed"] for fd in td["fields"] if fd["field"] in allow_track})
        if merged:
            prev = write_file_tags(trk["full_path"], merged)
            snapshot_files.append({"relative_path": trk["relative_path"], "tags": prev})

    if snapshot_files:
        store.save_snapshot(
            f"album:{album_id}",
            {"files": snapshot_files, "song_ids": [t["song_id"] for t in tracks if t.get("song_id")]},
        )

    cover_updated = False
    if body.update_cover:
        covers = fetch_caa_covers(body.release_mbid)
        front = next((c for c in covers if c["front"]), covers[0] if covers else None)
        if front and front.get("image_url"):
            try:
                img_bytes = download_cover_bytes(front["image_url"], max_seconds=20.0)
                write_album_cover(_music_root(librarian), _album_folder_rel(tracks), img_bytes, store, album_id)
                cover_updated = True
            except (httpx.HTTPError, ValueError):
                logger.warning("Failed to fetch/write CAA cover during MB apply", exc_info=True)

    duration_mismatch_count = sum(
        1
        for td in diff["track_diffs"]
        if td.get("duration_delta_sec") is not None and abs(td["duration_delta_sec"]) > 3
    )
    scan_triggered = bool(snapshot_files or cover_updated) and _trigger_navidrome_scan(librarian)
    return {
        "ok": True,
        "updated_files": len(snapshot_files),
        "cover_updated": cover_updated,
        "scan_triggered": scan_triggered,
        "duration_mismatch_count": duration_mismatch_count,
    }


@router.get("/album/{album_id}/covers")
def list_album_covers(
    album_id: str,
    release_mbid: str | None = Query(default=None),
    librarian=Depends(get_librarian),
):
    album, tracks = _load_album_tracks(librarian, album_id)
    resolved_album_id = str(album.get("id") or album_id)
    mbid = extract_mbid(release_mbid) or extract_mbid(tracks[0]["tags"].get("mb_release_id"))
    covers = fetch_caa_covers(mbid) if mbid else []
    return {
        "album_id": resolved_album_id,
        "release_mbid": mbid or "",
        "can_revert_cover": _snapshot_store(librarian).has_snapshot_for_album("cover", resolved_album_id),
        "covers": covers,
    }


@router.post("/album/{album_id}/cover")
def update_album_cover(album_id: str, body: CoverUpdateRequest, librarian=Depends(get_librarian)):
    _, tracks = _load_album_tracks(librarian, album_id)
    image_bytes: bytes | None = None
    if body.image_base64:
        try:
            image_bytes = base64.b64decode(body.image_base64)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid base64 image payload") from exc
    elif body.caa_url:
        if not body.caa_url.startswith(CAA_API_BASE) and not body.caa_url.startswith("https://archive.org/"):
            raise HTTPException(status_code=400, detail="Cover URL must come from Cover Art Archive")
        try:
            image_bytes = download_cover_bytes(body.caa_url, max_seconds=20.0)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Failed to download cover: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        raise HTTPException(status_code=400, detail="Provide either image_base64 or caa_url")

    try:
        write_album_cover(
            _music_root(librarian),
            _album_folder_rel(tracks),
            image_bytes,
            _snapshot_store(librarian),
            album_id,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    scan_triggered = _trigger_navidrome_scan(librarian)
    return {"ok": True, "scan_triggered": scan_triggered}


@router.post("/album/{album_id}/cover/revert")
def revert_album_cover_route(album_id: str, librarian=Depends(get_librarian)):
    reverted = revert_album_cover(_music_root(librarian), _snapshot_store(librarian), album_id)
    if not reverted:
        raise HTTPException(status_code=404, detail="No cover snapshot available to revert")
    scan_triggered = _trigger_navidrome_scan(librarian)
    return {"ok": True, "scan_triggered": scan_triggered}


@router.get("/tag-health")
def get_library_tag_health(
    filter: str = Query(default="missing_mbid"),  # pylint: disable=redefined-builtin
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    librarian=Depends(get_librarian),
):
    if filter not in TAG_HEALTH_FILTERS:
        raise HTTPException(
            status_code=400,
            detail="filter must be one of: " + ", ".join(TAG_HEALTH_FILTERS),
        )
    view = owned_view(librarian)
    if view.data is None:
        return {
            "summary": {
                "total_albums": 0,
                "healthy_albums": 0,
                "health_score": 100,
                "missing_mbid_count": 0,
                "incomplete_core_tags_count": 0,
                "no_artwork_count": 0,
                "unknown_album_count": 0,
                "recently_edited_count": 0,
                "ignored_count": 0,
            },
            "total_matching": 0,
            "items": [],
        }
    ignored_ids = _ignore_store(librarian).list_ignored_ids()
    recently_edited = _snapshot_store(librarian).list_recently_edited_album_ids()
    return compute_library_tag_health(
        view.data.albums,
        view.data.songs,
        ignored_ids,
        filter_kind=filter,
        query=q,
        limit=limit,
        offset=offset,
        recently_edited=recently_edited,
    )


@router.post("/tag-health/ignore-bulk")
def set_tag_health_ignored_bulk(
    body: TagHealthBulkIgnoreRequest,
    librarian=Depends(get_librarian),
):
    updated = _ignore_store(librarian).set_ignored_bulk(body.album_ids, body.ignored)
    return {"ok": True, "updated": updated, "ignored": body.ignored}


@router.post("/tag-health/auto-match")
def auto_match_tag_health_albums(
    body: TagHealthAutoMatchRequest,
    librarian=Depends(get_librarian),
):
    """Apply high-confidence MusicBrainz matches in bulk, saving a rollback snapshot for every album."""
    store = _snapshot_store(librarian)
    matched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    total_updated = 0

    for album_id in list(dict.fromkeys(body.album_ids)):
        try:
            album, tracks = _load_album_tracks(librarian, album_id)
            suggestion, diff = _evaluate_suggested_match(
                album, tracks, min_candidate_score=body.min_score, min_confident_score=body.min_score,
            )
        except HTTPException as exc:
            skipped.append({"album_id": album_id, "reason": str(exc.detail)})
            continue
        except httpx.HTTPError as exc:
            skipped.append({"album_id": album_id, "reason": f"MusicBrainz lookup failed: {exc}"})
            continue

        if not suggestion or not suggestion.get("confident") or diff is None:
            score = suggestion.get("match_score") if suggestion else None
            skipped.append({"album_id": album_id, "reason": "No confident match", "match_score": score})
            continue

        if body.dry_run:
            matched.append({"album_id": album_id, "release_mbid": suggestion["mbid"], "match_score": suggestion["match_score"], "updated_files": 0})
            continue

        album_updates = {d["field"]: d["proposed"] for d in diff["album_diffs"] if d["changed"] and d["proposed"]}
        snapshot_files: list[dict[str, Any]] = []
        for trk, td in zip(tracks, diff["track_diffs"], strict=True):
            merged = dict(album_updates)
            merged.update({fd["field"]: fd["proposed"] for fd in td["fields"] if fd["changed"] and fd["proposed"]})
            if merged:
                prev = write_file_tags(trk["full_path"], merged)
                snapshot_files.append({"relative_path": trk["relative_path"], "tags": prev})
        if snapshot_files:
            store.save_snapshot(
                f"album:{album_id}",
                {"files": snapshot_files, "song_ids": [t["song_id"] for t in tracks if t.get("song_id")]},
            )
            total_updated += len(snapshot_files)

        if body.update_cover:
            covers = fetch_caa_covers(suggestion["mbid"])
            front = next((c for c in covers if c["front"]), covers[0] if covers else None)
            if front and front.get("image_url"):
                try:
                    img_bytes = download_cover_bytes(front["image_url"], max_seconds=20.0)
                    write_album_cover(_music_root(librarian), _album_folder_rel(tracks), img_bytes, store, album_id)
                except (httpx.HTTPError, ValueError):
                    logger.warning("Failed to fetch/write CAA cover during auto-match", exc_info=True)

        matched.append({
            "album_id": album_id,
            "release_mbid": suggestion["mbid"],
            "match_score": suggestion["match_score"],
            "updated_files": len(snapshot_files),
        })

    scan_triggered = total_updated > 0 and _trigger_navidrome_scan(librarian)
    return {
        "ok": True,
        "processed": len(list(dict.fromkeys(body.album_ids))),
        "matched": matched,
        "skipped": skipped,
        "updated_files": total_updated,
        "scan_triggered": scan_triggered,
    }


@router.post("/tag-health/{album_id}/ignore")
def set_tag_health_ignored(
    album_id: str,
    body: TagHealthIgnoreRequest,
    librarian=Depends(get_librarian),
):
    ignored = _ignore_store(librarian).set_ignored(album_id, body.ignored)
    return {"ok": True, "album_id": album_id, "ignored": ignored}
