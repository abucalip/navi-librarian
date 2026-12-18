"""Fail-safe cleanup of a single verified slskd acquisition source folder.

All network and application-specific behavior is injected by the caller so this
module can be tested directly without importing the MCP/FastAPI application.
The implementation intentionally preserves the legacy cleanup preflight and
refusal behavior; it never recursively deletes a directory.
"""
import os
import stat
from pathlib import Path

from integrations.slskd.transfers import state_tokens


def clean_acquisition_source(
    download_root, candidate, base_url, headers, *,
    safe_folder_name, download_transfer_files, http_client, retained=None,
):
    """
    Cancel only transfers belonging to the exact remote album directory.

    Preflight every local file before changing anything. Refuse cleanup if
    source identity or local file ownership is ambiguous.
    """
    import re
    from urllib.parse import quote

    def normalized_path(value):
        """Normalize a relative remote path, rejecting ambiguous components."""
        raw = str(value or "").replace("\\", "/")
        # slskd paths must be relative. Do not silently normalize absolute,
        # drive-qualified, repeated-separator, or dot-segment paths into a
        # different path that could be mistaken for the expected source.
        if not raw or raw.startswith("/") or re.match(r"^[a-zA-Z]:", raw):
            return None

        parts = raw.split("/")
        if any(part in ("", ".", "..") for part in parts):
            return None

        return "/".join(parts).casefold()

    def basename(value):
        return str(value or "").replace("\\", "/").rsplit("/", 1)[-1]

    def transfer_directory(item):
        """Return a validated transfer directory, or None if identity conflicts."""
        filename = str(item.get("filename") or "")
        normalized_filename = normalized_path(filename)
        if normalized_filename is None:
            return None

        filename_directory = (
            normalized_filename.rsplit("/", 1)[0]
            if "/" in normalized_filename
            else None
        )
        advertised_directory = item.get("_transfer_directory")

        if advertised_directory is None:
            return filename_directory

        normalized_directory = normalized_path(advertised_directory)
        if normalized_directory is None:
            return None

        # When both fields provide a source path, they must agree. Otherwise a
        # stale or inconsistent directory field could authorize cancelling a
        # same-named file from a different remote folder.
        if (
            filename_directory is not None
            and filename_directory != normalized_directory
        ):
            return None

        return normalized_directory

    username = str(candidate.get("username") or "")
    files = candidate.get("files") or []

    if not username or not files:
        return False

    # Build an unambiguous expected-track inventory.
    expected_by_name = {}
    remote_directories = set()

    for item in files:
        filename = str(item.get("filename") or "")
        name = basename(filename)

        try:
            size = int(item.get("size"))
        except (TypeError, ValueError):
            return False

        # A missing or invalid advertised size makes safe cleanup impossible.
        if not name or size <= 0:
            return False

        remote_path = normalized_path(filename)
        if remote_path is None or "/" not in remote_path:
            return False

        remote_directory = remote_path.rsplit("/", 1)[0]
        remote_directories.add(remote_directory)

        key = name.casefold()

        # Duplicate basenames make local file ownership ambiguous.
        if key in expected_by_name:
            return False

        expected_by_name[key] = {
            "name": name,
            "size": size,
            "retained": item.get("retained", False),
        }

    # Every advertised track must belong to one identifiable remote directory.
    if len(remote_directories) != 1:
        return False

    expected_remote_directory = next(iter(remote_directories))

    # Reject a symlink at the configured path before resolving it.
    try:
        original_root = Path(download_root).expanduser()
        if original_root.is_symlink():
            return False
        root = original_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False

    if not root.is_dir():
        return False

    try:
        root_stat = root.stat()
        root_identity = (root_stat.st_dev, root_stat.st_ino)
    except OSError:
        return False

    wanted = safe_folder_name(candidate.get("folder"))
    if not wanted:
        return False

    direct = root / wanted

    # Do not follow a symlink, even if it points inside the download root.
    if direct.is_symlink():
        return False

    if direct.is_dir():
        targets = [direct]
    elif direct.exists():
        # A file or other object with the expected folder name is ambiguous.
        return False
    else:
        try:
            targets = []
            for current, dirs, _files in os.walk(root, followlinks=False):
                dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
                if wanted in dirs:
                    candidate_path = Path(current) / wanted
                    if candidate_path.is_dir() and not candidate_path.is_symlink():
                        targets.append(candidate_path)
        except OSError:
            return False

    # Never guess which of multiple same-named folders belongs to this job.
    if len(targets) > 1:
        return False

    target = targets[0] if targets else None

    planned_deletions = []
    target_identity = None

    # Preflight the entire local folder. Nothing has been cancelled or
    # deleted yet. Any unexpected entry aborts cleanup.
    if target is not None:
        try:
            resolved_target = target.resolve(strict=True)

            if (
                resolved_target == root
                or root not in resolved_target.parents
                or target.is_symlink()
            ):
                return False

            target_stat = target.lstat()
            if not stat.S_ISDIR(target_stat.st_mode):
                return False
            target_identity = (target_stat.st_dev, target_stat.st_ino)

            for actual in target.iterdir():
                # Never follow symlinks, recurse into directories, or remove
                # special files.
                if actual.is_symlink() or not actual.is_file():
                    return False

                actual_name = actual.name
                key = actual_name.casefold()

                expected = expected_by_name.get(key)

                try:
                    actual_stat = actual.stat(follow_symlinks=False)
                except OSError:
                    return False

                if not stat.S_ISREG(actual_stat.st_mode):
                    return False
                actual_size = actual_stat.st_size

                if expected is not None:
                    # Exact-name tracks may be incomplete downloads, but
                    # must not exceed their advertised size.
                    if actual_size > expected["size"]:
                        return False

                    planned_deletions.append({
                        "expected": expected,
                        "name": actual.name,
                        "device": actual_stat.st_dev,
                        "inode": actual_stat.st_ino,
                        "size": actual_stat.st_size,
                    })
                    continue

                # Collision-suffixed files are identifiable only when
                # exactly one expected track matches and the size is exact.
                collision_matches = []

                for expected_item in expected_by_name.values():
                    expected_name = expected_item["name"]
                    expected_size = expected_item["size"]

                    stem = Path(expected_name).stem
                    suffix = Path(expected_name).suffix

                    pattern = re.compile(
                        r"^"
                        + re.escape(stem)
                        + r"_\d+"
                        + re.escape(suffix)
                        + r"$",
                        re.IGNORECASE,
                    )

                    if (
                        pattern.fullmatch(actual_name)
                        and actual_size == expected_size
                    ):
                        collision_matches.append(expected_item)

                if len(collision_matches) != 1:
                    # An unrelated or ambiguous file means we cannot
                    # safely claim that cleanup is complete.
                    return False

                planned_deletions.append({
                    "expected": collision_matches[0],
                    "name": actual.name,
                    "device": actual_stat.st_dev,
                    "inode": actual_stat.st_ino,
                    "size": actual_stat.st_size,
                })

        except (OSError, RuntimeError):
            return False

    # Inspect the peer's current transfers. Do not cancel by basename alone.
    try:
        tracked = download_transfer_files(
            base_url, headers, username
        )
    except Exception:
        return False

    active_states = {
        "queued",
        "initializing",
        "requested",
        "inprogress",
        "transferring",
        "downloading",
    }

    transfers_to_cancel = []

    for item in tracked:
        name = basename(item.get("filename"))
        expected = expected_by_name.get(name.casefold())

        if expected is None or expected["retained"]:
            continue

        if not state_tokens(item.get("state")) & active_states:
            continue

        # A tracked file's directory must be explicit. If it is missing,
        # derive it only from a full remote filename.
        normalized_tracked_directory = transfer_directory(item)

        if normalized_tracked_directory is None:
            return False

        # A known, different directory belongs to a different remote file:
        # leave it alone.
        if normalized_tracked_directory != expected_remote_directory:
            continue

        # For the matching remote directory, require an identifiable
        # transfer ID and consistent advertised size.
        try:
            tracked_size = int(item.get("size"))
        except (TypeError, ValueError):
            return False

        if tracked_size != expected["size"]:
            return False

        file_id = str(item.get("id") or "")
        if not file_id:
            return False

        transfers_to_cancel.append((file_id, name.casefold()))

    # All checks above are read-only. Only now begin cancelling transfers.
    for file_id, _name in transfers_to_cancel:
        try:
            response = http_client.delete(
                f"{base_url}/api/v0/transfers/downloads/"
                f"{quote(username, safe='')}/"
                f"{quote(file_id, safe='')}",
                headers=headers,
                timeout=8,
            )

            if response.status_code not in (200, 202, 204, 404):
                return False

        except http_client.HTTPError:
            return False

    # Verify that no active transfer remains for this exact source directory.
    try:
        remaining = download_transfer_files(
            base_url, headers, username
        )
    except Exception:
        return False

    for item in remaining:
        name = basename(item.get("filename"))
        expected = expected_by_name.get(name.casefold())

        if expected is None or expected["retained"]:
            continue

        if not state_tokens(item.get("state")) & active_states:
            continue

        normalized_directory = transfer_directory(item)

        if normalized_directory is None:
            return False

        if normalized_directory == expected_remote_directory:
            # Cancellation is not confirmed; do not delete local files.
            return False

    # Transfers are now confirmed stopped. Re-open the directory chain with
    # no-follow flags and pin it by file descriptor before deleting anything.
    # All unlink operations are relative to that pinned directory, so a path
    # replaced by a symlink cannot redirect deletion outside the album folder.
    directory_fds = []
    try:
        directory_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        # Walk the absolute root from / one component at a time. O_NOFOLLOW
        # on only the final path would still allow a replaced parent component
        # to redirect the open outside the previously verified root.
        root_fd = os.open(os.path.sep, directory_flags)
        directory_fds.append(root_fd)
        for component in root.parts[1:]:
            child_fd = os.open(component, directory_flags, dir_fd=root_fd)
            os.close(root_fd)
            directory_fds.pop()
            root_fd = child_fd
            directory_fds.append(root_fd)

        opened_root_stat = os.fstat(root_fd)
        if (opened_root_stat.st_dev, opened_root_stat.st_ino) != root_identity:
            return False

        if target is not None:
            relative_parts = target.relative_to(root).parts
            if not relative_parts or target_identity is None:
                return False

            parent_fd = root_fd
            for component in relative_parts[:-1]:
                child_fd = os.open(component, directory_flags, dir_fd=parent_fd)
                directory_fds.append(child_fd)
                parent_fd = child_fd

            target_name = relative_parts[-1]
            target_fd = os.open(target_name, directory_flags, dir_fd=parent_fd)
            directory_fds.append(target_fd)

            opened_target_stat = os.fstat(target_fd)
            if (opened_target_stat.st_dev, opened_target_stat.st_ino) != target_identity:
                return False

            named_target_stat = os.stat(
                target_name, dir_fd=parent_fd, follow_symlinks=False
            )
            if (
                not stat.S_ISDIR(named_target_stat.st_mode)
                or (named_target_stat.st_dev, named_target_stat.st_ino) != target_identity
            ):
                return False

            # Refuse partial cleanup if the directory contents changed since
            # preflight. Then verify every file identity before unlinking.
            planned_names = {item["name"] for item in planned_deletions}
            if set(os.listdir(target_fd)) != planned_names:
                return False

            for item in planned_deletions:
                current = os.stat(
                    item["name"], dir_fd=target_fd, follow_symlinks=False
                )
                if (
                    not stat.S_ISREG(current.st_mode)
                    or current.st_dev != item["device"]
                    or current.st_ino != item["inode"]
                    or current.st_size != item["size"]
                ):
                    return False

            complete = [item for item in planned_deletions if item["size"] == item["expected"]["size"]]
            if retained is not None:
                keys = {item["expected"]["name"].casefold() for item in complete}
                if len(keys) != len(complete):
                    return False
            for item in planned_deletions:
                if retained is not None and item["size"] == item["expected"]["size"]:
                    continue
                os.unlink(item["name"], dir_fd=target_fd)

            # Remove only the same directory inode, and only when empty.
            named_target_stat = os.stat(
                target_name, dir_fd=parent_fd, follow_symlinks=False
            )
            if (
                not stat.S_ISDIR(named_target_stat.st_mode)
                or (named_target_stat.st_dev, named_target_stat.st_ino) != target_identity
            ):
                return False
            if retained is None or not complete:
                os.rmdir(target_name, dir_fd=parent_fd)
            if retained is not None:
                retained.extend(dict(item, folder=str(resolved_target)) for item in complete)
        elif planned_deletions:
            return False

    except (OSError, RuntimeError, ValueError):
        return False
    finally:
        for fd in reversed(directory_fds):
            try:
                os.close(fd)
            except OSError:
                pass

    return True
