"""Library tag health inspector and ignored-album persistence for the metadata editor."""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping

TAG_HEALTH_FILTERS = (
    "all",
    "missing_mbid",
    "incomplete_tags",
    "no_artwork",
    "unknown_album",
    "recently_edited",
    "ignored",
    "healthy",
)
_UNKNOWN_ALBUM_NAMES = frozenset({"", "[unknown album]", "unknown album", "(untitled album)"})


class MetadataHealthIgnoreStore:
    """SQLite store for albums marked as verified/ignored in the tag health inspector."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tag_health_ignored (
                    album_id TEXT PRIMARY KEY,
                    updated_at REAL NOT NULL
                )
                """
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def list_ignored_ids(self) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT album_id FROM tag_health_ignored").fetchall()
        return {str(row[0]) for row in rows if row and row[0]}

    def set_ignored(self, album_id: str, ignored: bool) -> bool:
        clean_id = str(album_id or "").strip()
        if not clean_id:
            return False
        with self._connect() as conn:
            if ignored:
                conn.execute(
                    """
                    INSERT INTO tag_health_ignored (album_id, updated_at)
                    VALUES (?, ?)
                    ON CONFLICT(album_id) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    (clean_id, time.time()),
                )
            else:
                conn.execute("DELETE FROM tag_health_ignored WHERE album_id = ?", (clean_id,))
        return ignored

    def set_ignored_bulk(self, album_ids: Iterable[str], ignored: bool) -> int:
        """Mark or unmark multiple albums as verified/ignored in one transaction."""
        clean_ids = list(dict.fromkeys(str(aid or "").strip() for aid in album_ids if str(aid or "").strip()))
        if not clean_ids:
            return 0
        now = time.time()
        with self._connect() as conn:
            if ignored:
                conn.executemany(
                    """
                    INSERT INTO tag_health_ignored (album_id, updated_at)
                    VALUES (?, ?)
                    ON CONFLICT(album_id) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    [(aid, now) for aid in clean_ids],
                )
            else:
                conn.executemany("DELETE FROM tag_health_ignored WHERE album_id = ?", [(aid,) for aid in clean_ids])
        return len(clean_ids)


def compute_library_tag_health(
    albums: Iterable[Mapping[str, Any]],
    songs: Iterable[Mapping[str, Any]],
    ignored_ids: set[str],
    *,
    filter_kind: str = "all",
    query: str = "",
    limit: int = 100,
    offset: int = 0,
    recently_edited: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Evaluate tag health across owned albums using the in-memory owned library index."""
    songs_by_album: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for song in songs:
        aid = str(song.get("album_id") or "").strip()
        if aid:
            songs_by_album[aid].append(song)

    edited_map = recently_edited or {}
    needle = (query or "").strip().casefold()
    total_albums = 0
    healthy_albums = 0
    missing_mbid_count = 0
    incomplete_core_tags_count = 0
    no_artwork_count = 0
    unknown_album_count = 0
    recently_edited_count = 0
    ignored_count = 0

    evaluated: list[dict[str, Any]] = []
    for album in albums:
        album_id = str(album.get("id") or "").strip()
        if not album_id:
            continue
        total_albums += 1
        album_songs = songs_by_album.get(album_id, [])
        song_count = int(album.get("song_count") or len(album_songs))

        name = str(album.get("name") or "").strip()
        artist = str(album.get("artist") or "").strip()
        release_mbid = str(album.get("release_mbid") or "").strip()
        missing_rec_count = sum(
            1 for s in album_songs if not str(s.get("recording_mbid") or s.get("mbid") or "").strip()
        )
        missing_track_no = any(not (s.get("track_number") or s.get("track")) for s in album_songs)
        missing_artwork = (album.get("has_cover") is False) or (
            "cover_art" in album and not str(album.get("cover_art") or "").strip()
        )
        is_unknown_album = name.casefold() in _UNKNOWN_ALBUM_NAMES
        last_edited_at = edited_map.get(album_id)

        issues: list[str] = []
        if not release_mbid:
            issues.append("missing_mb_release_id")
        if album_songs and missing_rec_count > 0:
            issues.append("missing_mb_recording_ids")
        if not album.get("year"):
            issues.append("missing_year")
        if not str(album.get("genre") or "").strip():
            issues.append("missing_genre")
        if not artist:
            issues.append("missing_artist")
        if missing_track_no:
            issues.append("missing_track_numbers")
        if missing_artwork:
            issues.append("missing_artwork")

        is_ignored = album_id in ignored_ids
        has_mbid_issue = "missing_mb_release_id" in issues or "missing_mb_recording_ids" in issues
        has_core_issue = any(
            code in issues
            for code in ("missing_year", "missing_genre", "missing_artist", "missing_track_numbers")
        )

        if last_edited_at is not None:
            recently_edited_count += 1
        if is_ignored:
            ignored_count += 1
        else:
            if not issues:
                healthy_albums += 1
            if has_mbid_issue:
                missing_mbid_count += 1
            if has_core_issue:
                incomplete_core_tags_count += 1
            if missing_artwork:
                no_artwork_count += 1
            if is_unknown_album:
                unknown_album_count += 1

        if filter_kind == "missing_mbid" and (is_ignored or not has_mbid_issue):
            continue
        if filter_kind == "incomplete_tags" and (is_ignored or not has_core_issue):
            continue
        if filter_kind == "no_artwork" and (is_ignored or not missing_artwork):
            continue
        if filter_kind == "unknown_album" and (is_ignored or not is_unknown_album):
            continue
        if filter_kind == "recently_edited" and last_edited_at is None:
            continue
        if filter_kind == "ignored" and not is_ignored:
            continue
        if filter_kind == "healthy" and (is_ignored or bool(issues)):
            continue
        if filter_kind == "all" and (is_ignored or not issues):
            continue

        if needle and needle not in name.casefold() and needle not in artist.casefold():
            continue

        evaluated.append(
            {
                "album_id": album_id,
                "name": name,
                "artist": artist,
                "year": album.get("year"),
                "genre": str(album.get("genre") or "").strip(),
                "song_count": song_count,
                "quality": str(album.get("quality") or "").strip(),
                "release_mbid": release_mbid,
                "missing_recording_mbid_count": missing_rec_count,
                "issues": issues,
                "ignored": is_ignored,
                "last_edited_at": last_edited_at,
            }
        )

    if filter_kind == "recently_edited":
        evaluated.sort(
            key=lambda item: (
                -(item["last_edited_at"] or 0.0),
                item["artist"].casefold(),
                item["name"].casefold(),
            )
        )
    else:
        evaluated.sort(key=lambda item: (-len(item["issues"]), item["artist"].casefold(), item["name"].casefold()))

    active_total = max(total_albums - ignored_count, 0)
    health_score = round((healthy_albums / active_total) * 100) if active_total > 0 else 100

    clamped_offset = max(offset, 0)
    clamped_limit = max(1, min(limit, 200))
    page = evaluated[clamped_offset : clamped_offset + clamped_limit]

    return {
        "summary": {
            "total_albums": total_albums,
            "healthy_albums": healthy_albums,
            "health_score": health_score,
            "missing_mbid_count": missing_mbid_count,
            "incomplete_core_tags_count": incomplete_core_tags_count,
            "no_artwork_count": no_artwork_count,
            "unknown_album_count": unknown_album_count,
            "recently_edited_count": recently_edited_count,
            "ignored_count": ignored_count,
        },
        "total_matching": len(evaluated),
        "items": page,
    }
