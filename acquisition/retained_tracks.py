"""Carry verified completed downloads into the next peer's album inventory."""
from contextlib import ExitStack, suppress
import errno
import os
import re
from pathlib import Path
import stat

from acquisition.completion import filename_key, safe_folder_name
from acquisition.import_files import _open_directory_path_no_follow, _copy_fd_to_directory


class FallbackFolderOccupied(OSError):
    """Another folder already occupies the fallback path; originals are intact."""


def _track_key(name):
    stem = filename_key(Path(name.replace("\\", "/")).stem)
    return tuple(re.findall(r"[^\W_]+", stem))


def plan_files(files, retained, previous):
    """Require a unique matching stem, preserving the actual encoding and size."""
    by_track = {}
    for item in files:
        by_track.setdefault(_track_key(item["filename"]), []).append(item)
    if not retained:
        return files, files
    original_keys = [_track_key(item["filename"]) for item in previous]
    if (not all(original_keys) or len(set(original_keys)) != len(original_keys)
            or any(len(by_track.get(key, [])) != 1 for key in original_keys)):
        return None
    carried = {}
    for old in retained:
        matches = by_track.get(_track_key(old["expected"]["name"]), [])
        if len(matches) != 1 or matches[0]["filename"] in carried:
            return None
        carried[matches[0]["filename"]] = old
    inventory, pending = [], []
    for item in files:
        if _track_key(item["filename"]) not in original_keys:
            continue
        old = carried.get(item["filename"])
        if old is None:
            pending.append(item)
            inventory.append(item)
        else:
            directory, sep, _ = item["filename"].replace("\\", "/").rpartition("/")
            if not sep:
                return None
            inventory.append({"filename": directory + "/" + old["expected"]["name"],
                              "size": old["size"], "retained": True})
    return inventory, pending


def _same_file(info, item):
    return stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino, info.st_size) == (
        item["device"], item["inode"], item["size"])


def _place_track(original, destination, item):
    name = item["expected"]["name"]
    fd = os.open(item["name"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=original)
    try:
        info = os.fstat(fd)
        if not _same_file(info, item):
            raise OSError("Retained download changed during source switch")
        try:
            os.link(item["name"], name, src_dir_fd=original, dst_dir_fd=destination, follow_symlinks=False)
        except OSError as exc:
            if exc.errno not in {errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM}:
                raise
            _copy_fd_to_directory(fd, destination, name, info)
        else:
            linked = os.stat(name, dir_fd=destination, follow_symlinks=False)
            if not os.path.samestat(info, linked):
                raise OSError("Retained track changed during placement")
        return name, os.stat(name, dir_fd=destination, follow_symlinks=False)
    finally:
        os.close(fd)


def carry_files(download_root, folder, retained, persist):
    """Publish verified copies exclusively, persist the handoff, then retire originals."""
    if not retained:
        persist()
        return
    root = Path(download_root).expanduser().resolve(strict=True)
    source = Path(retained[0]["folder"])
    if root not in source.parents:
        raise OSError("Retained folder outside download root")
    wanted = safe_folder_name(folder)
    target = root / wanted
    if not target.is_symlink() and target.exists() and target.samefile(source):
        persist()
        return
    if (target.exists() or target.is_symlink() or any(
            filename_key(wanted) == filename_key(name)
            and (Path(current) / name).resolve(strict=False) != source.resolve(strict=False)
            for current, dirs, _ in os.walk(root) for name in dirs)):
        raise FallbackFolderOccupied("Fallback folder already exists; refusing to combine unrelated downloads")

    with ExitStack() as descriptors:
        root_fd = _open_directory_path_no_follow(root)
        descriptors.callback(os.close, root_fd)
        original = _open_directory_path_no_follow(source)
        descriptors.callback(os.close, original)
        os.mkdir(wanted, dir_fd=root_fd)
        destination = os.open(wanted, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        descriptors.callback(os.close, destination)
        copied = []
        try:
            for item in retained:
                copied.append(_place_track(original, destination, item))
            if not os.path.samestat(target.lstat(), os.fstat(destination)):
                raise OSError("Fallback destination changed during handoff")
            persist()
        except Exception:
            for name, info in copied:
                with suppress(FileNotFoundError):
                    current = os.stat(name, dir_fd=destination, follow_symlinks=False)
                    if os.path.samestat(current, info):
                        os.unlink(name, dir_fd=destination)
            with suppress(FileNotFoundError):
                if os.path.samestat(target.lstat(), os.fstat(destination)):
                    os.rmdir(wanted, dir_fd=root_fd)
            raise
        for item, (name, placed) in zip(retained, copied):
            current = os.stat(name, dir_fd=destination, follow_symlinks=False)
            if not os.path.samestat(target.lstat(), os.fstat(destination)) or not os.path.samestat(current, placed):
                raise OSError("Fallback folder changed; keeping the original download")
            if _same_file(os.stat(item["name"], dir_fd=original, follow_symlinks=False), item):
                os.unlink(item["name"], dir_fd=original)
        parent = _open_directory_path_no_follow(source.parent)
        descriptors.callback(os.close, parent)
        if os.path.samestat(os.stat(source.name, dir_fd=parent, follow_symlinks=False), os.fstat(original)):
            with suppress(OSError):
                os.rmdir(source.name, dir_fd=parent)
