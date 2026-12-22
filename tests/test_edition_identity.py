"""East E3 release, recording and work checks without live provider traffic."""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs
import wave

import httpx
import pytest

from app.services import edition_identity_refresh as refresh, recording_audio
from discovery.edition_identity import (
    Edition, Track, align, barcode_key, catalog_label, edition_score, recording_evidence, select_edition,
    select_recordings,
)
from discovery.search.index import song_entry
from integrations.musicbrainz.edition_identity import IdentityProvider, recording_works, release_edition
from intelligence.store import ensure_store, open_writer
from intelligence.store import edition_identity as store

_GOLD = json.loads((Path(__file__).parent / "fixtures/east_gold_v1.json").read_text())
_CATALOG = [release for release in _GOLD["releases"] if release["evidence"] == "catalog"]
_ARTIST = "Khaled"
_BARCODE = "724384830024"
_ISRC = "FRZ123456789"


def _work_release(gold, *, date="1999", first_date="1992"):
    """A minimal wire payload using the reference's catalog IDs."""
    tracks = {}
    for item in gold["recordings"]:
        position = item["position"].split(".")
        disc, number = (1, position[-1]) if len(position) == 1 else position
        work = item.get("work_mbid")
        relations = [] if not work else [{"type": "performance", "work": {
            "id": work, "title": "Didi", "iswcs": ["T-123.456.789-1"], "relations": [
                {"type": role, "artist": {"name": name}}
                for role, name in (("composer", "Composer"), ("lyricist", "Lyricist"), ("poet", "Poet"),
                                   ("publisher", "Publisher"))
            ],
        }}]
        duration = item.get("duration_seconds", 100) * 1000
        tracks.setdefault(int(disc), []).append({
            "position": int(number) if number.isdecimal() else ord(number) - ord("A") + 1,
            "title": item["title"], "length": duration,
            "recording": {"id": item["mbid"], "length": duration, "artist-credit": [{"name": _ARTIST}],
                          "relations": relations, "isrcs": [_ISRC]},
        })
    return {
        "id": gold["mbid"], "title": gold["title"], "artist-credit": [{"name": _ARTIST}],
        "barcode": _BARCODE, "date": date, "release-group": {"id": gold["mbid"], "first-release-date": first_date},
        "label-info": [{"catalog-number": "N° 42", "label": {"name": "Label"}}],
        "media": [{"position": disc, "format": "CD", "tracks": rows} for disc, rows in tracks.items()],
    }


@pytest.mark.parametrize("gold", _CATALOG, ids=lambda row: row["title"])
def test_gold_catalog_confirmed_with_identifier_ambiguous_with_tracklist_only(gold):
    candidate = release_edition(_work_release(gold))
    local = replace(candidate, mbid=None, catalog_labels=frozenset())
    expected = gold["mbid"]
    assert select_edition({expected: edition_score(local, candidate)}) == expected
    local = replace(local, barcode="")
    assert select_edition({expected: edition_score(local, candidate)}) is None


def test_provisional_gold_mbid_requires_artist_and_album_corroboration():
    for item in _GOLD["releases"]:
        if item["evidence"] != "snapshot_tag":
            continue
        local = Edition(item["title"], item["artists"][0], (), mbid=item["mbid"])
        assert edition_score(local, replace(local, artist="Unrelated artist")) is None


def test_weighted_edition_runner_up_and_vetoes():
    track = Track(1, 1, "Title", 30_000)
    label = frozenset({catalog_label("N° 42", "Label")})
    local = Edition("Album", _ARTIST, (track,), barcode=barcode_key(_BARCODE), catalog_labels=label)
    barcode = replace(local, catalog_labels=frozenset(), tracks=())
    catalog_and_layout = replace(local, barcode="")
    scored = {"barcode": edition_score(local, barcode), "catalog": edition_score(local, catalog_and_layout)}
    assert select_edition(scored) == "barcode"
    assert select_edition({**scored, "same_evidence": scored["barcode"]}) is None
    assert edition_score(local, replace(barcode, barcode=barcode_key("0123456789012"))) is None
    assert edition_score(local, replace(barcode, artist="Another artist")) is None
    assert edition_score(local, replace(barcode, catalog_labels=frozenset({("x1", "other")}))) is None


def test_recording_needs_score_duration_position_and_artist():
    owned = Track(1, 1, "Title", 185_000, artist=_ARTIST)
    match = replace(owned, recording="recording")
    local = Edition("Album", _ARTIST, (owned,))
    for candidate, score in (
        (match, 0.949), (replace(match, artist="Wrong"), 1), (replace(match, duration_ms=187_001), 1),
        (replace(match, disc=2), 1), (replace(match, title="Other performance"), 1),
    ):
        edition = replace(local, tracks=(candidate,))
        assert not select_recordings(local, {"edition": edition}, {(1, 1): {"recording": score}}, "edition")
    edition = replace(local, tracks=(match,))
    decisions = select_recordings(local, {"edition": edition}, {(1, 1): {"recording": 0.95}}, "edition")
    assert decisions == {(1, 1): ("recording", "acoustid", "edition")}


def test_whole_release_preferred_and_conflicts_abstain():
    tracks = (Track(1, 1, "First", 40_000, artist=_ARTIST), Track(1, 2, "Second", 40_000, artist=_ARTIST))
    local = Edition("Album", _ARTIST, tracks)
    a = replace(local, tracks=(replace(tracks[0], recording="a"), replace(tracks[1], recording="b")))
    b = replace(local, tracks=(replace(tracks[0], recording="c"), replace(tracks[1], recording="d")))
    hits = {(1, 1): {"a": 1, "c": 1}, (1, 2): {"b": 1}}
    assert {slot: row[0] for slot, row in select_recordings(local, {"a": a, "b": b}, hits, None).items()} == {
        (1, 1): "a", (1, 2): "b",
    }
    hits[(1, 2)]["d"] = 1
    assert not select_recordings(local, {"a": a, "b": b}, hits, None)
    assert not select_recordings(local, {"b": b}, {(1, 1): {"c": 1}}, None)


def test_gold_long_recording_cannot_match_split_lp_or_opening_only():
    long_id, split_id = _GOLD["controls"]["long_track_split_lp"]
    rows = {release["mbid"]: _work_release(release) for release in _CATALOG}
    long, split = release_edition(rows[long_id]), release_edition(rows[split_id])
    assert long.tracks[0].duration_ms == 3_537_000
    assert not align(long.tracks, split.tracks)
    local = replace(long.tracks[0], recording=None, isrcs=frozenset())
    assert recording_evidence(local, long.tracks[0], {long.tracks[0].recording: 1}) is None
    local = replace(local, isrcs=frozenset({_ISRC}))
    assert recording_evidence(local, long.tracks[0], {long.tracks[0].recording: 1}) == "acoustid_isrc"
    assert recording_evidence(local, long.tracks[0], {"unrelated": 1}) is None


def _write_audio(path):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 8000)


def test_audio_is_opened_read_only_and_rejects_path_escape(tmp_path, monkeypatch):
    library = tmp_path / "music"
    library.mkdir()
    path = library / "track.wav"
    _write_audio(path)
    original = path.read_bytes()
    outside = tmp_path / "outside.wav"
    _write_audio(outside)
    (library / "out.wav").symlink_to(outside)
    (library / "up").symlink_to(tmp_path, target_is_directory=True)
    for name in ("../outside.wav", outside, "out.wav", "up/outside.wav"):
        with pytest.raises((OSError, ValueError)):
            with recording_audio.open_audio(library, name):
                pytest.fail("opened an escaped path")
    basis, tags = recording_audio.inspect_audio(library, path.name)
    assert tags["duration_ms"] == 1000

    def run(args, **kwargs):
        assert args[:4] == ["fpcalc", "-length", "120", "-json"]
        fd, = kwargs["pass_fds"]
        assert os.read(fd, 4) == b"RIFF"
        with pytest.raises(OSError):
            os.write(fd, b"!")
        return SimpleNamespace(returncode=0, stdout='{"fingerprint": "fixture"}')

    monkeypatch.setattr(recording_audio.subprocess, "run", run)
    assert recording_audio.fingerprint(library, path.name, basis) == "fixture"
    assert path.read_bytes() == original


class _Lane:
    def __init__(self):
        self.calls = 0

    def acquire(self):
        self.calls += 1
        return True

    def penalize_response(self, response):
        assert response.status_code < 500


def test_provider_paces_lookup_and_uses_post_for_fingerprint():
    lanes = {name: _Lane() for name in ("mb", "acoustid", "caa")}
    sample = _work_release(_CATALOG[0])

    def reply(request):
        if request.url.host == "api.acoustid.org":
            assert request.method == "POST"
            assert "fingerprint" not in request.url.params
            assert parse_qs(request.content.decode())["duration"] == ["3537"]
            return httpx.Response(200, json={"status": "ok", "results": [
                {"score": 0.99, "recordings": [{"id": sample["id"]}]},
            ]})
        if request.url.host == "coverartarchive.org":
            return httpx.Response(200, json={"images": [{"front": True, "approved": True, "id": "123"}]})
        assert "recording-level-rels" in request.url.params["inc"]
        assert "work-level-rels" in request.url.params["inc"]
        return httpx.Response(200, json=sample)

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        provider = IdentityProvider(client, "fixture", Event(), lanes=lanes)
        assert provider.releases(release_edition(sample)) == [sample]
        assert provider.fingerprint_matches("fingerprint", 3537) == {sample["id"]: 0.99}
        assert provider.sleeve(sample["id"])["value"].endswith("/123-500.jpg")
    assert [lane.calls for lane in lanes.values()] == [1, 1, 1]


def test_confirmation_alone_or_a_truncated_medium_cannot_prove_completeness():
    row = _work_release(_CATALOG[0])
    edition = release_edition(row)
    rows = {edition.mbid: row}
    for local in (replace(edition, tracks=edition.tracks[:-1]), edition):
        scored = {edition.mbid: edition_score(local, edition)}
        winner = select_edition(scored)
        assert winner == edition.mbid
        if local is edition:
            medium = row["media"][0]
            medium["track-count"] = len(medium["tracks"]) + 1
        assert not refresh._complete(winner, scored, rows)


def test_owned_album_prefers_container_duration_ms_over_truncated_seconds(tmp_path, monkeypatch):
    row = _work_release(_CATALOG[0])
    disc, = row["media"]
    track, = disc["tracks"]
    mb_ms = 184_200
    track["length"] = mb_ms
    edition = release_edition(row)
    raw = {"id": "s1", "path": "a.flac", "discNumber": disc["position"], "track": track["position"],
           "title": track["title"], "duration": 182, "musicBrainzId": track["recording"]["id"], "artist": _ARTIST}
    album = {"id": "alb1", "album": row["title"], "artist": _ARTIST, "artist_id": "a", "release_mbid": row["id"]}
    monkeypatch.setattr(recording_audio, "inspect_audio", lambda *_: ((1,), {"duration_ms": 182_900}))
    owned_exact, _ = refresh._owned_album(album, [raw], {}, tmp_path)
    assert owned_exact.tracks[0].duration_ms == 182_900
    assert edition_score(owned_exact, edition)["tracklist_durations"] == 40
    monkeypatch.setattr(recording_audio, "inspect_audio", lambda *_: ((), {}))
    owned_fallback, _ = refresh._owned_album(album, [raw], {}, tmp_path)
    assert owned_fallback.tracks[0].duration_ms == 182_000
    assert "tracklist_durations" not in edition_score(owned_fallback, edition)


def test_refresh_once_backfills_legacy_confirmed_rows_without_looping_on_defers(tmp_path, monkeypatch):
    row = _work_release(_CATALOG[0])
    disc, = row["media"]
    track, = disc["tracks"]
    album = {"id": "alb-legacy", "album": row["title"], "artist": _ARTIST, "artist_id": "a",
             "release_mbid": row["id"], "song_count": 1}
    deferred = {"id": "alb-deferred", "album": "Other", "artist": _ARTIST, "artist_id": "a",
                "release_mbid": None, "song_count": 1}
    backing_off = {"id": "alb-backoff", "album": "Backoff", "artist": _ARTIST, "artist_id": "a",
                   "release_mbid": row["id"], "song_count": 1}
    navidrome = {"id": album["id"], "song": [
        {"id": "s1", "artist": _ARTIST, "title": track["title"], "track": track["position"],
         "discNumber": disc["position"], "duration": track["length"] // 1000,
         "musicBrainzId": track["recording"]["id"]},
    ]}
    db_path = tmp_path / "knowledge.db"
    ensure_store(db_path)
    with closing(open_writer(db_path)) as db:
        store.save_album(db, (0, album["id"]), store.album_basis(album),
                         (1000, 1000 + refresh._REFRESH), {"status": "confirmed", "release_mbid": row["id"], "fields": {}}, {})
        store.defer(db, (0, deferred["id"]), store.album_basis(deferred), 1000, 1000 + refresh._RETRY)
        store.save_album(db, (0, backing_off["id"]), store.album_basis(backing_off),
                         (1000, 1000 + refresh._RETRY), {"status": "confirmed", "release_mbid": row["id"], "fields": {}}, {})
    seen = []
    lib = SimpleNamespace(
        MUSIC_DIR=tmp_path, _discovery_settings_read=lambda: {},
        api_call=lambda method, id: (seen.append(id), {"album": navidrome})[1], items=list,
    )
    monkeypatch.setattr(refresh, "snapshot_lists", lambda *_: ([{"id": "a"}], [album, deferred, backing_off]))
    monkeypatch.setattr(IdentityProvider, "releases", lambda self, _album: [row])
    monkeypatch.setattr(IdentityProvider, "sleeve", lambda self, mbid: None)
    refresh.refresh_once(lib, db_path, Event(), now=lambda: 1060)
    assert seen == [album["id"]]
    songs = [song_entry({**navidrome["song"][0], "albumId": album["id"]})]
    loaded = store.load_album(db_path, 0, album, songs)
    assert loaded["status"] == "confirmed" and loaded["complete"] is True


def test_worker_persists_gold_live_and_studio_as_distinct_recordings_with_one_work(tmp_path, monkeypatch):
    expected = set(_GOLD["controls"]["same_work_live_studio"])
    rows = [_work_release(row) for row in _CATALOG if any(rec["mbid"] in expected for rec in row["recordings"])]
    snapshots, navidrome = [], {}
    for index, row in enumerate(rows):
        album_id = f"album-{index}"
        snapshots.append({"id": album_id, "album": row["title"], "artist": _ARTIST, "artist_id": "a",
                          "release_mbid": row["id"], "song_count": 1})
        disc, = row["media"]
        track, = disc["tracks"]
        navidrome[album_id] = {"id": album_id, "song": [
            {"id": f"song-{index}", "artist": _ARTIST, "title": track["title"], "track": track["position"],
             "discNumber": disc["position"], "duration": track["length"] // 1000,
             "musicBrainzId": track["recording"]["id"]},
        ]}
    lib = SimpleNamespace(
        MUSIC_DIR=tmp_path, _discovery_settings_read=lambda: {},
        api_call=lambda method, id: {"album": navidrome[id]}, items=list,
    )
    monkeypatch.setattr(refresh, "snapshot_lists", lambda *_: ([{"id": "a"}], snapshots))
    monkeypatch.setattr(IdentityProvider, "releases", lambda self, album: [row for row in rows if row["id"] == album.mbid])
    monkeypatch.setattr(IdentityProvider, "sleeve", lambda self, mbid: {"value": "sleeve", "source_url": mbid})
    db_path = tmp_path / "knowledge.db"
    ensure_store(db_path)
    for current in (1000, 1060):
        refresh.refresh_once(lib, db_path, Event(), now=lambda: current)
    songs = [song_entry({**song, "albumId": key}) for key, album in navidrome.items() for song in album["song"]]
    results = [store.load_album(db_path, 0, row, songs) for row in snapshots]
    assert all(row["complete"] and "track_basis" not in row for row in results)
    assert not store.load_album(db_path, 0, snapshots[0], [{**songs[0], "id": "replacement"}])["complete"]
    recordings = [next(iter(row["recordings"].values())) for row in results]
    assert {recording["recording_mbid"] for recording in recordings} == expected
    assert len({recording["works"][0]["mbid"] for recording in recordings}) == 1
    assert {row["role"] for row in recordings[0]["works"][0]["credits"]} == {"composer", "lyricist", "poet"}
    assert recordings[0]["works"][0]["iswcs"] == ["T-123.456.789-1"]
    for row in results:
        assert row["status"] == "confirmed"
        assert row["fields"]["original_release_date"]["value"] == "1992"
        assert row["fields"]["edition_date"]["value"] == "1999"
        assert "sleeve" in row["fields"]
    assert store.load_album(db_path, 1, snapshots[0]) is None
    with closing(open_writer(db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM music_work").fetchone()[0] == 1
        store.prune(db, 0, {})
        assert db.execute("SELECT COUNT(*) FROM music_work").fetchone()[0] == 0


def test_fingerprint_batch_resumes_and_reuses_file_evidence(tmp_path, monkeypatch):
    calls = []

    def calculate(root, name, basis):
        assert root == tmp_path
        calls.append(basis)
        return name

    monkeypatch.setattr(recording_audio, "fingerprint", calculate)
    provider = SimpleNamespace(key="fixture", stop=Event(), fingerprint_matches=lambda value, duration: {value: 0.97})
    track = Track(1, 1, "Title", 180_000, artist=_ARTIST)
    songs = {(1, n): refresh.OwnedSong(str(n), replace(track, position=n), str(n), (n,), 180_000)
             for n in range(1, 7)}
    candidates = {slot: [replace(song.track, recording=song.ident)] for slot, song in songs.items()}
    path = tmp_path / "knowledge.db"
    ensure_store(path)
    with closing(open_writer(path)) as db:
        batch = refresh.FingerprintBatch(db, (1, "album"), 1000, provider, tmp_path)
        results, pending = batch.collect(songs, candidates)
        assert pending and len(results) == 4
    with closing(open_writer(path)) as db:
        batch = refresh.FingerprintBatch(db, (1, "album"), 1060, provider, tmp_path)
        results, pending = batch.collect(songs, candidates)
        assert not pending and len(results) == 6
    assert calls == [(n,) for n in range(1, 7)]


def test_broad_release_results_are_never_scored_without_complete_narrow_search():
    sample = _work_release(_CATALOG[0])
    queries = []

    def reply(request):
        if "inc" in request.url.params:
            return httpx.Response(200, json=sample)
        query = request.url.params["query"]
        queries.append(query)
        count = 1 if "barcode:" in query else 12
        return httpx.Response(200, json={"count": count, "releases": [{"id": sample["id"]}]})

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        provider = IdentityProvider(client, "", Event(), lanes={"mb": _Lane()})
        local = replace(release_edition(sample), mbid=None, catalog_labels=frozenset())
        assert provider.releases(local) == [sample]
        assert len(queries) == 2
        assert f"barcode:{_BARCODE}" in queries[1]
        assert provider.releases(replace(local, barcode="")) == []
        assert len(queries) == 3


def test_instrumental_performance_omits_lyricist_without_affecting_vocal_recording(tmp_path):
    work_mbid = "11111111-1111-1111-1111-111111111111"
    rec_vocal = "22222222-2222-2222-2222-222222222222"
    rec_inst = "33333333-3333-3333-3333-333333333333"
    rel_mbid = "44444444-4444-4444-4444-444444444444"
    work_payload = {
        "id": work_mbid, "title": "God Bless the Child", "iswcs": ["T-070.067.619-0"],
        "relations": [
            {"type": "composer", "artist": {"name": "Arthur Herzog, Jr."}},
            {"type": "lyricist", "artist": {"name": "Billie Holiday"}},
            {"type": "poet", "artist": {"name": "Poet"}},
        ],
    }
    release = {
        "id": rel_mbid,
        "media": [{"tracks": [
            {"recording": {"id": rec_vocal, "relations": [
                {"type": "performance", "attributes": [], "work": work_payload},
            ]}},
            {"recording": {"id": rec_inst, "relations": [
                {"type": "performance", "attributes": ["cover", "instrumental"], "work": work_payload},
            ]}},
        ]}],
    }
    extracted = recording_works(release)
    assert extracted[rec_vocal][0]["instrumental"] is False
    assert extracted[rec_inst][0]["instrumental"] is True

    db_path = tmp_path / "knowledge.db"
    ensure_store(db_path)
    vocal_album = {"id": "album-vocal", "album": "Vocal", "artist": "Billie Holiday", "song_count": 1}
    inst_album = {"id": "album-inst", "album": "Instrumental", "artist": "Sonny Rollins", "song_count": 1}
    decision = {"status": "confirmed", "release_mbid": rel_mbid, "candidates": [], "fields": {}}
    with closing(open_writer(db_path)) as db:
        store.save_album(
            db, (0, "album-vocal"), store.album_basis(vocal_album), (1000, 2000), decision,
            {"song-vocal": (rec_vocal, "tagged_recording", rel_mbid, extracted[rec_vocal])},
        )
        store.save_album(
            db, (0, "album-inst"), store.album_basis(inst_album), (1000, 2000), decision,
            {"song-inst": (rec_inst, "tagged_recording", rel_mbid, extracted[rec_inst])},
        )
        assert db.execute("SELECT COUNT(*) FROM music_work").fetchone()[0] == 1

    vocal_loaded = store.load_album(db_path, 0, vocal_album)
    inst_loaded = store.load_album(db_path, 0, inst_album)
    assert [c["role"] for c in vocal_loaded["recordings"]["song-vocal"]["works"][0]["credits"]] == [
        "composer", "lyricist", "poet",
    ]
    assert [c["role"] for c in inst_loaded["recordings"]["song-inst"]["works"][0]["credits"]] == ["composer"]
    assert "instrumental" not in inst_loaded["recordings"]["song-inst"]["works"][0]


def test_refresh_once_handles_navidrome_missing_tracks_without_retrying_forever(tmp_path, monkeypatch):
    partial_album = {"id": "alb-partial", "album": "Greatest Hits", "artist": _ARTIST, "artist_id": "a",
                     "release_mbid": None, "song_count": 16}
    empty_album = {"id": "alb-empty", "album": "Empty Album", "artist": _ARTIST, "artist_id": "a",
                   "release_mbid": None, "song_count": 5}
    changed_album = {"id": "alb-changed", "album": "Changed Album", "artist": _ARTIST, "artist_id": "a",
                     "release_mbid": None, "song_count": 5}
    responses = {
        "alb-partial": {"id": "alb-partial", "songCount": 16, "song": [
            {"id": "s1", "artist": _ARTIST, "title": "Only Surviving Track", "track": 13, "discNumber": 1, "duration": 200},
        ]},
        "alb-empty": {"id": "alb-empty", "songCount": 5, "song": []},
        "alb-changed": {"id": "alb-changed", "songCount": 4, "song": [
            {"id": "s2", "artist": _ARTIST, "title": "Track", "track": 1, "discNumber": 1, "duration": 200},
        ]},
    }
    lib = SimpleNamespace(
        MUSIC_DIR=tmp_path, _discovery_settings_read=lambda: {},
        api_call=lambda method, id: {"album": responses[id]}, items=list,
    )
    monkeypatch.setattr(refresh, "snapshot_lists", lambda *_: ([{"id": "a"}], [partial_album, empty_album, changed_album]))
    monkeypatch.setattr(IdentityProvider, "releases", lambda self, _album: [])
    db_path = tmp_path / "knowledge.db"
    ensure_store(db_path)
    for current in (1000, 1060, 1120):
        refresh.refresh_once(lib, db_path, Event(), now=lambda: current)
    with closing(open_writer(db_path)) as db:
        schedule = store.schedule(db, 0)
    assert schedule["alb-partial"]["retry_at"] == 1000 + refresh._REFRESH
    assert schedule["alb-empty"]["retry_at"] == 1060 + refresh._REFRESH
    assert schedule["alb-changed"]["retry_at"] == 1120 + refresh._RETRY
