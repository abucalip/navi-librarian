"""Focused tests for artist influence features across store, pages, insights, pick_why, paths, and radio."""
from __future__ import annotations

from discovery.artist_radio import MODES, build_queue, radio_artists
from discovery.pick_why import build_pick_why
from discovery.search.artist_page import artist_page
from discovery.search.index import IndexView, OwnedData
from intelligence.graph.paths import PATH_KINDS, build_path
from intelligence.insights.missing_roots import MissingRootsConfig, find_missing_roots
from intelligence.knowledge.influences import (
    artist_influences,
    find_influence_link,
    lineage_artist_records,
    read_artist_influences,
)
from intelligence.store import migrate, open_writer
from intelligence.store import repositories as repo

MBID_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
MBID_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
MBID_C = "cccccccc-cccc-cccc-cccc-cccccccccccc"
MBID_D = "dddddddd-dddd-dddd-dddd-dddddddddddd"


def _seed_store(tmp_path):
    store_path = tmp_path / "intelligence.sqlite3"
    db = open_writer(store_path)
    migrate(db)
    a, _ = repo.upsert_entity(db, "artist", "Radiohead", mbid=MBID_A, owned=1)
    b, _ = repo.upsert_entity(db, "artist", "Talking Heads", mbid=MBID_B, owned=0)
    c, _ = repo.upsert_entity(db, "artist", "LCD Soundsystem", mbid=MBID_C, owned=1)
    d, _ = repo.upsert_entity(db, "artist", "Alt-J", mbid=MBID_D, owned=1)

    # Radiohead & LCD Soundsystem influenced by Talking Heads (unowned root)
    repo.add_edge(
        db, a, b, "influenced by",
        source="wikidata", evidence_class="source_explicit", match_quality="exact_mbid",
        source_url="https://www.wikidata.org/wiki/Q44190#P737",
    )
    repo.add_edge(
        db, c, b, "influenced by",
        source="wikidata", evidence_class="source_explicit", match_quality="exact_mbid",
        source_url="https://www.wikidata.org/wiki/Q1048327#P737",
    )
    # Alt-J influenced by Radiohead
    repo.add_edge(
        db, d, a, "influenced by",
        source="wikidata", evidence_class="source_explicit", match_quality="exact_mbid",
        source_url="https://www.wikidata.org/wiki/Q12345#P737",
    )
    # Inferred edge should be ignored everywhere
    repo.add_edge(
        db, a, c, "influenced by",
        source="wikidata", evidence_class="inferred", match_quality="exact_mbid",
    )
    db.commit()
    return store_path, db, {"a": a, "b": b, "c": c, "d": d}


def test_artist_influences_and_links(tmp_path):
    store_path, db, _ = _seed_store(tmp_path)
    try:
        data = artist_influences(db, MBID_A)
        assert data is not None
        assert [i["name"] for i in data["influenced_by"]] == ["Talking Heads"]
        assert [i["name"] for i in data["influenced"]] == ["Alt-J"]
        assert data["influenced_by"][0]["owned"] is False
        assert data["influenced"][0]["owned"] is True

        link = find_influence_link(db, MBID_B)
        assert link is not None
        assert link["direction"] == "influenced"
        assert link["artists"] == ["LCD Soundsystem", "Radiohead"]

        records = lineage_artist_records(db, MBID_A)
        assert [r["name"] for r in records] == ["Talking Heads", "Alt-J"]
    finally:
        db.close()

    read_data = read_artist_influences(store_path, MBID_A)
    assert read_data is not None
    assert [i["name"] for i in read_data["influenced_by"]] == ["Talking Heads"]


def test_artist_page_includes_influences_section(tmp_path):
    store_path, db, _ = _seed_store(tmp_path)
    db.close()
    owned = OwnedData(
        artists=({"id": "ar-1", "name": "Radiohead", "key": "radiohead", "mbid": MBID_A, "album_count": 1, "plays": 10},),
        albums=(),
        songs=(),
        built_at=0.0,
        generation=1,
    )
    view = IndexView(state="fresh", reason=None, data=owned)
    page = artist_page(
        view, "radiohead", "ar-1",
        influences=lambda m: read_artist_influences(store_path, m),
    )
    assert page.status == "ok"
    assert "influences" in page.sections
    sec = page.sections["influences"]
    assert sec["available"] is True
    assert [i["name"] for i in sec["influenced_by"]] == ["Talking Heads"]
    assert [i["name"] for i in sec["influenced"]] == ["Alt-J"]


def test_missing_roots_insight(tmp_path):
    _, db, _ = _seed_store(tmp_path)
    try:
        cards = find_missing_roots(db, config=MissingRootsConfig(min_influenced_owned=2))
        assert len(cards) == 1
        card = cards[0]
        assert card["name"] == "Talking Heads"
        assert card["count"] == 2
        assert card["summary"] == "Influenced 2 artists in your library"
        assert [a["name"] for a in card["influenced_owned"]] == ["LCD Soundsystem", "Radiohead"]

        suppressed = find_missing_roots(db, dismissed=[card["key"]])
        assert suppressed == []
    finally:
        db.close()


def test_pick_why_influence_reasons():
    why_by = build_pick_why({"influenced_by": ["Kate Bush", "Brian Eno"], "similar_to": ["Other"]})
    assert why_by is not None
    assert why_by["kind"] == "influence"
    assert why_by["sentence"] == "Influenced by Kate Bush and Brian Eno"
    assert [c["label"] for c in why_by["chips"]] == ["Kate Bush", "Brian Eno"]

    why_desc = build_pick_why({"influenced": ["Radiohead"]})
    assert why_desc is not None
    assert why_desc["kind"] == "influence"
    assert why_desc["sentence"] == "Influenced Radiohead"

    why_because = build_pick_why({"because": {"kind": "influenced_by", "names": ["Talking Heads"]}})
    assert why_because is not None
    assert why_because["kind"] == "influence"
    assert why_because["sentence"] == "Influenced by Talking Heads"


def test_influence_graph_path(tmp_path):
    _, db, ids = _seed_store(tmp_path)
    try:
        assert "influence_path" in PATH_KINDS
        result = build_path(db, ids["a"], "influence_path")
        assert result["status"] == "ok"
        stops = {s["entity"]["canonical_name"]: s["reasons"][0]["code"] for s in result["stops"]}
        assert stops == {"Talking Heads": "influenced_by", "Alt-J": "influenced"}
    finally:
        db.close()


def test_lineage_artist_radio_mode(tmp_path):
    _, db, _ = _seed_store(tmp_path)
    try:
        records = lineage_artist_records(db, MBID_A)
    finally:
        db.close()
    assert "lineage" in MODES
    owned = OwnedData(
        artists=(
            {"id": "ar-a", "name": "Radiohead", "key": "radiohead", "mbid": MBID_A, "album_count": 1, "plays": 20},
            {"id": "ar-d", "name": "Alt-J", "key": "alt-j", "mbid": MBID_D, "album_count": 1, "plays": 5},
        ),
        albums=(),
        songs=(
            {"id": "s-1", "artist_id": "ar-a", "artist": "Radiohead", "name": "Creep", "plays": 10},
            {"id": "s-2", "artist_id": "ar-d", "artist": "Alt-J", "name": "Breezeblocks", "plays": 5},
        ),
        built_at=0.0,
        generation=1,
    )
    selected = radio_artists(owned, MBID_A, records)
    assert [a["name"] for a in selected] == ["Radiohead", "Alt-J"]
    queue = build_queue(owned, selected, {}, familiarity="lineage", count=10)
    assert {t["song_id"] for t in queue} == {"s-1", "s-2"}
