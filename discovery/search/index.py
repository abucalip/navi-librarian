"""In-process owned index for global search and library browsing (contract section 4.1).

The index holds normalized artists, albums and songs from the Navidrome library.
Builds run in background threads and are never started or awaited by a request
handler beyond a non-blocking trigger. A completed build replaces the current
index atomically; a failed or suspicious build keeps the last known-good index.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from discovery.recommendations import is_various_artists
from discovery.search.artist_identity import ArtistIdentities, aggregate_artist, artist_evidence, compound_credit, edition_mbids
from discovery.search.artist_lookup import ArtistLookup
from discovery.search.box_sets import normalize_disc_titles
from discovery.search.multilingual_norm import LookupKeys, index_keys
from discovery.search.normalize import normalize_key, normalize_mbid
from discovery.search.quality_label import album_quality_label

SONG_PAGE_SIZE = 500
MAX_SONGS = 200_000
SANITY_DROP_LIMIT = 0.10
INDEX_TTL_SECONDS = 10 * 60
RETRY_BACKOFF_SECONDS = 30

STATE_BUILDING = "building"
STATE_FRESH = "fresh"
STATE_STALE = "stale"
STATE_UNAVAILABLE = "unavailable"


class SongInventoryError(RuntimeError):
    """Raised when the paged song inventory cannot be proven complete."""


@dataclass(frozen=True)
class OwnedData:
    """One completed index build. Immutable once published."""

    generation: Any
    built_at: float
    artists: tuple[dict[str, Any], ...]
    albums: tuple[dict[str, Any], ...]
    songs: tuple[dict[str, Any], ...]
    by_artist_id: Mapping[str, tuple[dict[str, Any], ...]] = field(default_factory=dict)

    artist_lookup: ArtistLookup | None = None
    artists_by_id: Mapping[str, dict[str, Any]] = field(default_factory=dict)

    artist_identities: ArtistIdentities = field(default_factory=ArtistIdentities)
    original_artists: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    album_id_map: Mapping[str, str] = field(default_factory=dict)

    @property
    def song_count(self) -> int:
        return len(self.songs)


def fetch_song_inventory(
    api_call: Callable[..., dict[str, Any]],
    items: Callable[[Any], list[Any]],
    *,
    page_size: int = SONG_PAGE_SIZE,
    max_songs: int = MAX_SONGS,
) -> list[dict[str, Any]]:
    """Return every song in the library using paged ``search3`` with an empty query.

    The inventory is complete only when a short page ends the walk. Hitting the
    safety cap raises instead of returning a partial list.
    """
    songs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    offset = 0
    while offset < max_songs:
        root = api_call(
            "search3",
            query="",
            artistCount=0,
            albumCount=0,
            songCount=page_size,
            songOffset=offset,
        )
        page = items(root.get("searchResult3", {}).get("song"))
        for song in page:
            song_id = song.get("id")
            if song_id and song_id in seen_ids:
                continue
            if song_id:
                seen_ids.add(song_id)
            songs.append(song)
        if len(page) < page_size:
            return songs
        offset += page_size
    raise SongInventoryError("Navidrome song inventory exceeded the safety limit.")


def _artist_entry(artist: Mapping[str, Any]) -> dict[str, Any]:
    name = str(artist.get("name") or "").strip()
    return {
        "id": str(artist.get("id") or ""),
        "name": name,
        "key": normalize_key(name),
        "album_count": int(artist.get("album_count") or 0),
        "mbid": normalize_mbid(artist.get("mbid")),
    }


def _year(value: Any) -> int | None:
    """A four-digit year, or None when the library does not give one."""
    try:
        year = int(str(value).strip())
    except ValueError:
        return None
    return year if 1000 <= year <= 9999 else None


def _artist_genre(albums: Iterable[Mapping[str, Any]]) -> str | None:
    """The genre most albums of an artist carry, or None when no album has one.

    Counts ignore case, and the first spelling seen is shown. Ties go to the alphabetically first genre.
    """
    counts: dict[str, int] = {}
    spelling: dict[str, str] = {}
    for album in albums:
        genre = str(album.get("genre") or "").strip()
        if not genre:
            continue
        folded = genre.casefold()
        counts[folded] = counts.get(folded, 0) + 1
        spelling.setdefault(folded, genre)
    if not counts:
        return None
    best = sorted(counts, key=lambda genre: (-counts[genre], genre))[0]
    return spelling[best]


def _album_artist_ids(album: Mapping[str, Any], primary_id: str) -> tuple[str, ...]:
    """All distinct non-empty album-artist IDs, keeping the primary ID first."""
    seen: list[str] = []
    if primary_id:
        seen.append(primary_id)
    for raw in album.get("artist_ids") or ():
        aid = str(raw or "").strip()
        if aid and aid not in seen:
            seen.append(aid)
    for entry in album.get("artists") or ():
        if isinstance(entry, Mapping):
            aid = str(entry.get("id") or "").strip()
            if aid and aid not in seen:
                seen.append(aid)
    return tuple(seen)


def _album_entry(album: Mapping[str, Any], artist_keys: Mapping[str, str]) -> dict[str, Any]:
    artist_name = str(album.get("artist") or "").strip()
    artist_id = str(album.get("artist_id") or "")
    artist_key = normalize_key(artist_name)
    name = str(album.get("album") or "").strip()
    year = album.get("year")
    return {
        "id": str(album.get("id") or ""),
        "artist_id": artist_id,
        "artist_ids": _album_artist_ids(album, artist_id),
        "artist": artist_name,
        "artist_key": artist_keys.get(artist_id, artist_key),
        "name": name,
        "name_key": normalize_key(name),
        "key": f"{artist_key}/{normalize_key(name)}",
        "year": _year(year),
        "genre": str(album.get("genre") or "").strip() or None,
        "song_count": int(album.get("song_count") or 0),
        "release_mbid": str(album.get("release_mbid") or "").strip() or None,
        "release_group_mbid": None,
        "added": str(album.get("created") or "").strip() or None,
        "disc_titles": normalize_disc_titles(album.get("disc_titles") or album.get("discTitles")),
    }


def song_entry(song: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize one Subsonic song into the owned track representation."""
    artist_name = str(song.get("artist") or "").strip()
    title = str(song.get("title") or "").strip()
    album = str(song.get("album") or "").strip()
    duration = song.get("duration")
    track = song.get("track")
    return {
        "id": str(song.get("id") or ""),
        "artist_id": str(song.get("artistId") or ""),
        "artist": artist_name,
        "artist_key": normalize_key(artist_name),
        "name": title,
        "name_key": normalize_key(title),
        "album": album,
        "album_key": normalize_key(album),
        "album_id": str(song.get("albumId") or ""),
        "recording_mbid": normalize_mbid(song.get("musicBrainzId")),
        "key": f"{normalize_key(artist_name)}/{normalize_key(title)}",
        "duration": int(duration) if isinstance(duration, (int, float)) else None,
        "track_number": int(track) if isinstance(track, int) and track >= 1 else None,
        # The disc the song is on (Subsonic ``discNumber``); ``track_number`` counts within it.
        "disc_number": int(song["discNumber"]) if isinstance(song.get("discNumber"), int) and song["discNumber"] >= 1 else None,
        # The song's own year (Subsonic ``year``), when the library gives one.
        "year": _year(song.get("year")),
        "added": timestamp_epoch(song.get("created")),
        # The file's own format fields (Subsonic ``suffix``, ``bitRate`` kbps, ``bitDepth``, ``samplingRate`` Hz).
        "suffix": str(song.get("suffix") or "").strip() or None,
        "bit_rate": song.get("bitRate") if isinstance(song.get("bitRate"), (int, float)) else None,
        "bit_depth": song.get("bitDepth") if isinstance(song.get("bitDepth"), (int, float)) else None,
        "sampling_rate": song.get("samplingRate") if isinstance(song.get("samplingRate"), (int, float)) else None,
        # Navidrome's play count for the song (Subsonic ``playCount``); zero when absent.
        "plays": _count(song.get("playCount")),
        "last_played": timestamp_epoch(song.get("played")),
        "starred": bool(song.get("starred")),
        "rating": _count(song.get("userRating")) or None,
    }


def timestamp_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or value.startswith("0001"):
        return None
    try:
        played = datetime.fromisoformat(value)
    except ValueError:
        return None
    if played.tzinfo is None:
        played = played.replace(tzinfo=timezone.utc)
    return played.timestamp()


def _count(value: Any) -> int:
    return int(value) if isinstance(value, int) and value > 0 else 0


AliasLoader = Callable[[int, Mapping[str, str], Mapping[str, LookupKeys]], Iterable[tuple[str, LookupKeys]]]


def _track_positions(songs: list[dict[str, Any]]) -> set[tuple[int, int]]:
    return {
        (s.get("disc_number") or 1, s["track_number"])
        for s in songs
        if s.get("track_number") is not None
    }


def _tracks_disjoint(first: list[dict[str, Any]], second: list[dict[str, Any]]) -> bool:
    """Whether two non-empty track lists represent disjoint pieces of one split album."""
    if not first or not second:
        return False
    pos_first, pos_second = _track_positions(first), _track_positions(second)
    if not pos_first or not pos_second or not pos_first.isdisjoint(pos_second):
        return False
    titles_first = {s["name_key"] for s in first if s.get("name_key")}
    titles_second = {s["name_key"] for s in second if s.get("name_key")}
    if titles_first and titles_second and not titles_first.isdisjoint(titles_second):
        return False
    return True


def _merge_split_albums(
    album_entries: tuple[dict[str, Any], ...],
    song_entries: tuple[dict[str, Any], ...],
    songs_by_album: dict[str, list[dict[str, Any]]],
    canonical_artists: Mapping[str, str],
) -> tuple[tuple[dict[str, Any], ...], dict[str, str]]:
    """Collapse Navidrome albums split across IDs by mismatched tags on disjoint tracks."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for album in album_entries:
        if not album["name_key"] or not songs_by_album.get(album["id"]):
            continue
        groups.setdefault(album["name_key"], []).append(album)

    album_id_map: dict[str, str] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda a: (-len(songs_by_album[a["id"]]), a["id"]))
        kept: list[tuple[dict[str, Any], set[str], set[str]]] = []
        for candidate in ordered:
            cand_songs = songs_by_album[candidate["id"]]
            cand_artist_id = canonical_artists.get(candidate["artist_id"], candidate["artist_id"])
            cand_artist_key = candidate.get("artist_key") or ""
            target = None
            for primary, primary_artist_ids, primary_artist_keys in kept:
                artist_ok = (
                    (bool(cand_artist_id) and cand_artist_id in primary_artist_ids)
                    or (bool(cand_artist_key) and cand_artist_key in primary_artist_keys)
                )
                if not artist_ok:
                    continue
                same_rg = bool(
                    primary["release_group_mbid"]
                    and primary["release_group_mbid"] == candidate["release_group_mbid"]
                )
                year_ok = (
                    same_rg
                    or primary["year"] is None
                    or candidate["year"] is None
                    or primary["year"] == candidate["year"]
                )
                rg_ok = (
                    primary["release_group_mbid"] is None
                    or candidate["release_group_mbid"] is None
                    or same_rg
                )
                if year_ok and rg_ok and _tracks_disjoint(songs_by_album[primary["id"]], cand_songs):
                    target = (primary, primary_artist_ids, primary_artist_keys)
                    break
            if target is None:
                kept.append((
                    candidate,
                    {cand_artist_id} if cand_artist_id else set(),
                    {cand_artist_key} if cand_artist_key else set(),
                ))
                continue
            primary, primary_artist_ids, primary_artist_keys = target
            if cand_artist_id:
                primary_artist_ids.add(cand_artist_id)
            if cand_artist_key:
                primary_artist_keys.add(cand_artist_key)
            album_id_map[candidate["id"]] = primary["id"]
            songs_by_album[primary["id"]].extend(cand_songs)
            primary["song_count"] = len(songs_by_album[primary["id"]])
            primary["plays"] += candidate["plays"]
            if primary["year"] is None:
                primary["year"] = candidate["year"]
            if not primary["genre"]:
                primary["genre"] = candidate["genre"]
            if not primary["release_mbid"]:
                primary["release_mbid"] = candidate["release_mbid"]
            if not primary["release_group_mbid"]:
                primary["release_group_mbid"] = candidate["release_group_mbid"]
            added_vals = [v for v in (primary["added"], candidate["added"]) if v]
            primary["added"] = max(added_vals) if added_vals else None
            primary["quality"] = album_quality_label(songs_by_album[primary["id"]])
            primary["artist_ids"] = tuple(dict.fromkeys((*primary["artist_ids"], *candidate["artist_ids"])))

    if not album_id_map:
        return album_entries, album_id_map

    for song in song_entries:
        mapped = album_id_map.get(song["album_id"])
        if mapped:
            song["album_id"] = mapped
    merged_albums = tuple(a for a in album_entries if a["id"] not in album_id_map)
    return merged_albums, album_id_map


def build_owned_data(
    *,
    generation: Any,
    built_at: float,
    artists: Iterable[Mapping[str, Any]],
    albums: Iterable[Mapping[str, Any]],
    songs: Iterable[Mapping[str, Any]],
    identities: Mapping[str, Mapping[str, Any]] | None = None,
    load_aliases: AliasLoader | None = None,
    load_crosswalk: Callable | None = None,
) -> OwnedData:
    """Assemble a normalized index from raw snapshot and song records.

    ``identities`` maps ``artist:{id}`` to ``{"mbid": ...}`` and ``album:{id}`` to
    ``{"release_group_mbid": ...}``, as stored by the identity job. Unknown IDs keep null MBIDs.
    """
    identities = identities or {}
    # "Various Artists" is a compilation credit, not an artist, so it never becomes an artist result
    # (SEARCH_CONTRACT section 4.2).
    artist_entries = tuple(
        entry for entry in (_artist_entry(a) for a in artists)
        if entry["id"] and entry["name"] and not is_various_artists(entry["name"])
    )
    artist_keys = {entry["id"]: entry["key"] for entry in artist_entries}
    raw_tags = {entry["id"]: entry["mbid"] for entry in artist_entries}
    album_entries = tuple(
        _album_entry(a, artist_keys) for a in albums if a.get("id") and a.get("album")
    )
    song_entries = tuple(song_entry(s) for s in songs if s.get("id") and s.get("title"))

    by_artist: dict[str, list[dict[str, Any]]] = {}
    for album in album_entries:
        for aid in album["artist_ids"]:
            by_artist.setdefault(aid, []).append(album)
    plays_by_artist: dict[str, int] = {}
    for song in song_entries:
        plays_by_artist[song["artist_id"]] = plays_by_artist.get(song["artist_id"], 0) + song["plays"]
    for artist in artist_entries:
        artist["genre"] = _artist_genre(by_artist.get(artist["id"], ()))
        # The newest album's date added, so a recently added album brings its artist forward.
        added = [a["added"] for a in by_artist.get(artist["id"], ()) if a["added"]]
        artist["added"] = max(added) if added else None
        record = identities.get(f"artist:{artist['id']}") or {}
        if record.get("source") == "manual":
            artist["mbid"] = record.get("mbid")
        else:
            artist["mbid"] = record.get("mbid") or artist["mbid"]
        # Owner play count across the artist's songs (contract 4.1 owned data; used by the similar boost).
        artist["plays"] = plays_by_artist.get(artist["id"], 0)
    plays_by_album: dict[str, int] = {}
    songs_by_album: dict[str, list[dict[str, Any]]] = {}
    for song in song_entries:
        plays_by_album[song["album_id"]] = plays_by_album.get(song["album_id"], 0) + song["plays"]
        songs_by_album.setdefault(song["album_id"], []).append(song)
    for album in album_entries:
        # Plays and the file-quality tag feed the library filters (``album_filters``).
        album["plays"] = plays_by_album.get(album["id"], 0)
        album["quality"] = album_quality_label(songs_by_album.get(album["id"], ()))
        album["release_group_mbid"] = (
            (identities.get(f"album:{album['id']}") or {}).get("release_group_mbid") or None
        )
    originals = {entry["id"]: entry for entry in artist_entries}
    names = {artist_id: entry["name"] for artist_id, entry in originals.items()}
    canonical = index_keys(names.values())
    aliases = list(load_aliases(generation, names, canonical)) if load_aliases else []
    graph = ArtistIdentities()
    if load_crosswalk:
        parts, anchors, decisions = load_crosswalk(generation)
        evidence = {
            ident: artist_evidence(
                {**entry, "mbid": raw_tags.get(ident)}, identities.get(f"artist:{ident}", {}),
                anchors.get(ident), edition_mbids(by_artist.get(ident, ())), parts.get(ident, {}),
            )
            for ident, entry in originals.items()
        }
        graph = ArtistIdentities.resolve(evidence, decisions)
        for ident, entry in originals.items():
            confirmed = evidence[ident]["mbid"]
            if confirmed or compound_credit(entry["name"]):
                entry["mbid"] = confirmed
        spellings = [(ident, spelling["text"]) for ident, item in evidence.items() for spelling in item["spellings"]]
        keys = index_keys(text for _, text in spellings)
        aliases.extend((ident, keys[text]) for ident, text in spellings)
    album_entries, album_id_map = _merge_split_albums(
        album_entries, song_entries, songs_by_album, graph.canonical,
    )
    if album_id_map:
        by_artist = {}
        for album in album_entries:
            for aid in album["artist_ids"]:
                by_artist.setdefault(aid, []).append(album)
        if not load_crosswalk:
            for artist in artist_entries:
                if artist["id"] in by_artist:
                    artist["album_count"] = len(by_artist[artist["id"]])
    if load_crosswalk:
        artist_entries = tuple(
            aggregate_artist(entry, graph.groups[ident], originals, by_artist, _artist_genre)
            for ident, entry in originals.items() if graph.canonical[ident] == ident
        )
    artists_by_id = {entry["id"]: entry for entry in artist_entries}
    return OwnedData(
        generation=generation,
        built_at=built_at,
        artists=artist_entries,
        albums=album_entries,
        songs=song_entries,
        by_artist_id={key: tuple(value) for key, value in by_artist.items()},
        artist_lookup=ArtistLookup.build(names, canonical, aliases, graph.canonical),
        artists_by_id=artists_by_id,
        artist_identities=graph,
        original_artists=originals,
        album_id_map=album_id_map,
    )


@dataclass(frozen=True)
class IndexView:
    """A consistent read of the index for one request."""

    state: str
    data: OwnedData | None
    reason: str | None


_UNAVAILABLE_REASON = {
    STATE_BUILDING: "index_building",
    STATE_UNAVAILABLE: "index_unavailable",
}


class OwnedIndex:
    """Single-flight, last-known-good owned index.

    ``load_library`` returns ``(artists, albums)`` from the library snapshot and
    ``load_songs`` returns raw song records. Both are injected so the lifecycle is
    testable without Navidrome. With ``background=False`` a build runs inline,
    which is used by tests only.
    """

    def __init__(
        self,
        *,
        load_library: Callable[[], tuple[list[dict[str, Any]], list[dict[str, Any]]]],
        load_songs: Callable[[], list[dict[str, Any]]],
        load_identities: Callable[[Any], Mapping[str, Mapping[str, Any]]] | None = None,
        load_aliases: AliasLoader | None = None,
        load_crosswalk: Callable | None = None,
        after_build: Callable[[OwnedData], None] | None = None,
        now: Callable[[], float] = time.time,
        ttl_seconds: float = INDEX_TTL_SECONDS,
        background: bool = True,
    ):
        self._load_library = load_library
        self._load_songs = load_songs
        self._load_identities = load_identities
        self._load_aliases = load_aliases
        self._load_crosswalk = load_crosswalk
        self._after_build = after_build
        self._now = now
        self._ttl = ttl_seconds
        self._background = background
        self._lock = threading.Lock()
        self._generation: Any = _NO_GENERATION
        self._data: OwnedData | None = None
        self._state = STATE_BUILDING
        self._building = False
        self._refresh_requested = False
        self._retry_at = 0.0

    def view(self, *, generation: Any = None) -> IndexView:
        """Return the current state without triggering or waiting for a build."""
        with self._lock:
            if generation is not None and generation != self._generation:
                return IndexView(STATE_BUILDING, None, _UNAVAILABLE_REASON[STATE_BUILDING])
            reason = None
            if self._state in _UNAVAILABLE_REASON:
                reason = _UNAVAILABLE_REASON[self._state]
            return IndexView(self._state, self._data, reason)

    def ensure(self, generation: Any, *, force: bool = False) -> None:
        """Start a build when needed. Never waits for the build to finish.

        A changed Navidrome generation drops the current index at once, so no data
        from the previous server is served (contract section 4.1).
        """
        generation_to_build = None
        with self._lock:
            if generation != self._generation:
                self._generation = generation
                self._refresh_requested = False
                self._data = None
                self._state = STATE_BUILDING
                self._retry_at = 0.0
            now = self._now()
            due = self._data is None or self._data.built_at + self._ttl <= now
            if (force or (due and now >= self._retry_at)) and not self._building:
                self._building = True
                generation_to_build = self._generation
        if generation_to_build is not None:
            self._spawn(generation_to_build)

    def refresh(self, generation: Any) -> None:
        """Rebuild now, but only if ``generation`` is still the current one.

        A caller that holds an older generation does nothing, so a late callback can never move
        the index back to a server that is no longer configured.
        """
        with self._lock:
            if generation != self._generation:
                return
            if self._building:
                # A build is already running and may have read the data before this request's
                # writes. Build once more when it finishes (see _run_build).
                self._refresh_requested = True
                return
            self._building = True
            generation_to_build = self._generation
        self._spawn(generation_to_build)

    def _spawn(self, generation: Any) -> None:
        """Start one build. Called without the lock held."""
        if self._background:
            threading.Thread(
                target=self._run_build, args=(generation,), daemon=True
            ).start()
        else:
            self._run_build(generation)

    def _run_build(self, generation: Any) -> None:
        try:
            data = self._build(generation)
        except Exception:
            data = None
        next_generation = None
        with self._lock:
            self._building = False
            if generation != self._generation:
                # The generation changed while this build ran. Its result belongs to a
                # server that is no longer configured, so discard it and build again.
                self._building = True
                next_generation = self._generation
            elif data is None:
                self._state = STATE_STALE if self._data is not None else STATE_UNAVAILABLE
                self._retry_at = self._now() + RETRY_BACKOFF_SECONDS
            else:
                self._data = data
                self._state = STATE_FRESH
            if next_generation is None and self._refresh_requested and generation == self._generation:
                self._refresh_requested = False
                self._building = True
                next_generation = self._generation
        if next_generation is not None:
            self._spawn(next_generation)
        elif data is not None and self._after_build is not None:
            try:
                self._after_build(data)
            except Exception:
                # Identity resolution is an enrichment. A failure there never affects the index.
                pass

    def _build(self, generation: Any) -> OwnedData:
        """Build one index. Raises when the sanity check rejects it."""
        artists, albums = self._load_library()
        songs = self._load_songs()
        identities = self._load_identities(generation) if self._load_identities else None
        built = build_owned_data(
            generation=generation,
            built_at=self._now(),
            artists=artists,
            albums=albums,
            songs=songs,
            identities=identities,
            load_aliases=self._load_aliases,
            load_crosswalk=self._load_crosswalk,
        )
        with self._lock:
            previous = self._data
        if previous is not None and previous.song_count:
            floor = previous.song_count * (1 - SANITY_DROP_LIMIT)
            if built.song_count < floor:
                # A fall of more than 10% is treated as a bad read, not as library change.
                raise SongInventoryError("Owned index song count fell suspiciously.")
        return built


_NO_GENERATION = object()
