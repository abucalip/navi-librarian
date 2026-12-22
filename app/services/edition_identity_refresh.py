"""Refresh cached work, recording and edition identities for owned albums."""

from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import time

import httpx

from app import worker_schedule
from app.services import recording_audio, worker_status
from app.services.similar_precompute import snapshot_lists
from discovery.edition_identity import (
    LONG_RECORDING_SECONDS, Edition, Track, align, barcode_key, catalog_label, duration_matches, edition_score, isrc_key,
    recording_evidence, select_edition, select_recordings,
)
from discovery.search.index import song_entry
from discovery.search.multilingual_norm import lookup_keys
from discovery.search.normalize import normalize_mbid
from integrations.arabic_mediawiki import ArabicWikisourceClient
from integrations.musicbrainz.edition_identity import (
    IdentityProvider, edition_fields, recording_works, release_edition,
)
from intelligence.store import open_writer
from intelligence.store import edition_identity as store
from settings.service import navidrome_generation

_INTERVAL = 60
_REFRESH = 30 * 86400
_RETRY = 3600
_FINGERPRINT_BATCH = 4


@dataclass(frozen=True)
class OwnedSong:
    ident: str
    track: Track
    path: str
    file_basis: tuple
    duration_ms: int


def _number(value, default=0):
    return value if type(value) is int and value > 0 else default


def _owned_album(row, raw_songs, artist_ids, root):
    songs, tracks = {}, []
    barcodes, labels = set(), set()
    for raw in raw_songs:
        path = raw.get("path")
        file_basis, tags = recording_audio.inspect_audio(root, path)
        if barcode := barcode_key(tags.get("barcode")):
            barcodes.add(barcode)
        label = catalog_label(tags.get("catalog"), tags.get("label"))
        if all(label):
            labels.add(label)
        duration_ms = _number(tags.get("duration_ms")) or _number(raw.get("duration")) * 1000
        track = Track(
            _number(raw.get("discNumber"), 1), _number(raw.get("track")), raw.get("title") or "",
            duration_ms, normalize_mbid(raw.get("musicBrainzId")),
            artist_ids.get(raw.get("artistId"), ()), raw.get("artist") or "",
            frozenset(filter(None, map(isrc_key, tags.get("isrcs", ())))),
        )
        tracks.append(track)
        if raw.get("id"):
            songs[track.slot] = OwnedSong(raw["id"], track, path, file_basis, tags.get("duration_ms", 0))
    if len(barcodes) > 1:
        return None, {}
    owned = Edition(
        row["album"], row["artist"], tuple(tracks) if len(tracks) == len(songs) else (),
        artist_ids.get(row["artist_id"], ()), next(iter(barcodes), ""), frozenset(labels),
        normalize_mbid(row.get("release_mbid")),
    )
    return owned, songs


def _candidates(provider, owned):
    rows, editions, scored = {}, {}, {}
    for row in provider.releases(owned):
        edition = release_edition(row)
        evidence = edition_score(owned, edition)
        if evidence is not None:
            rows[edition.mbid], editions[edition.mbid], scored[edition.mbid] = row, edition, evidence
    return rows, editions, scored


def _needs_fingerprint(song, candidates):
    if not song.file_basis or not duration_matches(song.duration_ms, song.track.duration_ms):
        return False
    # Without an ISRC, opening-window fingerprints cannot independently verify long performances.
    if song.duration_ms > LONG_RECORDING_SECONDS * 1000 and not song.track.isrcs:
        return False
    return any(recording_evidence(song.track, track, {track.recording: 1.0}) in ("acoustid", "acoustid_isrc")
               for track in candidates)


@dataclass
class FingerprintBatch:
    db: object
    key: tuple
    now: float
    provider: IdentityProvider
    root: Path

    def collect(self, songs, wanted):
        hits, pending, attempts = {}, False, 0
        if not self.provider.key:
            return hits, pending
        cached = store.fingerprint_cache(self.db, self.key, self.now)
        for slot, song in songs.items():
            if not _needs_fingerprint(song, wanted.get(slot, ())):
                continue
            basis = json.dumps([song.file_basis, song.duration_ms])
            if song.ident in cached and cached[song.ident][0] == basis:
                hits[slot] = cached[song.ident][1]
                continue
            if attempts >= _FINGERPRINT_BATCH or self.provider.stop.is_set():
                pending = True
                continue
            attempts += 1
            value = recording_audio.fingerprint(self.root, song.path, song.file_basis)
            matches = self.provider.fingerprint_matches(value, round(song.duration_ms / 1000)) if value else {}
            hits[slot] = matches
            store.save_fingerprint(self.db, self.key, song.ident, basis, self.now, matches)
        return hits, pending


def _wanted(owned, editions, confirmed):
    wanted = {}
    for release, edition in editions.items():
        if not confirmed or release == confirmed:
            for local, track in align(owned.tracks, edition.tracks):
                wanted.setdefault(local.slot, []).append(track)
    return wanted


def _complete(winning, scored, rows):
    """Only a full layout match on the winning release can suppress the provider race."""
    if not winning or not scored[winning].get("tracklist_durations"):
        return False
    media = rows[winning].get("media") or []
    return bool(media) and all(
        medium.get("tracks") and medium.get("track-count", len(medium["tracks"])) == len(medium["tracks"])
        for medium in media
    )


def _decision(winning, scored, rows):
    return {
        "status": "confirmed" if winning else "ambiguous",
        "release_mbid": winning,
        "candidates": [
            {"release_mbid": mbid, "score": sum(evidence.values()), "evidence": evidence,
             "source_url": f"https://musicbrainz.org/release/{mbid}"}
            for mbid, evidence in sorted(scored.items(), key=lambda item: (-sum(item[1].values()), item[0]))
        ],
        "fields": edition_fields(rows[winning]) if winning else {},
    }


def _identify(batch, librarian, album, artists):
    raw = librarian.api_call("getAlbum", id=album["id"]).get("album")
    if not raw or raw.get("id") != album["id"]:
        raise OSError("Owned album unavailable")
    raw_songs = librarian.items(raw.get("song"))
    reported_count = raw.get("songCount")
    if reported_count is not None and reported_count != album["song_count"]:
        raise OSError("Owned album track inventory changed")
    if len(raw_songs) > album["song_count"] or len({s.get("id") for s in raw_songs}) != len(raw_songs):
        raise OSError("Owned album track inventory changed")
    if not raw_songs:
        if reported_count is None:
            raise OSError("Owned album track inventory changed")
        decision = _decision(None, {}, {})
        decision["complete"] = False
        return decision, {}, batch.now + _REFRESH
    owned, songs = _owned_album(album, raw_songs, artists, batch.root)
    worker_status.progress(step="Searching MusicBrainz")
    rows, editions, scored = _candidates(batch.provider, owned) if owned else ({}, {}, {})
    winning = select_edition(scored)
    decision = _decision(winning, scored, rows)
    decision["complete"] = _complete(winning, scored, rows)
    if decision["complete"]:
        decision["track_basis"] = store.track_basis(map(song_entry, raw_songs))
    worker_status.progress(step="Checking fingerprints")
    try:
        hits, pending = batch.collect(songs, _wanted(owned, editions, winning)) if owned else ({}, False)
    except OSError:
        return decision, None, batch.now + _RETRY
    if pending:
        return decision, None, batch.now
    retry = batch.now + _REFRESH
    if winning:
        try:
            sleeve = batch.provider.sleeve(winning)
        except OSError:
            sleeve = None
            retry = batch.now + _RETRY
        if sleeve:
            decision["fields"]["sleeve"] = sleeve
    matches = select_recordings(owned, editions, hits, winning) if owned else {}
    works = {release: recording_works(row) for release, row in rows.items()}
    recordings = {
        songs[slot].ident: (recording, evidence, release, works[release].get(recording, ()))
        for slot, (recording, evidence, release) in matches.items()
    }
    return decision, recordings, retry


def refresh_once(librarian, path, stop, *, now=time.time):
    """Advance one album per tick, preserving progress across restarts."""
    settings = librarian._discovery_settings_read()
    generation = navidrome_generation(librarian._discovery_settings_read)
    root = Path(settings.get("music_library_path") or librarian.MUSIC_DIR).expanduser().resolve()
    artists, albums = snapshot_lists(librarian, generation)
    if not root.is_dir() or not albums:
        return worker_schedule.NOT_READY
    artists = {a["id"]: (mbid,) for a in artists if (mbid := normalize_mbid(a.get("mbid")))}
    albums = {album["id"]: album for album in albums if album.get("id") and album.get("album") and album.get("artist")}
    current = now()
    with closing(open_writer(path)) as db:
        scanned = store.schedule(db, generation)
        pending = [album for album in albums.values() if album["id"] not in scanned
                   or scanned[album["id"]]["retry_at"] <= current
                   or scanned[album["id"]]["basis"] != store.album_basis(album)
                   or (scanned[album["id"]]["needs_complete"]
                       and scanned[album["id"]]["retry_at"] - scanned[album["id"]]["checked_at"] > _RETRY)]
        if pending and not stop.is_set():
            album = min(pending, key=lambda row: _scan_order(scanned.get(row["id"])))
            worker_status.progress(step="Reading tags", item=f"{album['album']}, {album['artist']}",
                                   done=len(albums) - len(pending), total=len(albums))
            _refresh_album(librarian, db, (generation, album["id"]), album, artists, root, stop, current)
        else:
            worker_status.outcome("idle", "Every album has been checked.")
        if (not stop.is_set() and generation == navidrome_generation(librarian._discovery_settings_read)
                and (set(scanned) - albums.keys() or not pending)):
            store.prune(db, generation, albums)
        if not stop.is_set():
            _refresh_poem(db, generation, current, stop, librarian._discovery_settings_read)
    return None


def _refresh_poem(db, generation, now, stop, settings_read):
    with closing(store.pending_poems(db, generation, now)) as pending:
        row = pending.fetchone()
    if row is None:
        return
    work = json.loads(row["payload"])
    authors = [
        name for credit in work.get("credits", ())
        if credit["role"] in ("lyricist", "poet") and (name := credit.get("name"))
        and lookup_keys(name).script == "Arab"
    ]
    with httpx.Client() as client:
        poem = ArabicWikisourceClient(client).poem(work["title"], authors)
    if not stop.is_set() and navidrome_generation(settings_read) == generation:
        store.save_poem(db, (generation, row["work_mbid"]), row["payload"],
                        now + (_RETRY if poem is None else _REFRESH), poem)


def _scan_order(previous):
    if previous is None:
        return 1, 0
    return (0 if previous["retry_at"] == previous["checked_at"] else 1, previous["checked_at"])


def _refresh_album(librarian, db, key, album, artists, root, stop, now):
    api_key = os.environ.get("ACOUSTID_API_KEY", "").strip() if shutil.which("fpcalc") else ""
    basis = store.album_basis(album)
    with httpx.Client(follow_redirects=True) as client:
        batch = FingerprintBatch(db, key, now, IdentityProvider(client, api_key, stop), root)
        try:
            decision, recordings, retry = _identify(batch, librarian, album, artists)
        except OSError:
            decision, retry = None, now + _RETRY
    if stop.is_set() or key[0] != navidrome_generation(librarian._discovery_settings_read):
        return
    title = album["album"]
    if decision is None:
        worker_status.outcome("partial", f"{title} could not be checked. It will be tried again.")
        store.defer(db, key, basis, now, retry)
    else:
        if recordings is None and retry == now:
            detail = f"Checked some tracks of {title}. The next run continues."
        elif decision["release_mbid"]:
            detail = f"Matched {title} to its release."
        else:
            detail = f"No single release matches {title}."
        worker_status.outcome("done", detail)
        store.save_album(db, key, basis, (now, retry), decision, recordings,
                         preserve_sleeve=retry != now + _REFRESH)


def entry(librarian, path, stop):
    return worker_schedule.Entry("edition_identity", worker_schedule.interval(_INTERVAL),
                                 lambda: refresh_once(librarian, path, stop), retry_seconds=_INTERVAL,
                                 every_seconds=_INTERVAL)
