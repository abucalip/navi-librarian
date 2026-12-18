"""Safe multi-peer completion inspection, staging assembly, and cleanup."""
from __future__ import annotations

import errno
import hashlib
import os
import stat
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import Any, Callable

from acquisition import completion
from acquisition.import_files import _copy_fd_to_directory, _open_directory_path_no_follow


def is_multi_peer_candidate(candidate: dict[str, Any] | None) -> bool:
    """True when an album candidate spans more than one Soulseek peer."""
    if not isinstance(candidate, dict):
        return False
    if candidate.get("multi_peer"):
        return True
    main_peer = str(candidate.get("username") or "").strip().casefold()
    for item in candidate.get("files") or []:
        override = str(item.get("peer_override") or "").strip().casefold()
        if override and override != main_peer:
            return True
    return False


def _file_remote_folder(item: dict[str, Any], candidate: dict[str, Any]) -> str:
    filename = str(item.get("filename") or "").replace("\\", "/")
    if "/" in filename:
        parent = filename.rsplit("/", 1)[0].rsplit("/", 1)[-1]
        if parent:
            return completion.safe_folder_name(parent)
    peer = str(item.get("peer_override") or candidate.get("username") or "").strip().casefold()
    peer_folders = candidate.get("peer_folders") or {}
    if peer and peer_folders.get(peer):
        return completion.safe_folder_name(peer_folders[peer])
    return completion.safe_folder_name(candidate.get("folder"))


def _locate_peer_folder(root: Path, wanted: str) -> tuple[Path | None, str]:
    """Locate one unambiguous, non-symlink directory under canonical download_root."""
    if not wanted:
        return None, "missing_folder_name"
    direct = root / wanted
    if direct.is_symlink():
        return None, "symlink_folder_rejected"
    if direct.is_dir():
        try:
            resolved = direct.resolve(strict=True)
        except OSError:
            return None, "folder_unresolvable"
        if root not in resolved.parents:
            return None, "folder_outside_root"
        return resolved, "ok"
    if direct.exists():
        return None, "folder_path_not_directory"

    matches: list[Path] = []
    try:
        for current, dirs, _files in os.walk(root, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
            if wanted not in dirs:
                continue
            path = Path(current) / wanted
            if path.is_symlink() or not path.is_dir():
                continue
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                continue
            if root in resolved.parents:
                matches.append(resolved)
    except OSError:
        return None, "scan_failed"

    if not matches:
        return None, "folder_not_found"
    if len(matches) > 1:
        return None, "ambiguous_folder_matches"
    return matches[0], "ok"


def _staging_dir_name(candidate: dict[str, Any], active_files: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    h.update(str(candidate.get("username") or "").encode("utf-8", errors="ignore"))
    h.update(b"\0")
    h.update(str(candidate.get("folder") or "").encode("utf-8", errors="ignore"))
    for item in sorted(active_files, key=lambda f: completion.filename_key(f.get("filename"))):
        h.update(b"\0")
        h.update(str(item.get("filename") or "").encode("utf-8", errors="ignore"))
        h.update(b":")
        h.update(str(item.get("size") or 0).encode("ascii", errors="ignore"))
    return f".discair-staged-{h.hexdigest()[:16]}"


def _stage_verified_files(
    root: Path,
    staging_name: str,
    matched_files: dict[str, tuple[Path, int]],
) -> Path | None:
    """Safely hardlink (or copy on EXDEV) verified peer files into one staging directory."""
    target = root / staging_name
    if target.is_symlink():
        return None
    if target.exists() and not target.is_dir():
        return None

    with ExitStack() as stack:
        root_fd = _open_directory_path_no_follow(root)
        stack.callback(os.close, root_fd)
        created_dir = False
        try:
            os.mkdir(staging_name, dir_fd=root_fd)
            created_dir = True
        except FileExistsError:
            pass
        dest_fd = os.open(staging_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        stack.callback(os.close, dest_fd)
        dest_stat = os.fstat(dest_fd)
        if not os.path.samestat(target.lstat(), dest_stat):
            return None

        placed: list[str] = []
        try:
            for expected_name, (src_path, expected_size) in matched_files.items():
                if src_path.is_symlink():
                    raise OSError("Refusing symlink source track during staging")
                resolved_src = src_path.resolve(strict=True)
                if root not in resolved_src.parents:
                    raise OSError("Source track escapes download root")
                src_dir_fd = _open_directory_path_no_follow(resolved_src.parent)
                try:
                    fd = os.open(
                        resolved_src.name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=src_dir_fd,
                    )
                    try:
                        info = os.fstat(fd)
                        if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
                            raise OSError("Source track size or type mismatch during staging")
                        # Skip if already identically staged from a prior poll.
                        try:
                            existing = os.stat(expected_name, dir_fd=dest_fd, follow_symlinks=False)
                            if stat.S_ISREG(existing.st_mode) and existing.st_size == expected_size:
                                continue
                            raise OSError("Conflicting file already present in staging folder")
                        except FileNotFoundError:
                            pass
                        try:
                            os.link(
                                resolved_src.name,
                                expected_name,
                                src_dir_fd=src_dir_fd,
                                dst_dir_fd=dest_fd,
                                follow_symlinks=False,
                            )
                        except OSError as exc:
                            if exc.errno not in {errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM}:
                                raise
                            _copy_fd_to_directory(fd, dest_fd, expected_name, info)
                        placed.append(expected_name)
                    finally:
                        os.close(fd)
                finally:
                    os.close(src_dir_fd)
        except OSError:
            for name in placed:
                with suppress(OSError):
                    os.unlink(name, dir_fd=dest_fd)
            if created_dir:
                with suppress(OSError):
                    os.rmdir(staging_name, dir_fd=root_fd)
            return None

    return target.resolve(strict=True)


def inspect_multi_peer_album(download_root: str | Path, candidate: dict[str, Any]) -> dict[str, Any]:
    """Verify all non-skipped tracks across peer folders and stage into one directory if needed."""
    try:
        original_root = Path(download_root).expanduser()
        if original_root.is_symlink():
            return {"path": None, "diagnostics": {"reason": "symlink_download_root_rejected"}}
        root = original_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return {"path": None, "diagnostics": {"reason": "download_root_unavailable"}}
    if not root.is_dir():
        return {"path": None, "diagnostics": {"reason": "download_root_not_directory"}}

    active_files = [
        item for item in (candidate.get("files") or [])
        if not item.get("skipped")
    ]
    if not active_files:
        return {"path": None, "diagnostics": {"reason": "no_active_files"}}
    if any(item.get("unassigned") for item in active_files):
        return {"path": None, "diagnostics": {"reason": "unassigned_tracks_remaining"}}

    # Group files by expected local folder name.
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in active_files:
        folder_name = _file_remote_folder(item, candidate)
        groups.setdefault(folder_name, []).append(item)

    matched_all: dict[str, tuple[Path, int]] = {}
    source_folders: set[Path] = set()
    missing_folders: list[str] = []

    for folder_name, group_files in groups.items():
        folder_path, status = _locate_peer_folder(root, folder_name)
        if folder_path is None:
            missing_folders.append(f"{folder_name}:{status}")
            continue
        matched = completion.match_completed_album_files(folder_path, {"files": group_files})
        if matched is None:
            return {
                "path": None,
                "diagnostics": {
                    "reason": "peer_folder_incomplete",
                    "folder": folder_name,
                    "source_folders": sorted(str(p) for p in source_folders),
                },
            }
        source_folders.add(folder_path)
        size_by_name = {
            str(f.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1]: int(f.get("size") or 0)
            for f in group_files
        }
        for expected_name, file_path in matched.items():
            if expected_name in matched_all:
                return {"path": None, "diagnostics": {"reason": "duplicate_track_basename"}}
            matched_all[expected_name] = (file_path, size_by_name.get(expected_name, 0))

    if missing_folders:
        return {
            "path": None,
            "diagnostics": {
                "reason": "waiting_for_peer_folders",
                "missing_folders": missing_folders,
            },
        }

    active_candidate = {"files": active_files}

    # If all peers happened to share the same folder name, no staging copy is needed.
    if len(source_folders) == 1:
        only_dir = next(iter(source_folders))
        if completion.match_completed_album_files(only_dir, active_candidate) is not None:
            return {
                "path": only_dir,
                "diagnostics": {
                    "multi_peer_assembled": False,
                    "source_folders": [str(only_dir)],
                    "file_count": len(matched_all),
                },
            }

    staging_name = _staging_dir_name(candidate, active_files)
    staged_dir = _stage_verified_files(root, staging_name, matched_all)
    if staged_dir is None:
        return {
            "path": None,
            "diagnostics": {
                "reason": "staging_assembly_failed",
                "source_folders": sorted(str(p) for p in source_folders),
            },
        }

    if completion.match_completed_album_files(staged_dir, active_candidate) is None:
        return {
            "path": None,
            "diagnostics": {
                "reason": "staged_folder_verification_failed",
                "staging_dir": str(staged_dir),
            },
        }

    return {
        "path": staged_dir,
        "diagnostics": {
            "multi_peer_assembled": True,
            "source_folders": sorted(str(p) for p in source_folders),
            "staging_dir": str(staged_dir),
            "file_count": len(matched_all),
        },
    }


def clean_multi_peer_sources(
    download_root: str | Path,
    candidate: dict[str, Any],
    base_url: str,
    headers: dict[str, str],
    *,
    clean_single_source: Callable[..., bool],
    retained: list[dict[str, Any]] | None = None,
) -> bool:
    """Safely cancel and clean transfers across every peer participating in a multi-peer job."""
    main_peer = str(candidate.get("username") or "").strip()
    if not main_peer:
        return False
    files = candidate.get("files") or []
    by_peer: dict[str, list[dict[str, Any]]] = {}
    for item in files:
        if item.get("unassigned") or item.get("skipped"):
            continue
        peer = str(item.get("peer_override") or main_peer).strip()
        if peer:
            by_peer.setdefault(peer, []).append(item)

    if not by_peer:
        return True

    peer_folders = candidate.get("peer_folders") or {}
    all_ok = True
    for peer, peer_files in by_peer.items():
        folder = peer_folders.get(peer.casefold()) or _file_remote_folder(peer_files[0], candidate)
        scoped_candidate = {
            "username": peer,
            "folder": folder,
            "files": peer_files,
        }
        if not clean_single_source(download_root, scoped_candidate, base_url, headers, retained=retained):
            all_ok = False
    return all_ok
