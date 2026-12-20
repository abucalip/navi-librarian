"""Deterministic example responses for the Server V2 contract fixtures.

``build_fixtures`` seeds a throwaway store with fixed data (no clock, no network, no
provider) and returns ``{file name: document}``. ``scripts/write_intelligence_fixtures.py``
writes them to ``intelligence/contract-fixtures``; a test rebuilds them and fails when the
files drift from the builders, so a response change cannot ship without updated fixtures.
"""
from __future__ import annotations

import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

from datetime import date

from discovery.search.index import build_owned_data

from ..health import build_report
from ..insights import (
    AnniversaryConfig, CanonConfig, ComparisonSet, DatedAlbum, SeriesConfig, SetItem, WorldAlbum,
    find_anniversaries, find_hidden_canon, find_series_progress, save_anniversaries, save_canon, save_series,
)
from ..insights.anniversaries import CARD_KIND as ANNIVERSARY_KIND
from ..insights.hidden_canon import CARD_KIND as CANON_KIND
from ..insights.series_completion import CARD_KIND as SERIES_KIND
from ..ingest.navidrome import normalize_album
from ..knowledge import KnowledgeReader
from ..taste import Listen, ProfileConfig, build_profiles, save_profiles
from ..taste.artist_stats import build_artist_stats, save_artist_stats
from ..taste.context import build_context_profiles
from ..taste.context_persistence import save_context_profiles
from ..taste.listens_by_day import build_listens_by_day, save_listens_by_day
from .artist_insights import build_artist_insights_body
from .taste import build_taste_body
from ..graph import Limits
from ..resolution import unresolved
from ..store import generations, open_store
from ..store import repositories as repo
from .bodies import build_health_body, build_unresolved_body
from .insights import build_insights_body
from .capabilities import ServerFacts, build_capabilities
from .changes import build_changes
from .feedback import build_intake_body, build_suppression_body
from .smart_playlists import build_list_body as build_smart_list, build_put_body, build_result_body
from .etag import etag_for

_MB_A = "11111111-1111-1111-1111-111111111111"
_MB_B = "22222222-2222-2222-2222-222222222222"
_MB_C = "33333333-3333-3333-3333-333333333333"


def _albums() -> list:
    clean = {
        "id": "al-1", "name": "Rumours", "artist": "Fleetwood Mac", "artistId": "ar-1",
        "artists": [{"id": "ar-1", "musicBrainzId": _MB_A}], "musicBrainzId": _MB_A,
        "songCount": 2, "genres": [{"name": "Rock"}],
        "song": [
            {"id": "al-1-1", "track": 1, "discNumber": 1, "year": 1977, "musicBrainzId": _MB_A,
             "replayGain": {"trackGain": -6.0}},
            {"id": "al-1-2", "track": 2, "discNumber": 1, "year": 1977, "musicBrainzId": _MB_B,
             "replayGain": {"trackGain": -7.0}},
        ],
    }
    gappy = {
        "id": "al-2", "name": "Kind of Blue", "artist": "Miles Davis", "artistId": "ar-2",
        "artists": [], "songCount": 5, "genres": [],
        "song": [
            {"id": "al-2-1", "track": 1, "discNumber": 1, "year": 1959},
            {"id": "al-2-3", "track": 3, "discNumber": 1, "year": 1959},
        ],
    }
    return [normalize_album(clean), normalize_album(gappy)]


def build_fixtures() -> dict[str, dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        db = open_store(Path(tmp) / "intelligence.sqlite3")
        try:
            return _build(db)
        finally:
            db.close()


def _insight_fixtures() -> dict[str, dict[str, Any]]:
    """Cards for three lenses in a store of their own, so the Phase 1 fixtures stay as they were."""
    with tempfile.TemporaryDirectory() as tmp:
        db = open_store(Path(tmp) / "insights.sqlite3")
        try:
            series = ComparisonSet("fx-series", "series", "Example label catalogue",
                                   tuple(SetItem(f"fx-{i}", f"Title {i}", 2000 + i) for i in range(4)))
            save_series(db, find_series_progress([series], ["fx-0", "fx-1"], SeriesConfig()), now=1_700_000_000.0)
            world = [WorldAlbum("fx-w1", "Loveless", "My Bloody Valentine", 1991, ("shoegaze", "dream pop"), 5000)]
            save_canon(db, find_hidden_canon(world, [], ["shoegaze", "dream pop"], CanonConfig()),
                       now=1_700_000_000.0)
            albums = [DatedAlbum("fx-a1", "Example Album", "Example Artist", "2016-06-01")]
            save_anniversaries(db, find_anniversaries(albums, [], date(2026, 6, 1), AnniversaryConfig()),
                               now=1_700_000_000.0)
            return {
                "insights_all_off.json": {
                    "request": "GET /api/insights", "response": build_insights_body(db),
                },
                "insights_three_on.json": {
                    "request": "GET /api/insights?lenses=series_completion,hidden_canon,anniversary",
                    "response": build_insights_body(db, enabled=(SERIES_KIND, CANON_KIND, ANNIVERSARY_KIND)),
                },
            }
        finally:
            db.close()


_K = {name: f"{n:08d}-0000-4000-8000-000000000000" for n, name in enumerate(
    ("artist", "second", "label", "work", "cover", "release", "group", "recording", "other",
     "country", "city", "place", "event"), start=1)}


def _knowledge_fixtures() -> dict[str, dict[str, Any]]:
    """Knowledge pages from a small store of their own (fixed ids and clock, no slice file needed)."""
    with tempfile.TemporaryDirectory() as tmp:
        db = open_store(Path(tmp) / "knowledge.sqlite3")
        try:
            return _knowledge(db)
        finally:
            db.close()


def _knowledge(db) -> dict[str, dict[str, Any]]:
    dump = dict(evidence_class="source_explicit", match_quality="exact_mbid", source="musicbrainz_dump")
    mb = {**dump, "source": "musicbrainz"}
    e = lambda kind, name, key, **kw: repo.upsert_entity(db, kind, name, mbid=_K[key], **kw)[0]
    artist = e("artist", "Example Artist", "artist")
    second = e("artist", "Example Guest", "second")
    label = e("label", "Example Records", "label")
    work = e("work", "Example Song", "work")
    cover = e("recording", "Example Song (cover)", "cover")
    release = e("release", "Example Album", "release", owned=True)
    group = e("release_group", "Example Album", "group")
    recording = e("recording", "Example Song", "recording")
    repo.add_edge(db, release, group, "member_of", **mb)
    repo.add_edge(db, recording, release, "appears_on", role="1/1", **mb)
    repo.add_edge(db, artist, release, "producer", role="executive", **dump)
    repo.add_edge(db, artist, recording, "instrument", role="guitar", **dump)
    repo.add_edge(db, second, recording, "vocal", role="lead vocals", **dump)
    repo.add_edge(db, label, release, "publisher", **dump)
    repo.add_edge(db, recording, work, "performance", **dump)
    repo.add_edge(db, cover, work, "performance", role="cover", **dump)
    repo.add_edge(db, artist, work, "composer", **dump)
    # Context (Phase 5): kept off the first artist's two-hop neighbourhood so the connections fixtures hold.
    country = e("area", "Exampleland", "country")
    city = e("area", "Example City", "city")
    place = e("place", "Example Studio", "place")
    event = e("event", "Example Festival", "event")
    repo.add_edge(db, city, country, "part of", **dump)
    repo.add_edge(db, place, city, "area", **dump)
    repo.add_edge(db, place, cover, "recording location", **dump)
    repo.add_edge(db, second, place, "owner", **dump)
    repo.add_edge(db, event, place, "held at", **dump)
    repo.add_edge(db, second, event, "main performer", **dump)
    repo.add_edge(db, event, cover, "recorded in", **dump)
    with db:
        db.execute("INSERT INTO area_facts (entity_id, kind, iso_code) VALUES (?, 'country', 'XX')", (country,))
        db.execute("INSERT INTO area_facts (entity_id, kind, iso_code) VALUES (?, 'city', NULL)", (city,))
        db.execute("INSERT INTO place_facts (entity_id, kind, latitude, longitude, begin_date, end_date) "
                   "VALUES (?, 'studio', 48.85, 2.41, '1970', NULL)", (place,))
        db.execute("INSERT INTO event_facts (entity_id, kind, begin_date, end_date, cancelled) "
                   "VALUES (?, 'festival', '1971-06', '1971-06', 0)", (event,))
        db.execute("INSERT INTO release_facts (entity_id, date, country, status) VALUES (?, '2001-05-01', 'GB', 'official')",
                   (release,))
        db.execute("INSERT INTO artist_life_span (entity_id, begin_date, end_date, ended) VALUES (?, '1970', NULL, 0)", (artist,))
    pending = KnowledgeReader(db, clock=lambda: 2000.0)
    before = {"knowledge_person_slice_pending.json": ("GET /api/knowledge/person?mbid=" + _K["artist"],
                                                      pending.person_page(mbid=_K["artist"]))}
    with db:
        for key, value in (("dump_timestamp", "2026-11-04"), ("schema_sequence", "31"), ("loaded_at", "1000")):
            db.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f"musicbrainz_slice.{key}", value))
    r = KnowledgeReader(db, clock=lambda: 2000.0)
    pages = {
        "knowledge_album.json": (f"GET /api/knowledge/album?mbid={_K['release']}", r.album_dossier(mbid=_K["release"])),
        "knowledge_person.json": (f"GET /api/knowledge/person?mbid={_K['artist']}", r.person_page(mbid=_K["artist"])),
        "knowledge_label.json": (f"GET /api/knowledge/label?mbid={_K['label']}", r.label_page(mbid=_K["label"])),
        "knowledge_work.json": (f"GET /api/knowledge/work?mbid={_K['work']}", r.work_page(mbid=_K["work"])),
        "knowledge_place.json": (f"GET /api/knowledge/place?mbid={_K['place']}", r.place_page(mbid=_K["place"])),
        "knowledge_event.json": (f"GET /api/knowledge/event?mbid={_K['event']}", r.event_page(mbid=_K["event"])),
        "knowledge_recording_works.json": (f"GET /api/knowledge/recording-works?mbid={_K['recording']}",
                                           r.works_of_recording(mbid=_K["recording"])),
    }
    start = f"type=artist&mbid={_K['artist']}"
    first = r.connections_page(mbid=_K["artist"], type="artist", limits=Limits(max_depth=2, max_rows=200, page_size=2))
    pages["knowledge_connections.json"] = (f"GET /api/knowledge/connections?{start}&depth=2&limit=50",
                                           r.connections_page(mbid=_K["artist"], type="artist",
                                                              limits=Limits(max_depth=2, max_rows=200, page_size=50)))
    pages["knowledge_connections_page1.json"] = (f"GET /api/knowledge/connections?{start}&depth=2&limit=2", first)
    pages["knowledge_connections_page2.json"] = (
        f"GET /api/knowledge/connections?{start}&depth=2&limit=2&cursor=<next_cursor of knowledge_connections_page1.json>",
        r.connections_page(mbid=_K["artist"], type="artist", cursor=first["next_cursor"],
                           limits=Limits(max_depth=2, max_rows=200, page_size=2)))
    return {name: {"request": req, "response": body} for name, (req, body) in {**before, **pages}.items()}



_G = {name: f"{n:08d}-0000-4000-8000-000000000090" for n, name in enumerate(
    ("leader", "a", "b", "c", "musician", "rec_a", "rec_b", "rec_c"), start=1)}


def _connections_graph_fixtures() -> dict[str, dict[str, Any]]:
    """One musician credited on three albums across two pages: the legacy body and the ``include_graph=true`` bodies."""
    with tempfile.TemporaryDirectory() as tmp:
        db = open_store(Path(tmp) / "connections_graph.sqlite3")
        try:
            dump = dict(evidence_class="source_explicit", match_quality="exact_mbid", source="musicbrainz_dump")
            e = lambda kind, name, key: repo.upsert_entity(db, kind, name, mbid=_G[key])[0]  # noqa: E731
            leader = e("artist", "Example Leader", "leader")
            musician = e("artist", "Example Musician", "musician")
            for key, name, date in (("a", "First Album", "1961-05"), ("b", "Second Album", "1964"), ("c", "Third Album", None)):
                album = e("release_group", name, key)
                rec = e("recording", f"{name} Take", f"rec_{key}")
                repo.add_edge(db, leader, album, "producer", **dump)
                repo.add_edge(db, rec, album, "part_of_release", **dump)
                repo.add_edge(db, musician, rec, "instrument", role="piano", **dump)
                if date:
                    with db:
                        db.execute("INSERT INTO release_facts (entity_id, date) VALUES (?, ?)", (album, date))
            with db:
                for key, value in (("dump_timestamp", "2026-11-04"), ("schema_sequence", "31"), ("loaded_at", "1000")):
                    db.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f"musicbrainz_slice.{key}", value))
            r = KnowledgeReader(db, clock=lambda: 2000.0)
            start = f"type=artist&mbid={_G['leader']}&depth=2&collapse_tracks=true"
            walk = lambda size, **kw: r.connections_page(  # noqa: E731
                mbid=_G["leader"], type="artist", collapse_tracks=True,
                limits=Limits(max_depth=2, max_rows=200, page_size=size), **kw)
            first = walk(2, include_graph=True)
            docs = {
                "knowledge_connections_graph_legacy.json": (f"GET /api/knowledge/connections?{start}&limit=50", walk(50)),
                "knowledge_connections_graph_single.json": (
                    f"GET /api/knowledge/connections?{start}&limit=50&include_graph=true", walk(50, include_graph=True)),
                "knowledge_connections_graph_page1.json": (
                    f"GET /api/knowledge/connections?{start}&limit=2&include_graph=true", first),
                "knowledge_connections_graph_page2.json": (
                    f"GET /api/knowledge/connections?{start}&limit=2&include_graph=true"
                    "&cursor=<next_cursor of knowledge_connections_graph_page1.json>",
                    walk(2, include_graph=True, cursor=first["next_cursor"])),
            }
            return {name: {"request": req, "response": body} for name, (req, body) in docs.items()}
        finally:
            db.close()


_FB_NOW = 1_700_000_000.0
_FB_DAY = 86400.0


def _feedback_fixtures() -> dict[str, dict[str, Any]]:
    """Client event intake and the suppression view, in a store of their own with a fixed clock."""
    uid = lambda n: f"{n:08d}-0000-4000-8000-00000000f00d"  # noqa: E731
    skip = {"event_id": uid(1), "client": "macos", "kind": "skip", "subject_kind": "track",
            "subject_id": "tr-1", "mbid": _MB_A, "occurred_at": _FB_NOW - 2 * _FB_DAY,
            "played_seconds": 12, "duration_seconds": 240}
    dismiss = {"event_id": uid(2), "client": "android", "kind": "dismiss", "subject_kind": "card",
               "subject_id": "gem:al-9", "occurred_at": _FB_NOW - 20 * _FB_DAY}
    batch = [
        skip,
        dismiss,
        {**skip},                                         # replay of an item in the same batch
        {**skip, "event_id": uid(3), "kind": "dismiss", "subject_kind": "album", "subject_id": "al-1",
         "played_seconds": 5},                            # durations belong to tracks only
        {**skip, "event_id": "not-a-uuid"},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        db = open_store(Path(tmp) / "feedback.sqlite3")
        try:
            first = build_intake_body(db, batch, _FB_NOW)
            replay = build_intake_body(db, batch, _FB_NOW)
            view = build_suppression_body(db, _FB_NOW)
        finally:
            db.close()
    return {
        "feedback_events_first.json": {
            "request": "POST /api/feedback/events", "request_body": {"events": batch}, "response": first,
        },
        "feedback_events_replay.json": {
            "request": "POST /api/feedback/events (same body again)", "request_body": {"events": batch},
            "response": replay,
        },
        "suppression.json": {"request": "GET /api/insights/suppression", "response": view},
    }


_SP_ID = "00000001-0000-4000-8000-00000005ba17"


def _smart_playlist_fixtures() -> dict[str, dict[str, Any]]:
    """Smart playlist rule sets and one evaluation, in a store of their own with a fixed clock."""
    rule_set = {
        "name": "Old favourites", "match": "all", "order": "most_played", "limit": 25,
        "rules": [
            {"field": "genre", "op": "contains", "value": "rock"},
            {"field": "played_days_ago", "op": "at_least", "value": "30"},
            {"field": "obscurity_band", "op": "equals", "value": "deep_cut"},
            {"field": "year", "op": "at_least", "value": ""},
        ],
    }
    day = 86400
    songs = [
        {"id": "tr-1", "artist": "Fleetwood Mac", "title": "Dreams", "genre": "Rock", "format": "flac",
         "year": 1977, "plays": 40, "rating": 5, "bitrate": 900, "added_at": _FB_NOW - 900 * day,
         "played_at": _FB_NOW - 60 * day},
        {"id": "tr-2", "artist": "Fleetwood Mac", "title": "Go Your Own Way", "genre": "Rock", "format": "flac",
         "year": 1977, "plays": 55, "rating": 4, "bitrate": 900, "added_at": _FB_NOW - 900 * day},
        {"id": "tr-3", "artist": "Miles Davis", "title": "So What", "genre": "Jazz", "format": "mp3",
         "year": 1959, "plays": 12, "bitrate": 320, "added_at": _FB_NOW - 100 * day,
         "played_at": _FB_NOW - 2 * day},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        db = open_store(Path(tmp) / "smart.sqlite3")
        try:
            empty = build_smart_list(db)
            _, first = build_put_body(db, _SP_ID, rule_set, _FB_NOW)
            _, replay = build_put_body(db, _SP_ID, rule_set, _FB_NOW + day)
            _, rejected = build_put_body(db, _SP_ID, {"name": "", "match": "some", "limit": 3}, _FB_NOW)
            listed = build_smart_list(db)
            result = build_result_body(db, _SP_ID, songs, _FB_NOW, seed=1)
        finally:
            db.close()
    return {
        "smart_playlists_empty.json": {"request": "GET /api/playlists/smart", "response": empty},
        "smart_playlist_put_first.json": {
            "request": f"PUT /api/playlists/smart/{_SP_ID}", "request_body": rule_set, "response": first,
        },
        "smart_playlist_put_replay.json": {
            "request": f"PUT /api/playlists/smart/{_SP_ID} (same body again, a day later)", "request_body": rule_set,
            "response": replay,
        },
        "smart_playlist_put_rejected.json": {
            "request": f"PUT /api/playlists/smart/{_SP_ID}", "request_body": {"name": "", "match": "some", "limit": 3},
            "response_status": 400, "response": rejected,
        },
        "smart_playlists_list.json": {"request": "GET /api/playlists/smart", "response": listed},
        "smart_playlist_result.json": {
            "request": f"GET /api/playlists/smart/{_SP_ID}/result?seed=1", "response": result,
            "note": "songs considered: tr-1..tr-3 (not part of the response)",
        },
    }


_TASTE_NOW = 1_700_000_000.0
_DAY = 86400.0
# Small fixture thresholds so each case fits in a few listens; the saved config shows them.
_TASTE_CONFIG = ProfileConfig(now=_TASTE_NOW, min_listens=4, min_attributed=3, min_shift=0.05)


def _listen(days: float, **attrs: tuple[str, ...]) -> Listen:
    return Listen(_TASTE_NOW - days * _DAY, {k: tuple(v) for k, v in attrs.items()})


def _hour_listen(days: int, hour: int, **attrs: tuple[str, ...]) -> Listen:
    """A listen `days` before the fixture day, at this UTC hour: the time-of-day lens reads the hour."""
    day_start = (_TASTE_NOW // _DAY) * _DAY - days * _DAY
    return Listen(day_start + hour * 3600 + 1800, {k: tuple(v) for k, v in attrs.items()})


def _taste_case(listens: list[Listen], with_context: bool = False, with_series: bool = False) -> dict[str, Any]:
    """Save profiles built from these listens in a store of their own and return the taste body.

    ``with_context`` also saves the listening-context lenses and the morning-vs-night contrast, as the refresh does;
    ``with_series`` also saves the listens per UTC day (redesign D2).
    """
    with tempfile.TemporaryDirectory() as tmp:
        db = open_store(Path(tmp) / "taste.sqlite3")
        try:
            save_profiles(db, build_profiles(listens, _TASTE_CONFIG), now=_TASTE_NOW)
            if with_context:
                save_context_profiles(db, build_context_profiles(listens, "UTC", _TASTE_CONFIG), _TASTE_CONFIG, now=_TASTE_NOW)
            if with_series:
                save_listens_by_day(db, build_listens_by_day(listens, _TASTE_NOW - _TASTE_NOW % _DAY), now=_TASTE_NOW)
            return build_taste_body(db)
        finally:
            db.close()


def _context_listens(counts: dict[str, int]) -> list[Listen]:
    """Listens spread over the four time-of-day contexts with these counts, over the last 300 days."""
    hours = {"night": 2, "morning": 8, "afternoon": 14, "evening": 20}
    genres = {"night": ("ambient",), "morning": ("jazz",), "afternoon": ("post-punk",), "evening": ("dream pop",)}
    out: list[Listen] = []
    for name, n in counts.items():
        for i in range(n):
            out.append(_hour_listen(1 + (i * 7) % 300, hours[name] + i % 4, genre=genres[name], era=("1980s",) if i % 2 else ("1990s",)))
    return out


def _artist_insights_fixture() -> dict[str, Any]:
    data = build_owned_data(
        artists=[{"id": "ar-1", "name": "Adele"}, {"id": "ar-9", "name": "Aïwa"}],
        albums=[], songs=[], generation=1, built_at=_TASTE_NOW,
    )
    listens = [_listen(1, artist=("Adele",)), _listen(3, artist=("Adele",)),
               _listen(250, artist=("AIWA",)), _listen(251, artist=("Aïwa",))]
    with closing(open_store(":memory:")) as db:
        save_artist_stats(db, build_artist_stats(listens, _TASTE_NOW), _TASTE_NOW)
        return {"request": "GET /api/insights/artists/recent", "response": build_artist_insights_body(db, data)}


def _taste_fixtures() -> dict[str, dict[str, Any]]:
    """Taste bodies with a headline: rich, thin recent window, sparse genre, and empty (nothing sound); and two with the
    listening-context lenses, one whose morning-vs-night contrast is low sample and one whose contrast is stated."""
    rich = ([_listen(10 + i, genre=("jazz",), artist=("Miles Davis",)) for i in range(6)]
            + [_listen(500 + i, genre=("rock",), artist=("David Bowie",)) for i in range(14)])
    # Recent has one listen (low sample); the mid window is sound and carries the shift.
    thin = ([_listen(10, genre=("jazz",))] + [_listen(150 + i, genre=("jazz",)) for i in range(8)]
            + [_listen(500 + i, genre=("rock",)) for i in range(12)])
    # Genre is attributed on two listens only (low sample); era carries the stated shift.
    sparse = ([_listen(10 + i, era=("2020s",)) for i in range(6)]
              + [_listen(500 + i, era=("1970s",)) for i in range(14)]
              + [_listen(520, genre=("rock",)), _listen(521, genre=("rock",))])
    empty = [_listen(10, genre=("jazz",), artist=("Miles Davis",)), _listen(20, genre=("jazz",)), _listen(500, genre=("rock",))]
    request = "GET /api/insights/taste"
    # Listens on the last 10 complete days (an uneven week), so the 84-day series shows zero days and the 7 against the 7 before.
    daily = [_hour_listen(d, 9 + i) for d in range(1, 11) for i in range(d % 4)] + [_listen(500, genre=("rock",))]
    return {
        "taste_rich.json": {"request": request, "response": _taste_case(rich),
                            "note": "recent window sound; genre pair shift; headline window recent"},
        "taste_thin_window.json": {"request": request, "response": _taste_case(thin),
                                   "note": "recent low_sample (1 listen); headline falls back to mid"},
        "taste_sparse_dimension.json": {"request": request, "response": _taste_case(sparse),
                                        "note": "genre low_sample (2 attributed); headline uses era"},
        "taste_empty.json": {"request": request, "response": _taste_case(empty),
                             "note": "saved but no sound window; headline is null"},
        "taste_listens_by_day.json": {"request": request, "response": _taste_case(daily, with_series=True),
                                      "note": "listens_by_day: 84 UTC days, oldest first, zero days included; present only once a refresh saved it"},
        "taste_context.json": {"request": request,
                               "response": _taste_case(_context_listens({"night": 60, "morning": 120, "afternoon": 90, "evening": 200}), with_context=True),
                               "note": "saved context lenses; night has 60 listens, under the 100 the contrast needs: low_sample, nothing compared"},
        "taste_context_contrast.json": {"request": request,
                                        "response": _taste_case(_context_listens({"night": 130, "morning": 120, "afternoon": 90, "evening": 200}), with_context=True),
                                        "note": "saved context lenses; both morning and night hold 100 or more listens: the contrast is stated"},
    }


def _build(db) -> dict[str, dict[str, Any]]:
    empty_caps = build_capabilities(db)
    empty_changes = build_changes(db, 0)

    unresolved.queue_unresolved(
        db, "album", "al-2",
        [{"mbid": _MB_B, "title": "Kind of Blue", "artist": "Miles Davis", "score": 0.91},
         {"mbid": _MB_C, "title": "Kind of Blue (Legacy Edition)", "artist": "Miles Davis", "score": 0.88}],
        "two_close_candidates", now=1_700_000_000.0,
    )
    generations.bump_data_version(db, "health")
    caps = build_capabilities(db, ServerFacts(listenbrainz_connected=True, graph_coverage="partial"))
    version = generations.data_versions(db)["health"]
    tag = etag_for("health", version, generations.current_generation(db))
    return {
        **_insight_fixtures(),
        **_knowledge_fixtures(),
        **_connections_graph_fixtures(),
        **_feedback_fixtures(),
        **_smart_playlist_fixtures(),
        **_taste_fixtures(),
        "artist_insights_recent.json": _artist_insights_fixture(),
        "capabilities_empty.json": {"request": "GET /api/capabilities", "response": empty_caps},
        "capabilities_populated.json": {"request": "GET /api/capabilities", "response": caps},
        "changes_from_start.json": {"request": "GET /api/changes", "response": build_changes(db, 0)},
        "changes_caught_up.json": {
            "request": f"GET /api/changes?since={caps['cursor']}",
            "response": build_changes(db, caps["cursor"]),
        },
        "changes_reset.json": {"request": "GET /api/changes?since=999", "response": build_changes(db, 999)},
        "changes_empty_store.json": {"request": "GET /api/changes", "response": empty_changes},
        "health.json": {
            "request": "GET /api/library-health",
            "response_headers": {"ETag": tag},
            "response": build_health_body(db, build_report(_albums())),
        },
        "unresolved.json": {"request": "GET /api/unresolved", "response": build_unresolved_body(db)},
    }
