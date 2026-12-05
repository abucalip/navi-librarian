"""Read owned tags and calculate a bounded Chromaprint from a read-only file descriptor."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess

import mutagen

from discovery.edition_identity import FINGERPRINT_SECONDS

_AUDIO_SUFFIXES = {".aac", ".aif", ".aiff", ".alac", ".ape", ".dsf", ".flac", ".m4a", ".mp3",
                   ".mp4", ".mpc", ".oga", ".ogg", ".opus", ".wav", ".wma", ".wv"}


@contextmanager
def open_audio(root, name):
    """Open a regular file below the configured root without following library symlinks."""
    path = Path(name)
    if path.is_absolute():
        path = path.relative_to(root)
    if ".." in path.parts or path.suffix.lower() not in _AUDIO_SUFFIXES:
        raise ValueError("Invalid owned audio path")
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as audio:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Owned audio path is not a regular file")
            yield audio
    finally:
        os.close(parent)


def file_basis(audio):
    info = os.fstat(audio.fileno())
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _tags(media):
    tags = {}
    for key, value in (media.tags or {}).items():
        key = key.rsplit(":", 1)[-1].casefold()
        if hasattr(value, "text"):
            value = value.text
        if not isinstance(value, (list, tuple)):
            continue
        tags[key] = [item.decode("utf-8", errors="ignore") if isinstance(item, bytes) else item
                     for item in value if isinstance(item, (str, bytes))]
    return tags


def _first(tags, *keys):
    return next((value for key in keys for value in tags.get(key, ()) if value), "")


def inspect_audio(root, name):
    """Return a file signature and the edition/recording evidence understood by Mutagen."""
    if not isinstance(name, str) or not name:
        return (), {}
    try:
        with open_audio(root, name) as audio:
            basis = file_basis(audio)
            # Passing an already open file keeps all container/tag parsing read-only.
            media = mutagen.File(audio)
            if media is None:
                return basis, {}
            tags = _tags(media)
            return basis, {
                "barcode": _first(tags, "barcode", "upc"),
                "catalog": _first(tags, "catalognumber", "catalog number"),
                "label": _first(tags, "label", "organization", "tpub"),
                "isrcs": tags.get("isrc", []) + tags.get("tsrc", []),
                "duration_ms": round(getattr(media.info, "length", 0) * 1000),
            }
    except (OSError, ValueError, mutagen.MutagenError):
        return (), {}


def fingerprint(root, name, expected_basis):
    """Limit decoding to the opening window. Use the container duration for the lookup."""
    try:
        with open_audio(root, name) as audio:
            if file_basis(audio) != expected_basis:
                raise OSError("Audio changed during fingerprinting")
            fd = audio.fileno()
            result = subprocess.run(
                ["fpcalc", "-length", str(FINGERPRINT_SECONDS), "-json", f"/dev/fd/{fd}"],
                pass_fds=(fd,), capture_output=True, text=True, check=False, timeout=10,
            )
            if file_basis(audio) != expected_basis:
                raise OSError("Audio changed during fingerprinting")
            # Some FFmpeg versions report normal end-of-stream as a decoding error.
            normal_eof = result.returncode == 3 and "End of file" in result.stderr
            if result.returncode != 0 and not normal_eof:
                return ""
            value = json.loads(result.stdout).get("fingerprint")
    except (ValueError, subprocess.TimeoutExpired):
        return ""
    return value if isinstance(value, str) else ""
