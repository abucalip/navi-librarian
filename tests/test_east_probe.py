"""Focused tests for the offline East measurement and its fixture."""

from contextlib import closing
import copy
import json
import sqlite3

import httpx
import pytest

from scripts import east_probe


def test_gold_set_validates_and_rejects_collapsing_performances():
    """A repeated recording cannot stand in for a live and studio pair."""
    gold = east_probe.read_json(east_probe.GOLD)
    east_probe.validate(gold)
    assert 35 <= len(gold["artists"]) <= 45
    assert 45 <= len(gold["releases"]) <= 55
    broken = copy.deepcopy(gold)
    pair = broken["controls"]["same_work_live_studio"]
    pair[1] = pair[0]
    with pytest.raises(ValueError, match="share a work"):
        east_probe.validate(broken)


def test_snapshot_probes_unchanged_routes(tmp_path):
    """Exercise library paging, owned search, split identities and aggregate timing."""
    store = tmp_path / "discovery.sqlite"
    gold = east_probe.read_json(east_probe.GOLD)
    sample = next(row for row in gold["artists"] if row["key"] == "mulatu-astatke")
    artists = [{"id": f"artist-{i}", "name": name} for i, name in enumerate(sample["queries"][:2])]
    artists += [{"id": str(i), "name": f"Filler {i:03d}"} for i in range(201)]
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("CREATE TABLE discovery_lists (name TEXT, payload_json TEXT, generated_at REAL)")
        db.execute("INSERT INTO discovery_lists VALUES (?, ?, 12345)", (
            "library_snapshot:navidrome0", json.dumps({"artists": artists, "albums": []}),
        ))
        db.executemany("INSERT INTO discovery_lists VALUES (?, ?, 12345)", (
            (f"identity:navidrome0:artist:{artist['id']}", json.dumps({"mbid": sample["mbid"]}))
            for artist in artists[:2]
        ))
    before = store.read_bytes()
    with east_probe.open_snapshot(store) as client:
        report = east_probe.probe(client, gold, 1, snapshot=True)
    assert report["inventory_artists"] == 203
    assert report["artist_latency_ms"]["samples"] == report["unique_artist_queries"]
    assert report["fragmentation"][sample["key"]]["matching_mbid_ids"] == ["artist-0", "artist-1"]
    assert report["recall_at_1"]["catalog"]["hits"] >= 3  # ICU can change the transliteration fallback
    assert report["recording_tags_measured"] is False
    assert store.read_bytes() == before


def test_owned_search_rejects_partial_sse():
    """An unavailable index is different from no search hits."""
    def partial(request):
        assert request.method == "GET"
        assert request.url.params["scope"] == "owned"
        return httpx.Response(200, text='event: done\r\ndata: {"partial": true}\r\n\r\n')

    with httpx.Client(base_url="https://test.invalid", transport=httpx.MockTransport(partial)) as client:
        with pytest.raises(ValueError, match="Incomplete"):
            east_probe.owned_search(client, "أم كلثوم", "artist")


def test_provider_coverage_separates_empty_timeout_and_unmeasured():
    """Only terminal source events count as requests."""
    def stream(state, count):
        body = 'event: source\r\ndata: {"source": "musicbrainz", "state": "pending"}\r\n\r\n'
        event = {"source": "musicbrainz", "state": state, "count": count}
        return east_probe.events(f"{body}event: source\r\ndata: {json.dumps(event)}\r\n\r\n")

    counts = east_probe.provider_coverage([stream("done", 2), stream("done", 0), stream("timeout", 0)])
    assert counts["musicbrainz"] == {
        "measured": True, "requests": 3, "covered": 1, "timeouts": 1, "state_done": 2,
        "state_timeout": 1,
    }
    assert counts["discogs"]["timeouts"] is None


def test_subsonic_song_keeps_recording_mbid_separate():
    """Navidrome song IDs are not MusicBrainz recording IDs."""
    def song(request):
        assert request.url.path == "/rest/getSong.view"
        assert request.url.params["id"] == "local-file"
        assert request.method == "GET"
        return httpx.Response(200, json={
            "subsonic-response": {"status": "ok", "song": {"musicBrainzId": "recording-tag"}},
        })

    with httpx.Client(base_url="https://test.invalid", transport=httpx.MockTransport(song)) as client:
        assert east_probe.subsonic_song(client, "local-file") == "recording-tag"
