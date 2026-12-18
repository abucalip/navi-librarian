"""Server-side audio metadata & cover.jpg editor with canonical path safety and rollback snapshots."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TCOM, TCON, TDRC, TDOR, TIT2, TALB, TPE1, TPE2, TPOS, TPUB, TRCK, TXXX, UFID, TSRC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from integrations.provider_gate import musicbrainz_lane

MB_USER_AGENT = "Discair/1.0 (https://github.com/abucalip/navi-librarian)"
MB_API_BASE = "https://musicbrainz.org/ws/2"
CAA_API_BASE = "https://coverartarchive.org"
MAX_COVER_UPLOAD_BYTES = 10 * 1024 * 1024

_UUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

# Normalized tag keys supported across Vorbis/FLAC/Opus, ID3 (MP3), and MP4/M4A.
VORBIS_TAG_MAP: dict[str, str] = {
    "title": "title",
    "artist": "artist",
    "album": "album",
    "album_artist": "albumartist",
    "date": "date",
    "original_date": "originaldate",
    "genre": "genre",
    "label": "label",
    "catalog_number": "catalognumber",
    "release_type": "releasetype",
    "release_status": "releasestatus",
    "release_country": "releasecountry",
    "barcode": "barcode",
    "media": "media",
    "composer": "composer",
    "work": "work",
    "isrc": "isrc",
    "track_number": "tracknumber",
    "total_tracks": "tracktotal",
    "disc_number": "discnumber",
    "total_discs": "disctotal",
    "mb_release_id": "musicbrainz_albumid",
    "mb_release_group_id": "musicbrainz_releasegroupid",
    "mb_artist_id": "musicbrainz_artistid",
    "mb_album_artist_id": "musicbrainz_albumartistid",
    "mb_recording_id": "musicbrainz_trackid",
    "mb_track_id": "musicbrainz_releasetrackid",
    "mb_work_id": "musicbrainz_workid",
}

MP4_SIMPLE_MAP: dict[str, str] = {
    "title": "\xa9nam",
    "artist": "\xa9ART",
    "album": "\xa9alb",
    "album_artist": "aART",
    "date": "\xa9day",
    "genre": "\xa9gen",
    "composer": "\xa9wrt",
    "work": "\xa9wrk",
}

MP4_FREEFORM_MAP: dict[str, str] = {
    "original_date": "----:com.apple.iTunes:ORIGINALDATE",
    "label": "----:com.apple.iTunes:LABEL",
    "catalog_number": "----:com.apple.iTunes:CATALOGNUMBER",
    "release_type": "----:com.apple.iTunes:MusicBrainz Album Type",
    "release_status": "----:com.apple.iTunes:MusicBrainz Album Status",
    "release_country": "----:com.apple.iTunes:MusicBrainz Album Release Country",
    "barcode": "----:com.apple.iTunes:BARCODE",
    "media": "----:com.apple.iTunes:MEDIA",
    "isrc": "----:com.apple.iTunes:ISRC",
    "mb_release_id": "----:com.apple.iTunes:MusicBrainz Album Id",
    "mb_release_group_id": "----:com.apple.iTunes:MusicBrainz Release Group Id",
    "mb_artist_id": "----:com.apple.iTunes:MusicBrainz Artist Id",
    "mb_album_artist_id": "----:com.apple.iTunes:MusicBrainz Album Artist Id",
    "mb_recording_id": "----:com.apple.iTunes:MusicBrainz Track Id",
    "mb_track_id": "----:com.apple.iTunes:MusicBrainz Release Track Id",
    "mb_work_id": "----:com.apple.iTunes:MusicBrainz Work Id",
}

ID3_TXXX_MAP: dict[str, str] = {
    "catalog_number": "CATALOGNUMBER",
    "release_type": "MusicBrainz Album Type",
    "release_status": "MusicBrainz Album Status",
    "release_country": "MusicBrainz Album Release Country",
    "barcode": "BARCODE",
    "media": "MEDIA",
    "work": "WORK",
    "mb_release_id": "MusicBrainz Album Id",
    "mb_release_group_id": "MusicBrainz Release Group Id",
    "mb_artist_id": "MusicBrainz Artist Id",
    "mb_album_artist_id": "MusicBrainz Album Artist Id",
    "mb_track_id": "MusicBrainz Release Track Id",
    "mb_work_id": "MusicBrainz Work Id",
}

ID3_TXXX_ALIASES: dict[str, tuple[str, ...]] = {
    "mb_release_id": ("MUSICBRAINZ_ALBUMID",),
    "mb_release_group_id": ("MUSICBRAINZ_RELEASEGROUPID",),
    "mb_artist_id": ("MUSICBRAINZ_ARTISTID",),
    "mb_album_artist_id": ("MUSICBRAINZ_ALBUMARTISTID",),
    "mb_track_id": ("MUSICBRAINZ_RELEASETRACKID",),
    "mb_work_id": ("MUSICBRAINZ_WORKID",),
}


def _matching_txxx_keys(id3: ID3, desc: str, aliases: tuple[str, ...] = ()) -> list[str]:
    targets = {desc.lower(), *(alias.lower() for alias in aliases)}
    matches: list[str] = []
    for key in list(id3.keys()):
        if key.startswith("TXXX:") and key[5:].lower() in targets:
            matches.append(key)
    return matches

ALL_EDITABLE_KEYS = tuple(VORBIS_TAG_MAP.keys())


def resolve_music_path(music_root: Path, raw_path: str, *, require_exists: bool = True) -> Path:
    """Resolve a Navidrome song path canonically under ``music_root``; refuse escapes.

    Navidrome may return either a path relative to ``music_root`` (``Artist/Album/01.mp3``)
    or an absolute container path already prefixed with ``music_root`` (``/music/Artist/...``).
    Both are canonicalized with ``Path.resolve()`` and refused if they escape ``music_root``.
    """
    if not raw_path or not isinstance(raw_path, str):
        raise ValueError("Path must be a non-empty string")
    raw = raw_path.strip()
    if raw.startswith("\\") or "\x00" in raw:
        raise ValueError("Invalid characters in path")
    root = Path(music_root).resolve()
    if raw.startswith("/"):
        candidate = Path(raw).resolve()
    else:
        candidate = (root / raw).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("Path escapes configured music root") from exc
    if candidate == root:
        raise ValueError("Path cannot refer to the music root itself")
    if require_exists and not candidate.exists():
        raise FileNotFoundError(f"Music file not found: {raw}")
    return candidate


def extract_mbid(value: str | None) -> str | None:
    """Extract a MusicBrainz UUID from a raw MBID or MusicBrainz URL."""
    if not value:
        return None
    match = _UUID_RE.search(value.strip())
    return match.group(1).lower() if match else None


def _first_str(values: Any) -> str:
    if values is None:
        return ""
    if isinstance(values, (list, tuple)):
        if not values:
            return ""
        val = values[0]
    else:
        val = values
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace").strip()
    return str(val).strip()


def _parse_pair(text: str) -> tuple[str, str]:
    if not text:
        return "", ""
    if "/" in text:
        left, right = text.split("/", 1)
        return left.strip(), right.strip()
    return text.strip(), ""


def read_file_tags(file_path: Path) -> dict[str, str]:
    """Read normalized metadata tags from an audio file without mutating it."""
    audio = mutagen.File(file_path, easy=False)
    if audio is None:
        raise ValueError(f"Unsupported audio format: {file_path.name}")

    tags: dict[str, str] = {key: "" for key in ALL_EDITABLE_KEYS}

    if isinstance(audio, (FLAC, OggVorbis, OggOpus)):
        for norm_key, vorbis_key in VORBIS_TAG_MAP.items():
            tags[norm_key] = _first_str(audio.get(vorbis_key))
        return tags

    if isinstance(audio, MP3):
        id3 = audio.tags
        if id3 is None:
            return tags
        tags["title"] = _first_str(id3.get("TIT2"))
        tags["artist"] = _first_str(id3.get("TPE1"))
        tags["album"] = _first_str(id3.get("TALB"))
        tags["album_artist"] = _first_str(id3.get("TPE2"))
        tags["date"] = _first_str(id3.get("TDRC"))
        tags["original_date"] = _first_str(id3.get("TDOR"))
        tags["genre"] = _first_str(id3.get("TCON"))
        tags["label"] = _first_str(id3.get("TPUB"))
        tags["composer"] = _first_str(id3.get("TCOM"))
        tags["isrc"] = _first_str(id3.get("TSRC"))
        trck, trck_tot = _parse_pair(_first_str(id3.get("TRCK")))
        tags["track_number"] = trck
        tags["total_tracks"] = trck_tot
        disc, disc_tot = _parse_pair(_first_str(id3.get("TPOS")))
        tags["disc_number"] = disc
        tags["total_discs"] = disc_tot
        ufid = id3.get("UFID:http://musicbrainz.org")
        if ufid is not None and getattr(ufid, "data", None):
            tags["mb_recording_id"] = ufid.data.decode("utf-8", errors="replace").strip()
        for norm_key, desc in ID3_TXXX_MAP.items():
            frame = id3.get(f"TXXX:{desc}")
            if frame is None:
                aliases = ID3_TXXX_ALIASES.get(norm_key, ())
                for key in _matching_txxx_keys(id3, desc, aliases):
                    frame = id3.get(key)
                    if frame is not None:
                        break
            if frame is not None:
                tags[norm_key] = _first_str(frame.text)
        return tags

    if isinstance(audio, MP4):
        mp4_tags = audio.tags or {}
        for norm_key, atom in MP4_SIMPLE_MAP.items():
            tags[norm_key] = _first_str(mp4_tags.get(atom))
        for norm_key, atom in MP4_FREEFORM_MAP.items():
            tags[norm_key] = _first_str(mp4_tags.get(atom))
        if "trkn" in mp4_tags and mp4_tags["trkn"]:
            num, tot = mp4_tags["trkn"][0]
            tags["track_number"] = str(num) if num else ""
            tags["total_tracks"] = str(tot) if tot else ""
        if "disk" in mp4_tags and mp4_tags["disk"]:
            num, tot = mp4_tags["disk"][0]
            tags["disc_number"] = str(num) if num else ""
            tags["total_discs"] = str(tot) if tot else ""
        return tags

    raise ValueError(f"Unsupported audio container: {type(audio).__name__}")


def _set_or_del_id3_text(id3: ID3, frame_id: str, frame_cls: type, value: str) -> None:
    if value:
        id3[frame_id] = frame_cls(encoding=3, text=[value])
    else:
        id3.delall(frame_id)


def _format_pair(num: str, total: str) -> str:
    n = num.strip()
    t = total.strip()
    if n and t:
        return f"{n}/{t}"
    return n


def _safe_int(val: str) -> int:
    try:
        return int(val.strip())
    except (ValueError, AttributeError):
        return 0


def write_file_tags(file_path: Path, updates: dict[str, str]) -> dict[str, str]:
    """Update only the specified normalized keys in-place, preserving all untouched tags.

    Returns the previous values for all editable keys (for snapshot rollback).
    """
    previous = read_file_tags(file_path)
    filtered = {k: ("" if v is None else str(v).strip()) for k, v in updates.items() if k in VORBIS_TAG_MAP}
    if not filtered:
        return previous

    audio = mutagen.File(file_path, easy=False)
    if audio is None:
        raise ValueError(f"Unsupported audio format: {file_path.name}")

    if isinstance(audio, (FLAC, OggVorbis, OggOpus)):
        for norm_key, value in filtered.items():
            vorbis_key = VORBIS_TAG_MAP[norm_key]
            if value:
                audio[vorbis_key] = [value]
            elif vorbis_key in audio:
                del audio[vorbis_key]
        audio.save()
        return previous

    if isinstance(audio, MP3):
        if audio.tags is None:
            audio.add_tags()
        id3 = audio.tags
        simple_frames = {
            "title": ("TIT2", TIT2),
            "artist": ("TPE1", TPE1),
            "album": ("TALB", TALB),
            "album_artist": ("TPE2", TPE2),
            "date": ("TDRC", TDRC),
            "original_date": ("TDOR", TDOR),
            "genre": ("TCON", TCON),
            "label": ("TPUB", TPUB),
            "composer": ("TCOM", TCOM),
            "isrc": ("TSRC", TSRC),
        }
        for key, (fid, cls) in simple_frames.items():
            if key in filtered:
                _set_or_del_id3_text(id3, fid, cls, filtered[key])
        if "track_number" in filtered or "total_tracks" in filtered:
            num = filtered.get("track_number", previous["track_number"])
            tot = filtered.get("total_tracks", previous["total_tracks"])
            _set_or_del_id3_text(id3, "TRCK", TRCK, _format_pair(num, tot))
        if "disc_number" in filtered or "total_discs" in filtered:
            num = filtered.get("disc_number", previous["disc_number"])
            tot = filtered.get("total_discs", previous["total_discs"])
            _set_or_del_id3_text(id3, "TPOS", TPOS, _format_pair(num, tot))
        if "mb_recording_id" in filtered:
            rec_id = filtered["mb_recording_id"]
            if rec_id:
                id3["UFID:http://musicbrainz.org"] = UFID(
                    owner="http://musicbrainz.org", data=rec_id.encode("utf-8")
                )
            else:
                id3.delall("UFID:http://musicbrainz.org")
        for norm_key, desc in ID3_TXXX_MAP.items():
            if norm_key in filtered:
                val = filtered[norm_key]
                aliases = ID3_TXXX_ALIASES.get(norm_key, ())
                for stale_key in _matching_txxx_keys(id3, desc, aliases):
                    del id3[stale_key]
                if val:
                    id3[f"TXXX:{desc}"] = TXXX(encoding=3, desc=desc, text=[val])
        audio.save()
        return previous

    if isinstance(audio, MP4):
        if audio.tags is None:
            audio.add_tags()
        mp4_tags = audio.tags
        for key, atom in MP4_SIMPLE_MAP.items():
            if key in filtered:
                if filtered[key]:
                    mp4_tags[atom] = [filtered[key]]
                elif atom in mp4_tags:
                    del mp4_tags[atom]
        for key, atom in MP4_FREEFORM_MAP.items():
            if key in filtered:
                if filtered[key]:
                    mp4_tags[atom] = [MP4FreeForm(filtered[key].encode("utf-8"))]
                elif atom in mp4_tags:
                    del mp4_tags[atom]
        if "track_number" in filtered or "total_tracks" in filtered:
            num = _safe_int(filtered.get("track_number", previous["track_number"]))
            tot = _safe_int(filtered.get("total_tracks", previous["total_tracks"]))
            if num or tot:
                mp4_tags["trkn"] = [(num, tot)]
            elif "trkn" in mp4_tags:
                del mp4_tags["trkn"]
        if "disc_number" in filtered or "total_discs" in filtered:
            num = _safe_int(filtered.get("disc_number", previous["disc_number"]))
            tot = _safe_int(filtered.get("total_discs", previous["total_discs"]))
            if num or tot:
                mp4_tags["disk"] = [(num, tot)]
            elif "disk" in mp4_tags:
                del mp4_tags["disk"]
        audio.save()
        return previous

    raise ValueError(f"Unsupported audio container: {type(audio).__name__}")


def validate_raster_image(data: bytes) -> str:
    """Validate raster image bytes by magic header; reject SVG or oversized payloads."""
    if not data:
        raise ValueError("Image payload is empty")
    if len(data) > MAX_COVER_UPLOAD_BYTES:
        raise ValueError("Image exceeds 10 MB limit")
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("Unsupported image format (use JPG, PNG, or WebP)")


class MetadataSnapshotStore:
    """SQLite store for tag and cover.jpg rollback snapshots."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS metadata_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_key TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_metadata_snapshots_scope ON metadata_snapshots(scope_key, id DESC)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS album_id_aliases (
                    alias_id TEXT PRIMARY KEY,
                    target_id TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )

    def save_snapshot(self, scope_key: str, payload: dict[str, Any]) -> None:
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO metadata_snapshots (scope_key, created_at, payload_json) VALUES (?, ?, ?)",
                (scope_key, time.time(), json.dumps(payload)),
            )

    def has_snapshot(self, scope_key: str) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM metadata_snapshots WHERE scope_key = ? LIMIT 1",
                (scope_key,),
            ).fetchone()
            return row is not None

    def peek_latest_snapshot(self, scope_key: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT payload_json FROM metadata_snapshots WHERE scope_key = ? ORDER BY id DESC LIMIT 1",
                (scope_key,),
            ).fetchone()
            return json.loads(row[0]) if row is not None else None

    def pop_latest_snapshot(self, scope_key: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, payload_json FROM metadata_snapshots WHERE scope_key = ? ORDER BY id DESC LIMIT 1",
                (scope_key,),
            ).fetchone()
            if row is None:
                return None
            self._retire_snapshot(conn, row[0])
            return json.loads(row[1])

    @staticmethod
    def _retire_snapshot(conn: sqlite3.Connection, revision: int) -> None:
        # Keep reverted tag revisions browsable without putting them back on the undo stack.
        conn.execute(
            "UPDATE metadata_snapshots SET scope_key = 'history:' || scope_key "
            "WHERE id = ? AND (scope_key LIKE 'album:%' OR scope_key LIKE 'song:%')",
            (revision,),
        )
        conn.execute("DELETE FROM metadata_snapshots WHERE id = ? AND scope_key LIKE 'cover:%'", (revision,))

    def tag_history(
        self, kind: str, target: str, *, before: int | None = None, limit: int = 20,
        revision: int | None = None,
    ) -> list[dict[str, Any]]:
        if kind not in {"album", "song"}:
            raise ValueError("Unknown tag scope")
        ids = self.related_album_ids(target) if kind == "album" else [target]
        scopes = [f"{prefix}{kind}:{key}" for key in ids for prefix in ("", "history:")]
        placeholders = ",".join("?" for _ in scopes)
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                f"SELECT id, created_at, payload_json FROM metadata_snapshots WHERE scope_key IN ({placeholders}) "
                "AND (? IS NULL OR id < ?) AND (? IS NULL OR id = ?) ORDER BY id DESC LIMIT ?",
                (*scopes, before, before, revision, revision, limit),
            ).fetchall()
        result = []
        for key, timestamp, raw in rows:
            snap = json.loads(raw)
            files = snap["files"] if kind == "album" else [snap]
            item = {"id": key, "created_at": timestamp, "file_count": len(files)}
            if revision is not None:
                item["files"] = files
            result.append(item)
        return result

    def record_alias(self, old_id: str, new_id: str) -> None:
        if not old_id or not new_id or old_id == new_id:
            return
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO album_id_aliases (alias_id, target_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(alias_id) DO UPDATE SET target_id = excluded.target_id, created_at = excluded.created_at
                """,
                (old_id, new_id, time.time()),
            )

    def get_alias(self, album_id: str) -> str | None:
        with sqlite3.connect(self.db_path) as conn:
            current = album_id
            seen = {current}
            for _ in range(8):
                row = conn.execute(
                    "SELECT target_id FROM album_id_aliases WHERE alias_id = ?",
                    (current,),
                ).fetchone()
                if row is None or row[0] in seen:
                    break
                current = row[0]
                seen.add(current)
            return current if current != album_id else None

    def related_album_ids(self, album_id: str) -> list[str]:
        """Return ``album_id`` plus any older/newer aliased IDs linked to it."""
        with sqlite3.connect(self.db_path) as conn:
            seen: list[str] = [album_id]
            frontier = [album_id]
            while frontier and len(seen) < 16:
                cur = frontier.pop(0)
                rows = conn.execute(
                    "SELECT target_id FROM album_id_aliases WHERE alias_id = ? "
                    "UNION SELECT alias_id FROM album_id_aliases WHERE target_id = ?",
                    (cur, cur),
                ).fetchall()
                for (neighbor,) in rows:
                    if neighbor and neighbor not in seen:
                        seen.append(neighbor)
                        frontier.append(neighbor)
            return seen

    def has_snapshot_for_album(self, prefix: str, album_id: str) -> bool:
        return any(self.has_snapshot(f"{prefix}:{aid}") for aid in self.related_album_ids(album_id))

    def pop_latest_snapshot_for_album(self, prefix: str, album_id: str) -> dict[str, Any] | None:
        ids = self.related_album_ids(album_id)
        scopes = [f"{prefix}:{aid}" for aid in ids]
        placeholders = ",".join("?" for _ in scopes)
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                f"SELECT id, payload_json FROM metadata_snapshots WHERE scope_key IN ({placeholders}) "
                "ORDER BY id DESC LIMIT 1",
                scopes,
            ).fetchone()
            if row is None:
                return None
            self._retire_snapshot(conn, row[0])
            return json.loads(row[1])

    def list_recently_edited_album_ids(self, limit: int = 200) -> dict[str, float]:
        """Return ``{album_id: latest_created_at}`` for albums with tag or cover snapshots."""
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT scope_key, MAX(created_at) AS latest_at
                FROM metadata_snapshots
                WHERE scope_key LIKE 'album:%' OR scope_key LIKE 'cover:%'
                GROUP BY scope_key
                ORDER BY latest_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)) * 2,),
            ).fetchall()
            aliases = conn.execute("SELECT alias_id, target_id FROM album_id_aliases").fetchall()

        alias_map: dict[str, list[str]] = defaultdict(list)
        for src, dst in aliases:
            if src and dst:
                alias_map[str(src)].append(str(dst))
                alias_map[str(dst)].append(str(src))

        latest: dict[str, float] = {}
        for scope_key, created_at in rows:
            raw = str(scope_key or "")
            if ":" not in raw:
                continue
            aid = raw.split(":", 1)[1].strip()
            if not aid:
                continue
            ts = float(created_at or 0.0)
            for candidate in [aid, *alias_map.get(aid, ())]:
                if ts > latest.get(candidate, 0.0):
                    latest[candidate] = ts
        ordered = sorted(latest.items(), key=lambda item: -item[1])[: max(1, int(limit))]
        return dict(ordered)


def write_album_cover(
    music_root: Path,
    album_dir_rel: str,
    image_bytes: bytes,
    snapshot_store: MetadataSnapshotStore,
    album_id: str,
) -> Path:
    """Write ``cover.jpg`` into the album directory only, saving a rollback snapshot."""
    validate_raster_image(image_bytes)
    album_dir = resolve_music_path(music_root, album_dir_rel, require_exists=True)
    if not album_dir.is_dir():
        raise ValueError("Album path is not a directory")
    cover_path = (album_dir / "cover.jpg").resolve()
    cover_path.relative_to(Path(music_root).resolve())

    previous_b64: str | None = None
    if cover_path.exists():
        previous_b64 = base64.b64encode(cover_path.read_bytes()).decode("ascii")
    snapshot_store.save_snapshot(
        f"cover:{album_id}",
        {"album_dir_rel": album_dir_rel, "previous_b64": previous_b64},
    )
    cover_path.write_bytes(image_bytes)
    return cover_path


def revert_album_cover(
    music_root: Path,
    snapshot_store: MetadataSnapshotStore,
    album_id: str,
) -> bool:
    """Restore the previous ``cover.jpg`` (or remove it if none existed before)."""
    snap = snapshot_store.pop_latest_snapshot_for_album("cover", album_id)
    if snap is None:
        return False
    album_dir = resolve_music_path(music_root, snap["album_dir_rel"], require_exists=True)
    cover_path = (album_dir / "cover.jpg").resolve()
    cover_path.relative_to(Path(music_root).resolve())
    previous_b64 = snap.get("previous_b64")
    if previous_b64 is None:
        if cover_path.exists():
            cover_path.unlink()
    else:
        cover_path.write_bytes(base64.b64decode(previous_b64))
    return True


def _format_artist_credit(credits: list[dict[str, Any]] | None) -> str:
    if not credits:
        return ""
    parts: list[str] = []
    for item in credits:
        name = item.get("name") or (item.get("artist") or {}).get("name") or ""
        parts.append(name + (item.get("joinphrase") or ""))
    return "".join(parts).strip()


def _first_artist_id(credits: list[dict[str, Any]] | None) -> str:
    if not credits:
        return ""
    for item in credits:
        artist_id = (item.get("artist") or {}).get("id")
        if artist_id:
            return str(artist_id)
    return ""


_MB_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
_MB_MAX_ATTEMPTS = 3


def _mb_get_json(
    url: str,
    params: dict[str, str] | None = None,
    *,
    client: httpx.Client | None = None,
    max_attempts: int = _MB_MAX_ATTEMPTS,
    backoff_seconds: float = 1.0,
) -> dict[str, Any]:
    headers = {"User-Agent": MB_USER_AGENT, "Accept": "application/json"}
    last_exc: Exception | None = None
    for attempt in range(max(1, max_attempts)):
        musicbrainz_lane().acquire(max_wait=15.0)
        try:
            if client is not None:
                resp = client.get(url, params=params, headers=headers, timeout=20.0)
            else:
                with httpx.Client(timeout=20.0, follow_redirects=True) as own_client:
                    resp = own_client.get(url, params=params, headers=headers)
            if resp.status_code in _MB_RETRYABLE_STATUSES and attempt + 1 < max_attempts:
                retry_after = resp.headers.get("Retry-After")
                delay = (
                    float(retry_after)
                    if retry_after and retry_after.isdigit()
                    else backoff_seconds * (attempt + 1)
                )
                time.sleep(min(delay, 5.0))
                continue
            resp.raise_for_status()
            return resp.json()
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                time.sleep(min(backoff_seconds * (attempt + 1), 5.0))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("MusicBrainz request failed without response")


def _year_prefix(value: str) -> str:
    match = re.match(r"^\s*(\d{4})", value or "")
    return match.group(1) if match else ""


def _digits_only(value: str) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def _text_similarity_points(local_val: str, candidate_val: str, *, exact: int, partial: int) -> int:
    a = _normalized_track_title(local_val)
    b = _normalized_track_title(candidate_val)
    if not a or not b:
        return 0
    if a == b:
        return exact
    if a in b or b in a:
        return partial
    tok_a = set(a.split())
    tok_b = set(b.split())
    if not tok_a or not tok_b:
        return 0
    overlap = len(tok_a & tok_b) / len(tok_a | tok_b)
    return round(partial * overlap)


def score_mb_release_candidate(
    candidate: Mapping[str, Any],
    *,
    local_album: str = "",
    local_artist: str = "",
    local_track_count: int | None = None,
    local_date: str = "",
    local_barcode: str = "",
    local_label: str = "",
    local_catalog_number: str = "",
) -> tuple[int, list[str]]:
    """Compute a 0–100 match confidence score and concise evidence strings for an MB release."""
    score = 0
    reasons: list[str] = []

    cand_tracks = int(candidate.get("track_count") or 0)
    if local_track_count and local_track_count > 0:
        if cand_tracks == local_track_count:
            score += 35
            reasons.append(f"{cand_tracks}/{local_track_count} tracks")
        elif abs(cand_tracks - local_track_count) <= 2:
            score += 10
            reasons.append(f"{cand_tracks} vs {local_track_count} tracks")
        else:
            reasons.append(f"{cand_tracks} vs {local_track_count} tracks")

    score += _text_similarity_points(local_album, str(candidate.get("title") or ""), exact=25, partial=15)
    score += _text_similarity_points(local_artist, str(candidate.get("artist") or ""), exact=20, partial=12)

    local_bc = _digits_only(local_barcode)
    cand_bc = _digits_only(str(candidate.get("barcode") or ""))
    if local_bc and cand_bc and local_bc == cand_bc:
        score += 15
        reasons.append("barcode")

    local_yr = _year_prefix(local_date)
    cand_yr = _year_prefix(str(candidate.get("date") or ""))
    if local_yr and cand_yr and local_yr == cand_yr:
        score += 8
        reasons.append("year")

    if local_catalog_number and str(candidate.get("catalog_number") or "").strip():
        if _normalized_track_title(local_catalog_number) == _normalized_track_title(str(candidate["catalog_number"])):
            score += 6
            reasons.append("catalog #")
    elif local_label and str(candidate.get("label") or "").strip():
        if _normalized_track_title(local_label) == _normalized_track_title(str(candidate["label"])):
            score += 4
            reasons.append("label")

    status = str(candidate.get("status") or "").strip().casefold()
    if status == "official":
        score += 4
    elif status in {"bootleg", "pseudo-release"}:
        score -= 6

    return max(0, min(100, score)), reasons


def search_mb_releases(
    query: str | None = None,
    mbid_or_url: str | None = None,
    *,
    limit: int = 10,
    local_context: Mapping[str, Any] | None = None,
    client: httpx.Client | None = None,
) -> list[dict[str, Any]]:
    """Search MusicBrainz releases by text query or resolve a direct MB Release URL/ID."""
    direct_id = extract_mbid(mbid_or_url) or extract_mbid(query)
    if direct_id:
        data = _mb_get_json(
            f"{MB_API_BASE}/release/{direct_id}",
            {"fmt": "json", "inc": "artist-credits+labels+release-groups+media"},
            client=client,
        )
        releases = [data]
    else:
        clean_q = (query or "").strip()
        if not clean_q:
            return []
        data = _mb_get_json(
            f"{MB_API_BASE}/release",
            {"query": clean_q, "fmt": "json", "limit": str(limit)},
            client=client,
        )
        releases = data.get("releases") or []

    results: list[dict[str, Any]] = []
    for idx, rel in enumerate(releases):
        media = rel.get("media") or []
        track_count = sum(int(m.get("track-count") or 0) for m in media)
        formats = sorted({str(m.get("format")) for m in media if m.get("format")})
        label_info = rel.get("label-info") or []
        label_name = ((label_info[0].get("label") or {}).get("name") or "") if label_info else ""
        catalog_no = (label_info[0].get("catalog-number") or "") if label_info else ""
        item: dict[str, Any] = {
            "mbid": rel.get("id", ""),
            "title": rel.get("title", ""),
            "artist": _format_artist_credit(rel.get("artist-credit")),
            "date": rel.get("date", ""),
            "country": rel.get("country", ""),
            "status": rel.get("status", ""),
            "format": " + ".join(formats),
            "track_count": track_count,
            "label": label_name,
            "catalog_number": catalog_no,
            "barcode": rel.get("barcode", "") or "",
        }
        if local_context:
            score, reasons = score_mb_release_candidate(
                item,
                local_album=str(local_context.get("album") or ""),
                local_artist=str(local_context.get("album_artist") or local_context.get("artist") or ""),
                local_track_count=local_context.get("track_count"),
                local_date=str(local_context.get("date") or ""),
                local_barcode=str(local_context.get("barcode") or ""),
                local_label=str(local_context.get("label") or ""),
                local_catalog_number=str(local_context.get("catalog_number") or ""),
            )
            item["match_score"] = score
            item["match_reasons"] = reasons
        else:
            raw_score = rel.get("score")
            item["match_score"] = int(raw_score) if isinstance(raw_score, (int, float)) else None
            item["match_reasons"] = []
        item["_orig_idx"] = idx
        results.append(item)

    if local_context:
        results.sort(key=lambda r: (-(r["match_score"] if r["match_score"] is not None else -1), r["_orig_idx"]))
    for item in results:
        item.pop("_orig_idx", None)
    return results


def fetch_mb_release_detail(release_mbid: str, *, client: httpx.Client | None = None) -> dict[str, Any]:
    """Fetch full MusicBrainz release metadata for Picard-style tagging."""
    clean_id = extract_mbid(release_mbid)
    if not clean_id:
        raise ValueError("Invalid MusicBrainz release ID")
    return _mb_get_json(
        f"{MB_API_BASE}/release/{clean_id}",
        {
            "fmt": "json",
            "inc": "recordings+artist-credits+labels+release-groups+media+genres+tags+work-rels+artist-rels",
        },
        client=client,
    )


_TYPOGRAPHIC_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",  # ‘
        "\u2019": "'",  # ’
        "\u201b": "'",  # ‛
        "\u2032": "'",  # ′
        "`": "'",
        "\u00b4": "'",  # ´
        "\u201c": '"',  # “
        "\u201d": '"',  # ”
        "\u201e": '"',  # „
        "\u201f": '"',  # ‟
        "\u2033": '"',  # ″
        "\u2010": "-",  # ‐
        "\u2011": "-",  # ‑
        "\u2012": "-",  # ‒
        "\u2013": "-",  # –
        "\u2014": "-",  # —
        "\u2015": "-",  # ―
        "\u2212": "-",  # −
        "\u2026": "...",  # …
    }
)


def _normalized_track_title(value: str) -> str:
    # Normalize typographic punctuation (e.g. MusicBrainz curly apostrophes/dashes)
    # while keeping actual punctuation, diacritics and version suffixes.
    normalized = unicodedata.normalize("NFC", value).translate(_TYPOGRAPHIC_TRANSLATION)
    return " ".join(normalized.casefold().split())


def _track_position(value: str) -> int:
    # Common local tags include 03 and 03/12. Reject other compound positions.
    match = re.fullmatch(r"([0-9]{1,9})(?:/[0-9]{1,9})?", value.strip())
    return int(match[1]) if match else 0


def _match_mb_album_tracks(
    owned_tracks: list[dict[str, Any]],
    mb_tracks: list[dict[str, str]],
    *,
    release_id: str,
    single_medium: bool,
) -> list[int | None]:
    """Return only one-to-one matches with evidence independent of array order."""
    by_track_id: dict[str, list[int]] = defaultdict(list)
    by_recording_id: dict[str, list[int]] = defaultdict(list)
    by_slot: dict[tuple[str, int, int], list[int]] = defaultdict(list)
    titles: Counter[str] = Counter()
    for index, track in enumerate(mb_tracks):
        by_track_id[track["mb_track_id"].strip().lower()].append(index)
        by_recording_id[track["mb_recording_id"].strip().lower()].append(index)
        title = _normalized_track_title(track["title"])
        titles[title] += 1
        disc = _track_position(track["disc_number"])
        number = _track_position(track["track_number"])
        by_slot[title, disc, number].append(index)

    def match(tags: dict[str, str]) -> int | None:
        track_id = (tags.get("mb_track_id") or "").strip().lower()
        recording_id = (tags.get("mb_recording_id") or "").strip().lower()
        by_release_track = by_track_id.get(track_id, []) if track_id else []
        if by_release_track:
            if len(by_release_track) != 1:
                return None
            index = by_release_track[0]
            target = mb_tracks[index]["mb_recording_id"].strip().lower()
            return index if not recording_id or recording_id == target else None
        if recording_id:
            candidates = by_recording_id.get(recording_id, [])
            return candidates[0] if len(candidates) == 1 else None

        existing_release = (tags.get("mb_release_id") or "").strip().lower()
        if track_id or (existing_release and existing_release != release_id.strip().lower()):
            return None

        title = _normalized_track_title(tags.get("title") or "")
        raw_disc = (tags.get("disc_number") or "").strip()
        disc = _track_position(raw_disc) if raw_disc else int(single_medium)
        number = _track_position(tags.get("track_number") or "")
        if not (title and disc and number) or titles[title] != 1:
            return None
        candidates = by_slot.get((title, disc, number), [])
        return candidates[0] if len(candidates) == 1 else None

    matches = [match(track.get("tags") or {}) for track in owned_tracks]
    claims = Counter(index for index in matches if index is not None)
    return [index if index is not None and claims[index] == 1 else None for index in matches]


def _apply_track_mapping(owned, candidates, matches, mapping, excluded):
    """Resolve only release-track IDs from this release, never client-supplied tag values."""
    local_ids = {track["song_id"] for track in owned}
    requested = set(mapping) | excluded
    if "" in requested or not requested <= local_ids or excluded.intersection(mapping):
        raise ValueError("Unknown song or conflicting exclusion")
    targets = defaultdict(list)
    for index, candidate in enumerate(candidates):
        targets[candidate["mb_track_id"]].append(index)
    claimed = set()
    for pos, track in enumerate(owned):
        song_id = track["song_id"]
        if song_id in excluded:
            matches[pos] = None
        elif song_id in mapping:
            key = mapping[song_id]
            if not key or len(targets[key]) != 1:
                raise ValueError("Unknown or ambiguous release track")
            matches[pos] = targets[key][0]
        index = matches[pos]
        if index is not None:
            if index in claimed:
                raise ValueError("A release track cannot be assigned twice")
            claimed.add(index)


def build_mb_album_diff(
    owned_tracks: list[dict[str, Any]],
    mb_release: dict[str, Any],
    *,
    track_mapping: dict[str, str] | None = None,
    excluded_song_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Compute a side-by-side Current -> MusicBrainz diff across all MB tags."""
    rg = mb_release.get("release-group") or {}
    label_info = mb_release.get("label-info") or []
    label_name = ((label_info[0].get("label") or {}).get("name") or "") if label_info else ""
    catalog_no = (label_info[0].get("catalog-number") or "") if label_info else ""
    media_list = mb_release.get("media") or []
    media_formats = " + ".join(sorted({str(m.get("format")) for m in media_list if m.get("format")}))
    primary_type = rg.get("primary-type") or ""
    secondary_types = rg.get("secondary-types") or []
    release_type = "; ".join([t for t in [primary_type, *secondary_types] if t]).lower()
    genres = [g.get("name", "") for g in (rg.get("genres") or mb_release.get("genres") or []) if g.get("name")]
    genre_str = "; ".join(genres[:4])

    mb_album_tags = {
        "album": mb_release.get("title") or "",
        "album_artist": _format_artist_credit(mb_release.get("artist-credit")),
        "date": mb_release.get("date") or "",
        "original_date": rg.get("first-release-date") or mb_release.get("date") or "",
        "genre": genre_str,
        "label": label_name,
        "catalog_number": catalog_no,
        "release_type": release_type,
        "release_status": (mb_release.get("status") or "").lower(),
        "release_country": mb_release.get("country") or "",
        "barcode": mb_release.get("barcode") or "",
        "media": media_formats,
        "mb_release_id": mb_release.get("id") or "",
        "mb_release_group_id": rg.get("id") or "",
        "mb_album_artist_id": _first_artist_id(mb_release.get("artist-credit")),
        "total_discs": str(len(media_list)) if media_list else "",
    }

    mb_tracks: list[dict[str, str]] = []
    for medium in media_list:
        tracks = medium.get("tracks") or []
        disc_total = str(len(tracks))
        for trk in tracks:
            rec = trk.get("recording") or {}
            artist_credit = trk.get("artist-credit") or rec.get("artist-credit") or mb_release.get("artist-credit")
            isrcs = rec.get("isrcs") or []
            composers: list[str] = []
            work_title = ""
            work_id = ""
            for rel in rec.get("relations") or []:
                if rel.get("type") == "performance" and rel.get("work"):
                    work = rel["work"]
                    work_title = work.get("title") or work_title
                    work_id = work.get("id") or work_id
                if rel.get("type") == "composer" and rel.get("artist"):
                    composers.append(rel["artist"].get("name") or "")
            length_ms = trk.get("length") or rec.get("length")
            mb_tracks.append(
                {
                    "title": trk.get("title") or rec.get("title") or "",
                    "artist": _format_artist_credit(artist_credit),
                    "track_number": str(trk.get("position") or ""),
                    "total_tracks": disc_total,
                    "disc_number": str(medium.get("position") or ""),
                    "mb_recording_id": rec.get("id") or "",
                    "mb_track_id": trk.get("id") or "",
                    "mb_artist_id": _first_artist_id(artist_credit),
                    "isrc": isrcs[0] if isrcs else "",
                    "composer": "; ".join(c for c in composers if c),
                    "work": work_title,
                    "mb_work_id": work_id,
                    "_length_ms": str(length_ms) if length_ms else "",
                }
            )

    current_album = owned_tracks[0]["tags"] if owned_tracks else {}
    album_diffs: list[dict[str, Any]] = []
    for key, new_val in mb_album_tags.items():
        if not new_val:
            continue
        cur_val = current_album.get(key, "")
        album_diffs.append(
            {
                "field": key,
                "current": cur_val,
                "proposed": new_val,
                "changed": cur_val != new_val,
            }
        )

    track_diffs: list[dict[str, Any]] = []
    matches = _match_mb_album_tracks(
        owned_tracks, mb_tracks, release_id=mb_release.get("id") or "", single_medium=len(media_list) == 1,
    )
    excluded = excluded_song_ids or set()
    _apply_track_mapping(owned_tracks, mb_tracks, matches, track_mapping or {}, excluded)
    for owned, index in zip(owned_tracks, matches, strict=True):
        proposed_trk = mb_tracks[index] if index is not None else {}
        cur_tags = owned.get("tags") or {}
        field_diffs = []
        for key, new_val in proposed_trk.items():
            if key.startswith("_") or not new_val:
                continue
            cur_val = cur_tags.get(key, "")
            field_diffs.append(
                {
                    "field": key,
                    "current": cur_val,
                    "proposed": new_val,
                    "changed": cur_val != new_val,
                }
            )
        owned_dur = int(owned.get("duration_sec") or 0)
        raw_ms = proposed_trk.get("_length_ms") or ""
        mb_dur = round(int(raw_ms) / 1000) if raw_ms.isdigit() and int(raw_ms) > 0 else 0
        delta_sec = (mb_dur - owned_dur) if (owned_dur > 0 and mb_dur > 0) else None
        track_diffs.append(
            {
                "song_id": owned["song_id"],
                "relative_path": owned["relative_path"],
                "matched": index is not None,
                "excluded": owned["song_id"] in excluded,
                "mb_track_id": proposed_trk.get("mb_track_id"),
                "manual": owned["song_id"] in (track_mapping or {}),
                "owned_duration_sec": owned_dur if owned_dur > 0 else None,
                "mb_duration_sec": mb_dur if mb_dur > 0 else None,
                "duration_delta_sec": delta_sec,
                "fields": field_diffs,
            }
        )

    return {
        "release_mbid": mb_release.get("id") or "",
        "release_title": mb_release.get("title") or "",
        "owned_track_count": len(owned_tracks),
        "mb_track_count": len(mb_tracks),
        "track_count_matches": len(owned_tracks) == len(mb_tracks),
        "album_diffs": album_diffs,
        "track_diffs": track_diffs,
        "release_tracks": [
            {**{k: v for k, v in track.items() if not k.startswith("_")},
             "length_ms": int(track["_length_ms"]) if track["_length_ms"].isdigit() else None}
            for track in mb_tracks
        ],
    }


def search_mb_recordings(query: str, *, limit: int = 8, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """Search MusicBrainz recordings for single-song lookup."""
    clean_q = (query or "").strip()
    if not clean_q:
        return []
    data = _mb_get_json(
        f"{MB_API_BASE}/recording",
        {"query": clean_q, "fmt": "json", "limit": str(limit)},
        client=client,
    )
    results: list[dict[str, Any]] = []
    for rec in data.get("recordings") or []:
        releases = rec.get("releases") or []
        album_title = releases[0].get("title", "") if releases else ""
        results.append(
            {
                "mbid": rec.get("id", ""),
                "title": rec.get("title", ""),
                "artist": _format_artist_credit(rec.get("artist-credit")),
                "album": album_title,
                "length_ms": rec.get("length"),
            }
        )
    return results


def fetch_caa_covers(release_mbid: str, *, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """Fetch Cover Art Archive image candidates for a MusicBrainz release."""
    clean_id = extract_mbid(release_mbid)
    if not clean_id:
        return []
    headers = {"User-Agent": MB_USER_AGENT, "Accept": "application/json"}
    url = f"{CAA_API_BASE}/release/{clean_id}"
    try:
        if client is not None:
            resp = client.get(url, headers=headers, timeout=15.0)
        else:
            with httpx.Client(timeout=15.0, follow_redirects=True) as own_client:
                resp = own_client.get(url, headers=headers)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        payload = resp.json()
    except httpx.HTTPError:
        return []

    covers: list[dict[str, Any]] = []
    for img in payload.get("images") or []:
        thumbs = img.get("thumbnails") or {}
        covers.append(
            {
                "id": str(img.get("id", "")),
                "front": bool(img.get("front")),
                "types": img.get("types") or [],
                "image_url": thumbs.get("1200") or img.get("image", ""),
                "thumbnail_url": thumbs.get("500") or thumbs.get("large") or thumbs.get("250") or img.get("image", ""),
                "comment": img.get("comment", ""),
            }
        )
    return covers


def download_cover_bytes(
    url: str,
    *,
    max_seconds: float = 20.0,
    client: httpx.Client | None = None,
) -> bytes:
    """Download cover art with a strict wall-clock deadline and size cap."""
    deadline = time.monotonic() + max_seconds
    headers = {"User-Agent": MB_USER_AGENT}
    timeout = httpx.Timeout(connect=10.0, read=min(15.0, max_seconds), write=10.0, pool=5.0)

    def _stream_from(http_client: httpx.Client) -> bytes:
        chunks: list[bytes] = []
        total = 0
        with http_client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout(f"Cover download exceeded {max_seconds:.0f}s deadline")
                total += len(chunk)
                if total > MAX_COVER_UPLOAD_BYTES:
                    raise ValueError("Image exceeds 10 MB limit")
                chunks.append(chunk)
        return b"".join(chunks)

    if client is not None:
        return _stream_from(client)
    with httpx.Client(timeout=timeout, follow_redirects=True) as own_client:
        return _stream_from(own_client)


def _has_alias_release_mbid(path: Path) -> bool:
    """Return True if an MP3 contains a legacy/alias TXXX release-MBID frame."""
    if path.suffix.lower() != ".mp3":
        return False
    try:
        audio = mutagen.File(str(path), easy=False)
    except Exception:
        return False
    if not isinstance(audio, MP3) or audio.tags is None:
        return False
    aliases = {a.lower() for a in ID3_TXXX_ALIASES.get("mb_release_id", ())}
    return any(
        key.startswith("TXXX:") and key[5:].lower() in aliases
        for key in audio.tags.keys()
    )


_MBID_AUDIO_EXTS = frozenset({".mp3", ".flac", ".ogg", ".opus", ".m4a", ".mp4", ".wma"})


def normalize_album_dir_mbids(album_dir: Path) -> int:
    """Align release MBIDs and strip stale ID3 TXXX aliases across an album folder.

    Returns the number of audio files updated. Never raises on unreadable files.
    """
    if not album_dir.is_dir():
        return 0

    audio_files = sorted(
        p for p in album_dir.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in _MBID_AUDIO_EXTS
    )
    if not audio_files:
        return 0

    mbid_by_file: dict[Path, str] = {}
    counts: dict[str, int] = {}
    for path in audio_files:
        try:
            tags = read_file_tags(path)
        except Exception:
            continue
        mbid = (tags.get("mb_release_id") or "").strip()
        mbid_by_file[path] = mbid
        if mbid:
            counts[mbid] = counts.get(mbid, 0) + 1

    if not counts:
        return 0

    target_mbid = max(counts.items(), key=lambda item: (item[1], item[0]))[0]
    updated = 0
    for path, current_mbid in mbid_by_file.items():
        if current_mbid != target_mbid or _has_alias_release_mbid(path):
            try:
                write_file_tags(path, {"mb_release_id": target_mbid})
                updated += 1
            except Exception:
                continue
    return updated
