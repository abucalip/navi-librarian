"""Build a playable Rediscover your library mix from local snapshots."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Set
from itertools import chain
from typing import Any

from discovery.recording_match import TrackMatch, match_recordings
from discovery.search.index import OwnedData
from discovery.search.normalize import normalize_key, normalize_mbid
from integrations.listenbrainz.jspf import PlaylistTrack
from intelligence.insights.forgotten_gems import DAY, GemsConfig, PlayRecord, find_forgotten_gems

DEFAULT_LIMIT = 40


def _object(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _listen_track(meta: Mapping[str, Any], position: int) -> PlaylistTrack:
    additional = _object(meta.get("additional_info"))
    mapping = _object(meta.get("mbid_mapping"))
    submitted = normalize_mbid(additional.get("recording_mbid"))
    mapped = normalize_mbid(mapping.get("recording_mbid"))
    duration_ms = additional.get("duration_ms")
    if type(duration_ms) is not int or duration_ms <= 0:
        seconds = additional.get("duration")
        duration_ms = seconds * 1_000 if type(seconds) is int and seconds > 0 else None
    return PlaylistTrack(
        position, submitted or mapped,
        *(meta.get(field) if isinstance(meta.get(field), str) else None
          for field in ("track_name", "artist_name", "release_name")),
        duration_ms,
        conflicting_recording_mbids=bool(submitted and mapped and submitted != mapped),
    )


def _listen_times(
    owned: OwnedData, listens: Iterable[Mapping[str, Any]], now: float,
) -> dict[str, set[float]]:
    dates = []
    tracks = []
    for row in listens:
        row = _object(row)
        try:
            timestamp = float(row.get("listened_at"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not 0 < timestamp <= now:
            continue
        meta = _object(row.get("track_metadata"))
        tracks.append(_listen_track(meta, len(dates)))
        dates.append(timestamp)

    times: dict[str, set[float]] = defaultdict(set)
    if tracks:
        for match in match_recordings(tracks, owned):
            if match.song_id is not None:
                times[match.song_id].add(dates[match.track.position])
    return times


def _play_records(
    owned: OwnedData, listens: Iterable[Mapping[str, Any]], now: float,
) -> tuple[dict[str, dict[str, Any]], list[PlayRecord]]:
    times = _listen_times(owned, listens, now)
    copies = defaultdict(list)
    for song in sorted(owned.songs, key=lambda song: song["id"]):
        copies[normalize_mbid(song.get("recording_mbid")) or (song["id"],)].append(song)

    songs = {}
    records = []
    for group in copies.values():
        song = group[0]
        song_id = song["id"]
        history = {stamp for row in group for stamp in times.get(row["id"], ())}
        last_local = max(row.get("last_played") or 0 for row in group)
        # A scrobble can be counted by both providers. Use the larger count.
        plays = max(len(history), max(row.get("plays") or 0 for row in group))
        songs[song_id] = song
        records.append(PlayRecord(
            key=song_id, kind="track", title=song["name"], artist=song.get("artist"),
            play_count=plays, last_played=max(last_local, max(history, default=0)) or None,
            starred=any(row.get("starred") for row in group),
            rating=max(row.get("rating") or 0 for row in group) or None,
        ))
    return songs, records


def _interleave(
    favorites: list[str], neglected: list[str], songs: Mapping[str, Mapping[str, Any]], limit: int,
) -> list[str]:
    """Alternate lanes and prefer artists and albums with fewer picks so far."""
    artist_keys = {}
    album_keys = {}
    for song_id in chain(favorites, neglected):
        song = songs[song_id]
        artist = normalize_key(song.get("artist")) or song.get("artist_id")
        artist_keys[song_id] = artist
        album_keys[song_id] = song.get("album_id") or (artist, normalize_key(song.get("album")))

    artist_counts: Counter = Counter()
    album_counts: Counter = Counter()

    def variety(song_id: str) -> tuple[int, int]:
        return artist_counts[artist_keys[song_id]], album_counts[album_keys[song_id]]

    result = []
    while len(result) < limit and (favorites or neglected):
        for lane in (favorites, neglected):
            if lane and len(result) < limit:
                song_id = min(lane, key=variety)
                lane.remove(song_id)
                result.append(song_id)
                artist_counts[artist_keys[song_id]] += 1
                album_counts[album_keys[song_id]] += 1
    return result


def build_rediscover_mix(
    owned: OwnedData,
    listens: Iterable[Mapping[str, Any]] = (),
    *,
    now: float,
    limit: int = DEFAULT_LIMIT,
    hated: Set[str] = frozenset(),
) -> tuple[TrackMatch, ...]:
    """Return owned tracks, alternating dormant favorites and neglected tracks.

    Forgotten Gems ranks favorites with a known last play over 60 days ago.
    Neglected tracks have fewer than three observed plays and either no play
    evidence or a known last play over 60 days ago. Older years break neglect
    ties. The caller supplies the clock and any locally available ListenBrainz history.
    """
    if limit <= 0 or not owned.songs:
        return ()

    songs, records = _play_records(owned, listens, now)
    records = [record for record in records if normalize_mbid(songs[record.key].get("recording_mbid")) not in hated]
    config = GemsConfig(now=now, min_records_with_history=1, limit=len(records))
    favorites = [gem.record.key for gem in find_forgotten_gems(records, config).gems]
    favorite_ids = set(favorites)
    cutoff = now - config.min_dormant_days * DAY
    album_years = {album["id"]: album.get("year") for album in owned.albums}

    def neglect_rank(record: PlayRecord) -> tuple[int, float, int, str]:
        song = songs[record.key]
        year = song.get("year") or album_years.get(song.get("album_id")) or 10_000
        return record.play_count, record.last_played or 0, year, record.key

    neglected = sorted(
        (record for record in records
         if record.key not in favorite_ids and record.play_count < config.min_plays
         and (record.last_played < cutoff if record.last_played is not None else record.play_count == 0)),
        key=neglect_rank,
    )
    selected = _interleave(favorites, [record.key for record in neglected], songs, limit)
    result = []
    for position, song_id in enumerate(selected):
        song = songs[song_id]
        duration = song.get("duration")
        track = PlaylistTrack(
            position, normalize_mbid(song.get("recording_mbid")), song["name"],
            song.get("artist"), song.get("album"), duration * 1000 if duration else None,
        )
        result.append(TrackMatch(track, song_id))
    return tuple(result)
