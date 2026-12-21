"""Album page sections: ``album``, ``year``, ``genre``, ``description``, ``tracks``, ``similar_artists`` and ``similar_albums``.

Verified complete editions use only their library tracks. Otherwise MusicBrainz and catalog tracks race.
When both are available, prefer the owned count, then completeness, then MusicBrainz. Each track is marked ``owned`` against the library's songs for that album
(by title, by track number and length, or by track number and a near-identical title), and library songs the provider does not list are
appended as owned. When no provider answers, an owned album falls back to the library's own
tracklist. Sections are yielded as they finish, so the album header never waits for the network.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from difflib import SequenceMatcher
from typing import Any

from app.services.album_catalog import track_score
from discovery.recommendations import is_various_artists
from discovery.search.album_artists import local_album_artists, network_album_artists
from discovery.search.artist_identity import compound_credit, primary_artist_name
from discovery.search.artist_sections import (
    ArtistNetwork,
    _available,
    _cached_records,
    _incomplete,
    make_seed_tag_lookups,
    resolve_identity,
    similar_items,
    tag_items,
)
from discovery.search.cache import (
    SIMILAR_TTL_SECONDS, provider_cache_key, read_cached, read_or_revalidate, run_noting_stale, with_fetched_at,
)
from discovery.search.box_sets import box_set_disc_songs, find_box_set_ownership
from discovery.search.disc_layout import disc_of, is_multi_disc, place_unmatched, track_order
from discovery.search.album_position import library_position
from discovery.search.index import OwnedData
from discovery.search.merge import OwnedKeys
from discovery.search.normalize import normalize_key
from discovery.search.quality_label import album_quality_label
from discovery.search.query import artwork_url, playback_fields

ALBUM_SECTION_ORDER = ("album", "album_artists", "year", "genre", "description", "tracks", "similar_artists", "similar_albums")
# A provider track and a library song with the same number and a length within this many seconds are one track.
TRACK_LENGTH_TOLERANCE_SECONDS = 3
TITLE_LIKENESS = 0.85
SIMILAR_ALBUM_ARTISTS = 6
SIMILAR_ALBUM_LIMIT = 12


def _payload_key(section: str) -> str:
    return section if section in ("year", "genre", "description") else "items"


def find_album(data: OwnedData, artist_key: str, album_key: str, album_id: str | None) -> dict[str, Any] | None:
    """The owned album for a route key; a Navidrome ID breaks ties between albums sharing one."""
    if album_id:
        # A Navidrome ID names the album exactly, even when the song's artist differs from the album's.
        resolved_id = data.album_id_map.get(album_id, album_id)
        by_id = next((a for a in data.albums if a["id"] == resolved_id), None)
        if by_id is not None:
            return by_id
    matches = [a for a in data.albums if a["key"] == f"{artist_key}/{album_key}"]
    return matches[0] if matches else None


def _resolve_owned_artist(
    data: OwnedData | None, album: dict[str, Any] | None, artist_key: str,
) -> dict[str, Any] | None:
    """Resolve the canonical owned artist for an album page, following artist-crosswalk merges."""
    if data is None:
        return None
    canonical = data.artist_identities.canonical
    if album and album.get("artist_id"):
        target_id = canonical.get(album["artist_id"], album["artist_id"])
        found = data.artists_by_id.get(target_id)
        if found is not None:
            return found
    by_key = next((a for a in data.artists if a["key"] == artist_key), None)
    if by_key is not None:
        return by_key
    for orig in data.original_artists.values():
        if orig["key"] == artist_key:
            target_id = canonical.get(orig["id"], orig["id"])
            found = data.artists_by_id.get(target_id)
            if found is not None:
                return found
    return None


def _format_owned_tracks(songs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_on_disc: dict[int, int] = {}
    tracks = []
    for s in songs:
        disc = disc_of(s)
        seen_on_disc[disc] = seen_on_disc.get(disc, 0) + 1
        track = {**playback_fields(s), "track_number": s["track_number"] or seen_on_disc[disc], "title": s["name"],
                 "duration_seconds": s["duration"] or 0, "artist": s.get("artist"), "owned": True}
        tracks.append(track)
    return tracks


def owned_tracks(data: OwnedData, album_id: str) -> list[dict[str, Any]]:
    songs = sorted(
        (s for s in data.songs if s["album_id"] == album_id),
        key=track_order,
    )
    return _format_owned_tracks(songs)


def titles_alike(a: str, b: str) -> bool:
    """Whether two normalized titles name one song written a little differently.

    "Excerpts From The Blues" / "Excerpt From the Blues" are alike by spelling; "Easy To Love" /
    "You'd Be So Easy to Love" are alike because one holds every word of the other (at least two).
    """
    if not a or not b:
        return False
    words_a, words_b = set(a.split()), set(b.split())
    short, long = sorted((words_a, words_b), key=len)
    if len(short) >= 2 and short <= long:
        return True
    return SequenceMatcher(None, a, b).ratio() >= TITLE_LIKENESS


def _matched_artist(track: dict[str, Any], song: dict[str, Any]) -> str | None:
    local = song.get("artist")
    if local and not is_various_artists(local):
        return local
    return track.get("artist") or local


def mark_owned_tracks(provider: list[dict[str, Any]], songs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The provider's tracklist with ``owned`` on each track, plus library songs it does not list.

    ``songs`` are the library's songs for this album. A track is owned when a song has the same
    normalized title, or the same track number and a length within a few seconds (remasters
    rename tracks but keep their place), or the same track number and a title that is alike
    (``titles_alike``: plural/spelling differences, or one title holding the other's words). Songs matching no track are appended as owned.
    When the songs span several discs, every track also gets its ``disc_number`` and its number
    on that disc (see ``disc_layout``).
    """
    multi = is_multi_disc(songs)
    unmatched = list(songs)
    matched: dict[int, dict[str, Any]] = {}
    for index, track in enumerate(provider):
        key = normalize_key(track["title"])
        song = next((s for s in unmatched if s["name_key"] == key), None)
        if song is not None:
            unmatched.remove(song)
            matched[index] = song
    for index, track in enumerate(provider):
        if index in matched or not track.get("duration_seconds"):
            continue
        # The provider counts straight through the album, so its number only means the song's
        # own number on disc 1.
        song = next((
            s for s in unmatched
            if s["track_number"] == track["track_number"] and s["duration"]
            and (not multi or disc_of(s) == 1)
            and abs(s["duration"] - track["duration_seconds"]) <= TRACK_LENGTH_TOLERANCE_SECONDS
        ), None)
        if song is not None:
            unmatched.remove(song)
            matched[index] = song
    for index, track in enumerate(provider):
        if index in matched:
            continue
        key = normalize_key(track["title"])
        song = next((
            s for s in unmatched
            if s["track_number"] == track["track_number"]
            and (not multi or disc_of(s) == 1)
            and titles_alike(key, s["name_key"])
        ), None)
        if song is not None:
            unmatched.remove(song)
            matched[index] = song
    items = [
        {
            **track, **playback_fields(matched[index]), "owned": True,
            "track_number": matched[index]["track_number"] or track["track_number"],
            "artist": _matched_artist(track, matched[index]),
        } if index in matched else {**track, "owned": False}
        for index, track in enumerate(provider)
    ]
    if multi and matched:
        known = {i: (disc_of(song), song["track_number"] or provider[i]["track_number"]) for i, song in matched.items()}
        for index, (disc, number) in place_unmatched(len(provider), known).items():
            items[index]["disc_number"], items[index]["track_number"] = disc, number
    extras = sorted(unmatched, key=track_order)
    for song in extras:
        extra = {
            **playback_fields(song),
            "track_number": song["track_number"] or len(items) + 1,
            "title": song["name"], "duration_seconds": song["duration"] or 0,
            "artist": song.get("artist"), "owned": True,
        }
        items.append(extra)
    if multi and matched:
        items.sort(key=lambda t: (t["disc_number"], t["track_number"]))
    return items


def _tracks_cache_key(artist: str, album: str) -> str:
    return provider_cache_key("tracks", 0, f"{normalize_key(artist)}/{normalize_key(album)}", "tracks")


def _provider_matches_owned(marked: list[dict[str, Any]], provider_count: int, owned_count: int) -> bool:
    """True when at least one provider track matched an owned library song."""
    return len(marked) < provider_count + owned_count


def _musicbrainz_tracks(
    network: ArtistNetwork, artist: str, album: str, release_group_mbid: str | None, *, remaining, cancelled,
) -> list[dict[str, Any]]:
    """Fetch a tracklist directly from MusicBrainz (by release-group MBID or exact name)."""
    if release_group_mbid:
        return network.musicbrainz.release_group_tracks(
            release_group_mbid, remaining=remaining, cancelled=cancelled,
        )
    if callable(getattr(network.musicbrainz, "release_groups_named", None)):
        return _musicbrainz_tracks_by_name(network, artist, album, remaining=remaining, cancelled=cancelled)
    return []


def race_tracks(
    network: ArtistNetwork, artist: str, album: str, release_group_mbid: str | None, *, remaining, cancelled,
    on_rg_mbid=None, expected_count=None,
) -> list[dict[str, Any]]:
    """The first non-empty tracklist from any source; cached for a week once found.

    A tracklist past its week but under ten times it is served while one background race runs (K2).
    """
    key = _tracks_cache_key(artist, album)
    hit = read_or_revalidate(
        network.cache_read, key, submit=network.refresh_submit, positive_ttl=SIMILAR_TTL_SECONDS,
        refetch=lambda remaining, cancelled: _race_and_store(
            network, key, artist, album, release_group_mbid, remaining=remaining, cancelled=cancelled,
            expected_count=expected_count),
    )
    if hit:
        if on_rg_mbid is not None and not release_group_mbid:
            entry = network.cache_read(key)
            if isinstance(entry, dict) and entry.get("release_group_mbid"):
                on_rg_mbid(entry["release_group_mbid"])
        return hit
    return _race_and_store(
        network, key, artist, album, release_group_mbid, remaining=remaining, cancelled=cancelled,
        expected_count=expected_count, on_rg_mbid=on_rg_mbid,
    )


def _match_release_group_id(groups: list[dict[str, Any]], artist: str, album: str) -> str | None:
    """The release-group ID of an exact normalized artist-and-title match from MusicBrainz search."""
    artist_key, album_key = normalize_key(artist), normalize_key(album)
    if not artist_key or not album_key:
        return None
    for group in groups:
        credit = "".join(
            str(part.get("name") or "") + str(part.get("joinphrase") or "")
            for part in group.get("artist-credit") or []
            if isinstance(part, dict)
        )
        if group.get("id") and normalize_key(group.get("title") or "") == album_key \
                and normalize_key(credit) == artist_key:
            return str(group["id"])
    return None


def _musicbrainz_tracks_by_name(
    network: ArtistNetwork, artist: str, album: str, *, remaining, cancelled,
    on_rg_mbid=None,
) -> list[dict[str, Any]]:
    """Resolve an unowned album's release-group MBID by name and fetch its MusicBrainz tracklist."""
    groups = network.musicbrainz.release_groups_named(artist, album, remaining=remaining, cancelled=cancelled)
    mbid = _match_release_group_id(groups, artist, album)
    if not mbid:
        return []
    if on_rg_mbid is not None:
        on_rg_mbid(mbid)
    return network.musicbrainz.release_group_tracks(mbid, remaining=remaining, cancelled=cancelled)


def _race_and_store(
    network: ArtistNetwork, key: str, artist: str, album: str, release_group_mbid: str | None, *, remaining, cancelled,
    on_rg_mbid=None, expected_count=None,
) -> list[dict[str, Any]]:
    """Race the tracklist sources; store the first non-empty answer that arrives in time."""
    resolved_rg: list[str] = []

    def remember_rg(mbid: str) -> None:
        if not resolved_rg:
            resolved_rg.append(mbid)
        if on_rg_mbid is not None:
            on_rg_mbid(mbid)

    attempts = []
    if network.deezer_tracks is not None:
        attempts.append(lambda: network.deezer_tracks(artist, album))
    if release_group_mbid:
        attempts.append(lambda: network.musicbrainz.release_group_tracks(
            release_group_mbid, remaining=remaining, cancelled=cancelled))
    elif callable(getattr(network.musicbrainz, "release_groups_named", None)):
        attempts.append(lambda: _musicbrainz_tracks_by_name(
            network, artist, album, remaining=remaining, cancelled=cancelled, on_rg_mbid=remember_rg))
    if not attempts:
        raise RuntimeError("no tracklist source")

    pool = ThreadPoolExecutor(max_workers=len(attempts))
    try:
        priority = {pool.submit(attempt): i for i, attempt in enumerate(attempts)}
        pending = set(priority)
        failed = 0
        candidates = []
        while pending:
            done, pending = wait(pending, timeout=max(0.0, remaining()), return_when=FIRST_COMPLETED)
            if not done and not candidates:
                raise TimeoutError("deadline")
            for future in done:
                try:
                    tracks = future.result()
                except Exception:
                    failed += 1
                    continue
                if tracks:
                    candidates.append((track_score(tracks, expected_count), priority[future], tracks))
            if candidates:
                score, _, tracks = max(candidates)
                if done and pending and score != (bool(expected_count), 1):
                    continue
                if remaining() > 0:
                    payload: dict[str, Any] = {"at": time.time(), "results": tracks}
                    if resolved_rg:
                        payload["release_group_mbid"] = resolved_rg[0]
                    network.cache_write(key, payload)
                return tracks
        if failed == len(attempts):
            raise RuntimeError("all tracklist sources failed")
        return []
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _first_unowned_album(artist: dict[str, Any], albums: list[dict[str, Any]], owned: OwnedKeys) -> dict[str, Any] | None:
    for album in albums:
        if owned.owns(album):
            continue
        return {
            "name": album["name"],
            "artist": artist["name"],
            "artist_key": artist["key"],
            "key": f"{artist['key']}/{normalize_key(album['name'])}",
            "year": album["year"],
            "owned": False,
            "release_group_mbid": album["release_group_mbid"],
            "sources": [album["source"]],
        }
    return None


def similar_albums(
    network: ArtistNetwork, similar: list[dict[str, Any]], owned: OwnedKeys, *, remaining, cancelled,
) -> list[dict[str, Any]]:
    """One top album per similar artist that the library does not own, in the artists' order.

    Cached artists are resolved first so a slow uncached MusicBrainz lookup cannot starve cached
    entries if the page deadline arrives mid-loop.
    """
    candidates = list(enumerate(similar[:SIMILAR_ALBUM_ARTISTS]))
    found_by_index: dict[int, dict[str, Any]] = {}
    uncached: list[tuple[int, dict[str, Any]]] = []
    now = time.time()
    for index, artist in candidates:
        mbid = artist.get("mbid")
        if mbid:
            cached = read_cached(
                network.cache_read,
                provider_cache_key("musicbrainz", 0, f"artist-mbid:{mbid}", "studio-albums"),
                now,
            )
            if cached is not None:
                entry = _first_unowned_album(artist, cached, owned)
                if entry is not None:
                    found_by_index[index] = entry
                continue
        uncached.append((index, artist))

    for index, artist in uncached:
        if remaining() <= 0 or cancelled.is_set():
            break
        try:
            mbid = artist.get("mbid") or resolve_identity(
                network, artist["name"], None, remaining=remaining, cancelled=cancelled,
            )
            if not mbid:
                continue
            albums = _cached_records(
                network,
                provider_cache_key("musicbrainz", 0, f"artist-mbid:{mbid}", "studio-albums"),
                lambda remaining, cancelled, m=mbid: network.musicbrainz.albums_by_artist(
                    m, remaining=remaining, cancelled=cancelled,
                ),
                remaining,
                cancelled,
            )
        except Exception:
            continue
        entry = _first_unowned_album(artist, albums, owned)
        if entry is not None:
            found_by_index[index] = entry
    return [found_by_index[i] for i in sorted(found_by_index)][:SIMILAR_ALBUM_LIMIT]


def album_sections(
    network: ArtistNetwork | None,
    data: OwnedData | None,
    *,
    album: dict[str, Any] | None,
    artist: str,
    artist_key: str,
    name: str,
    year: int | None,
    release_group_mbid: str | None,
    artwork_choice: int | None = None,
    edition_identity: dict | None = None,
    cached_description: dict | None = None,
    cached_year: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield each section object as it completes. ``album`` is the owned index entry, if any."""
    owned_artist = _resolve_owned_artist(data, album, artist_key)
    library_genre = (album or {}).get("genre") or (owned_artist or {}).get("genre")
    place = library_position(data, album)
    owned_via = (
        find_box_set_ownership(data, owned_artist["id"] if owned_artist else None, artist_key, name)
        if album is None and data is not None
        else None
    )
    album_discs = album.get("disc_titles") if album else None
    album_header = {
        "name": album["name"] if album else name,
        "artist": album["artist"] if album else artist,
        "artist_key": artist_key,
        "artist_id": album["artist_id"] if album else None,
        "key": album["key"] if album else f"{artist_key}/{normalize_key(name)}",
        "year": album["year"] if album else year,
        "owned": album is not None or owned_via is not None,
        "id": album["id"] if album else None,
        "artwork_url": artwork_url(album["id"]) if album else None,
        # The owner's picked cover (an artwork ``image_id``), or null; the picked image is what ``artwork_url`` serves.
        "artwork_choice": artwork_choice if album else None,
        "release_group_mbid": (album or {}).get("release_group_mbid") or release_group_mbid,
        "song_count": album["song_count"] if album else None,
        **({"edition_identity": edition_identity} if edition_identity else {}),
        **({"discs": album_discs} if album_discs else {}),
        **({"owned_via": owned_via} if owned_via else {}),
        # Place in the library by album name, "0418 / 1284" (Index theme); null for an album not owned.
        "library_position": place[0] if place else None,
        "library_total": place[1] if place else None,
        # One file-quality tag for the whole album (``FLAC``, ``lossless``, ``320k``); null when unknown.
        "quality": album_quality_label(s for s in data.songs if s["album_id"] == album["id"]) if album and data else None,
    }
    yield _available("album", "album", album_header)

    # An owned album sends the library's tracklist at once, so the page is not empty while the provider race below runs. The
    # provider's tracklist follows as a second `tracks` section and replaces it; clients keep the last section of each name.
    # Permanent (owner decision 2026-11-17, docs/plans/efficiency.md K3 "K3 part 2 measured"): after the owned prefetch a stored
    # provider tracklist arrives about 3 ms later, but albums no provider has, and albums not yet prefetched, still race.
    early_tracks = (
        owned_tracks(data, album["id"])
        if album and data
        else _format_owned_tracks(box_set_disc_songs(data, owned_via))
    )
    if early_tracks:
        yield _available("tracks", "items", early_tracks)

    shown_artist = album["artist"] if album else artist
    various_artists = is_various_artists(shown_artist)
    early_artists = local_album_artists(data, album, shown_artist)
    needs_network_artists = (
        network is not None and not various_artists and not early_artists and compound_credit(shown_artist)
    )
    if not needs_network_artists:
        yield _available("album_artists", "items", early_artists)

    if various_artists:
        yield _available("similar_artists", "items", [])
        yield _available("similar_albums", "items", [])
    if library_genre or various_artists:
        yield _available("genre", "genre", library_genre.casefold() if library_genre else None)

    known_year = album["year"] if album else year
    if network is None:
        if not early_tracks:
            yield _available("tracks", "items", [])
        if known_year is not None or cached_year is not None:
            yield _available("year", "year", known_year if known_year is not None else cached_year)
        if cached_description:
            yield _available("description", "description", cached_description)
        return

    owned = OwnedKeys(data)
    artist_id = owned_artist["id"] if owned_artist else None
    cancelled = threading.Event()
    deadline_at = network.clock() + network.deadline_seconds

    def remaining() -> float:
        return deadline_at - network.clock()

    lookup_artist = owned_artist["name"] if owned_artist else shown_artist
    shown_name = album["name"] if album else name
    rg_mbid = (album or {}).get("release_group_mbid") or release_group_mbid

    identity_lock = threading.Lock()
    identity: dict[str, str | None] = {}

    def mbid_once() -> str | None:
        """Resolve the album artist's MBID at most once so ``genre`` and ``similar`` never duplicate the lookup."""
        with identity_lock:
            if "mbid" not in identity:
                identity["mbid"] = resolve_identity(
                    network, lookup_artist, artist_id, remaining=remaining, cancelled=cancelled,
                    known_mbid=(owned_artist or {}).get("mbid"),
                )
            return identity["mbid"]

    seed_tags_once, seed_styles_once = make_seed_tag_lookups(
        network, lookup_artist, remaining=remaining, cancelled=cancelled,
    )

    def year_job() -> dict[str, Any]:
        found = network.album_year(shown_artist, shown_name) if network.album_year else None
        return _available("year", "year", found)

    def description_job() -> dict[str, Any]:
        found = network.album_description(shown_artist, shown_name) if network.album_description else None
        return {**_available("description", "description", found or {"paragraphs": [], "source": "Apple Music", "url": None})}

    resolved_rg_holder: list[str] = []

    def note_rg_mbid(found_mbid: str) -> None:
        if found_mbid and not resolved_rg_holder:
            resolved_rg_holder.append(found_mbid)

    def tracks_job() -> dict[str, Any]:
        library = (
            owned_tracks(data, album["id"])
            if album and data
            else _format_owned_tracks(box_set_disc_songs(data, owned_via))
        )
        try:
            provider = race_tracks(
                network, shown_artist, shown_name, rg_mbid, expected_count=len(library),
                remaining=remaining, cancelled=cancelled, on_rg_mbid=note_rg_mbid if not rg_mbid else None,
            )
        except Exception:
            if not library:
                raise
            # No provider answered: an owned album still lists what the library has.
            return _available("tracks", "items", library)
        songs = (
            sorted(
                (s for s in data.songs if s["album_id"] == album["id"]), key=lambda s: s["track_number"] or 0,
            )
            if album and data
            else box_set_disc_songs(data, owned_via)
        )
        if not provider:
            return _available("tracks", "items", library)
        marked = mark_owned_tracks(provider, songs)
        if songs and not _provider_matches_owned(marked, len(provider), len(songs)):
            # The winning provider tracklist (e.g. a homonymous bootleg on Deezer) has zero overlap
            # with the owned album's tracks. Try MusicBrainz directly before falling back to the library.
            if remaining() > 0 and not cancelled.is_set():
                try:
                    mb_tracks = _musicbrainz_tracks(
                        network, shown_artist, shown_name, rg_mbid, remaining=remaining, cancelled=cancelled,
                    )
                except Exception:
                    mb_tracks = []
                if mb_tracks:
                    mb_marked = mark_owned_tracks(mb_tracks, songs)
                    if _provider_matches_owned(mb_marked, len(mb_tracks), len(songs)):
                        if remaining() > 0:
                            network.cache_write(
                                _tracks_cache_key(shown_artist, shown_name),
                                {"at": time.time(), "results": mb_tracks},
                            )
                        return _available("tracks", "items", mb_marked)
            return _available("tracks", "items", library)
        return _available("tracks", "items", marked)

    def genre_job() -> dict[str, Any]:
        tags = tag_items(
            network, lookup_artist, artist_id, remaining=remaining, cancelled=cancelled,
            known_mbid=mbid_once(),
            seed_tags_lookup=seed_tags_once, seed_styles_lookup=seed_styles_once,
        )
        names = tags.get("items") or []
        return {**_available("genre", "genre", names[0]["name"] if names else None), "complete": tags["complete"]}

    def similar_job() -> dict[str, Any]:
        section = similar_items(
            network, lookup_artist, artist_id, owned,
            remaining=remaining, cancelled=cancelled,
            known_mbid=mbid_once(),
            seed_tags_lookup=seed_tags_once, seed_styles_lookup=seed_styles_once,
        )
        if not section.get("items") and not cancelled.is_set() and remaining() > 0:
            lead = primary_artist_name(shown_artist)
            if lead:
                lead_key = normalize_key(lead)
                lead_owned = next((a for a in (data.artists if data else ()) if a["key"] == lead_key), None)
                fallback = similar_items(
                    network, lead, lead_owned["id"] if lead_owned else None, owned,
                    remaining=remaining, cancelled=cancelled,
                    known_mbid=(lead_owned or {}).get("mbid"),
                )
                if fallback.get("items"):
                    section = fallback
        section["section"] = "similar_artists"
        return section

    def album_artists_job() -> dict[str, Any]:
        found = network_album_artists(
            network, data, shown_artist, shown_name, rg_mbid, remaining=remaining, cancelled=cancelled,
        )
        return _available("album_artists", "items", found)

    # The year is in the section at once when the library or the caller knows it; otherwise it is looked up.
    pool = ThreadPoolExecutor(max_workers=6)

    def submit(job):
        # Each job notes the stale rows it serves; its section then states the oldest as ``fetched_at`` (K2).
        return pool.submit(run_noting_stale, job)

    try:
        pending = {submit(description_job): "description"}
        if not (album and early_tracks and edition_identity and edition_identity.get("status") == "confirmed"
                and edition_identity.get("complete") is True):
            pending[submit(tracks_job)] = "tracks"
        if needs_network_artists:
            pending[submit(album_artists_job)] = "album_artists"
        if not various_artists:
            pending[submit(similar_job)] = "similar_artists"
            if not library_genre:
                pending[submit(genre_job)] = "genre"
        if known_year is not None:
            yield _available("year", "year", known_year)
        else:
            pending[submit(year_job)] = "year"
        while pending:
            done, _ = wait(set(pending), timeout=max(0.0, remaining()), return_when=FIRST_COMPLETED)
            if not done:
                for future, section in pending.items():
                    # The library's tracklist already went out; a late provider must not blank it (see early_tracks).
                    if section == "tracks" and early_tracks:
                        continue
                    yield _incomplete(section, "deadline", _payload_key(section))
                    if section == "similar_artists":
                        yield _incomplete("similar_albums", "deadline", "items")
                break
            for future in done:
                section = pending.pop(future)
                try:
                    result, oldest = future.result()
                    result = with_fetched_at(result, oldest)
                except TimeoutError:
                    result = _incomplete(section, "deadline", _payload_key(section))
                except Exception:
                    result = _incomplete(section, "source_failed", _payload_key(section))
                if section == "tracks" and early_tracks and not result.get("available"):
                    continue
                if section == "tracks" and not rg_mbid and resolved_rg_holder:
                    yield _available("album", "album", {**album_header, "release_group_mbid": resolved_rg_holder[0]})
                yield result
                if section == "similar_artists":
                    items = result.get("items") or []
                    pending[submit(lambda items=items: {
                        "section": "similar_albums", "available": True, "complete": result["complete"],
                        "reason": None if result["complete"] else result["reason"],
                        "items": similar_albums(network, items, owned, remaining=remaining, cancelled=cancelled),
                    })] = "similar_albums"
    finally:
        cancelled.set()
        pool.shutdown(wait=False, cancel_futures=True)
