"""East E2 identity, provider parsing, offline routes and worker coverage."""

from contextlib import closing
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from app.api import library, metadata, search
from app.library_resync import install_crosswalk_hook
from app.services import artist_crosswalk_refresh as refresh
from acquisition import import_hooks
from discovery.search.artist_identity import ArtistIdentities
from discovery.search.index import IndexView, build_owned_data
from discovery.search.normalize import normalize_key
from discovery.search.query import search_owned
from integrations.artist_crosswalk import ArtistCrosswalk, wikidata_artist
from intelligence.store import open_store
from intelligence.store.artist_crosswalk import (
    CachePart, change_anchor, change_decision, load_crosswalk, pending_refresh, read_parts, write_part,
)

ARTIST = "10000000-0000-0000-0000-000000000001"
OTHER = "10000000-0000-0000-0000-000000000002"
RELEASE = "20000000-0000-0000-0000-000000000001"
PORTRAIT = {"url": "https://commons.wikimedia.org/wiki/Special:FilePath/P.jpg",
            "source_url": "https://commons.wikimedia.org/wiki/File:P.jpg"}
ARTISTS = [{"id": "a", "name": "Félix Nadar", "mbid": ARTIST},
           {"id": "b", "name": "فيليكس نادار"},
           {"id": "c", "name": "Nadar Ensemble", "mbid": OTHER}]
ALBUMS = [{"id": "one", "artist_id": "a", "artist": "Félix Nadar", "album": "One"},
          {"id": "two", "artist_id": "b", "artist": "فيليكس نادار", "album": "Deux", "release_mbid": RELEASE}]


def connection(path):
    return closing(open_store(path))


def part(basis, data):
    return CachePart(basis, data, 1, 10)


def claim(value):
    return {"mainsnak": {"datavalue": {"value": value}}}


def fixture_store(path):
    with connection(path) as db:
        write_part(db, 1, "b", f"release:{RELEASE}", part(RELEASE, {
            "release_id": RELEASE, "credits": [{"id": ARTIST, "name": "فيليكس نادار"}],
            "neighbors": [{"source": "musicbrainz", "kind": "label", "id": "lbl", "name": "Label", "role": "label"}],
        }))
        write_part(db, 1, "a", "qid", part(ARTIST + "|", {"qid": ["Q1"]}))
        write_part(db, 1, "a", "wikidata", part("Q1", {"ids": {"qid": ["Q1"]}, "portrait": PORTRAIT}))
        write_part(db, 1, "a", "bio:fr", part("Q1", {"bio": "Un texte en français.", "url": "https://fr.wikipedia.org"}))


def build(path, *, artists=ARTISTS, identities=None, albums=ALBUMS):
    return build_owned_data(
        generation=1, built_at=1, artists=artists, albums=albums, songs=[], identities=identities,
        load_crosswalk=lambda generation: load_crosswalk(path, generation),
    )


def evidence(ids, *, era=None, kind=None, neighbors=()):
    return {"ids": ids, "era": era or {}, "type": kind, "neighbors": neighbors}


@pytest.mark.parametrize("veto", [
    {"left": evidence({"qid": ["Q1"]}), "right": evidence({"qid": ["Q2"]})},
    {"left": evidence({"isni": ["0000000111111111"]}), "right": evidence({"isni": ["0000000222222222"]})},
    {"left": evidence({"viaf": ["123"]}), "right": evidence({"viaf": ["345"]})},
    {"left": evidence({"qid": ["Q1", "Q2"]}), "right": evidence({})},
    {"left": evidence({}, era={"end": "1903-02"}), "right": evidence({}, era={"begin": "1941"})},
    {"left": evidence({}, kind="Person"), "right": evidence({}, kind="Group")},
    {"left": evidence({}, neighbors=[{"source": "musicbrainz", "kind": "artist", "id": ARTIST, "role": "member of"}]),
     "right": evidence({})},
])
def test_veto_over_shared_id_and_explicit_owner_correction(veto):
    for item in veto.values():
        item["ids"]["mbid"] = [ARTIST]
    assert ArtistIdentities.resolve(veto, []).canonical == {"left": "left", "right": "right"}
    assert ArtistIdentities.resolve(veto, [("left", "right", "same", "right")]).groups == {
        "right": ("left", "right"),
    }


def test_tombstone_prevents_transitive_joins():
    matches = {key: evidence({"mbid": [ARTIST]}) for key in ("a", "b", "c")}
    decisions = [("a", "c", "different", None), ("b", "c", "same", "c")]
    graph = ArtistIdentities.resolve(matches, decisions)
    assert graph.canonical == {"a": "a", "b": "c", "c": "c"}


def test_provisional_discogs_anchor_and_fuzzy_mbid_are_distinct(tmp_path):
    path = tmp_path / "store.sqlite3"
    artists = [{"id": "a", "name": "First"}, {"id": "b", "name": "Second"}]
    with connection(path) as db:
        for ident in ("a", "b"):
            change_anchor(db, 1, ident, "42")
    assert build(path, artists=artists, albums=[]).artist_identities.groups == {"a": ("a", "b")}
    with connection(path) as db:
        change_anchor(db, 1, "a", None)
        change_anchor(db, 1, "b", None)
    identities = {f"artist:{ident}": {"mbid": ARTIST, "source": "musicbrainz"} for ident in ("a", "b")}
    assert len(build(path, artists=artists, albums=[], identities=identities).artists) == 2


def test_offline_json_sse_search_redirect_and_undo(tmp_path, monkeypatch):
    path = tmp_path / search.STORE_FILE
    fixture_store(path)
    librarian = SimpleNamespace(DATA_DIR=tmp_path)
    app = FastAPI()
    for adapter in (search, library, metadata):
        app.include_router(adapter.router)
    app.dependency_overrides[search.get_librarian] = lambda: librarian
    app.dependency_overrides[metadata._get_artist_photo_store] = lambda: None
    changed = []

    def fresh_view(_):
        return IndexView("fresh", build(path), None)

    def fail_network(_):
        pytest.fail("An offline artist request created a provider network")

    monkeypatch.setattr(search, "owned_view", fresh_view)
    monkeypatch.setattr(library, "owned_view", fresh_view)
    monkeypatch.setattr(search, "artist_network_for", fail_network)
    monkeypatch.setattr(library, "owned_index_for", lambda _: SimpleNamespace(refresh=changed.append))
    client = TestClient(app)

    results = search_owned(fresh_view(None).data, normalize_key(ARTISTS[1]["name"]), ("artist",))
    assert [artist["id"] for artist in results["artist"]] == ["a"]
    assert client.get("/api/library/artists", params={"q": ARTISTS[1]["name"]}).json()["total"] == 1
    old = "/api/artists/" + normalize_key(ARTISTS[1]["name"])
    params = {"id": "b", "offline": True, "lang": "fr"}
    response = client.get(old, params=params)
    assert response.status_code == 200
    sections = response.json()["sections"]
    artist = sections["artist"]["artist"]
    assert artist["id"] == artist["canonical_id"] == "a"
    assert artist["navidrome_ids"] == ["a", "b"]
    assert artist["library_entries"] == [{"id": item["id"], "name": item["name"]} for item in ARTISTS[:2]]
    assert sections["bio"]["bio"]["text"] == "Un texte en français."
    assert artist["portrait"] == PORTRAIT
    assert any(row["credited_release_id"] == RELEASE for row in artist["credited_spellings"])
    assert {row["id"] for row in sections["owned_albums"]["items"]} == {"one", "two"}
    stream = client.get(old, params=params, headers={"Accept": "text/event-stream"})
    assert "Un texte en français." in stream.text
    image = client.get("/api/artist-image", params={"name": ARTISTS[1]["name"]})
    # Uncached Wikimedia Special:FilePath URLs 403 on clients; only server-cached portraits are returned.
    assert image.json()["artwork_url"] is None

    redirect = client.get(old, params={**params, "redirect": True}, follow_redirects=False)
    assert redirect.status_code == 301
    assert redirect.headers["cache-control"] == "no-store"
    assert client.get(redirect.headers["location"]).json()["sections"] == sections
    decision = "/api/library/artists/a/identity/b"
    assert client.put(decision, json={"action": "different"}).status_code == 200
    split = client.get(old, params=params).json()["sections"]
    assert split["artist"]["artist"]["id"] == "b"
    assert [row["id"] for row in split["owned_albums"]["items"]] == ["two"]
    assert client.put(decision, json={"action": "same", "canonical_id": "b"}).status_code == 200
    assert client.get(old, params=params).json()["sections"]["artist"]["artist"]["navidrome_ids"] == ["a", "b"]
    assert client.put(decision, json={"action": "automatic"}).status_code == 200
    assert client.get(old, params=params).json()["sections"]["artist"]["artist"]["id"] == "a"
    assert changed == [1, 1, 1]


def test_owner_correction_removes_stale_evidence_and_survives_knowledge_rebuild(tmp_path):
    path = tmp_path / "store.sqlite3"
    fixture_store(path)
    identities = {"artist:a": {"mbid": None, "source": "manual"}}
    view = build(path, identities=identities)
    assert view.artist_identities.evidence["a"]["portrait"] is None
    assert len(view.artists) == 3
    with connection(path) as db:
        change_decision(db, 1, "a", "b", "different")
        db.execute("DELETE FROM artist_crosswalk_cache")
        db.commit()
    assert load_crosswalk(path, 1)[2] == [("a", "b", "different", None)]
    assert load_crosswalk(path, 2)[2] == []


def test_crosswalk_provider_shapes_and_batch_limits():
    def send(request):
        calls.append(request)
        if request.url.host == "query.wikidata.org":
            return httpx.Response(200, json={"results": {"bindings": [
                {"id": {"value": ARTIST}, "item": {"value": "https://www.wikidata.org/entity/Q1"}},
            ]}})
        if request.url.host == "www.wikidata.org":
            return httpx.Response(200, json={"entities": {"Q1": {
                "claims": {"P434": [claim(ARTIST)], "P1953": [claim("42")], "P18": [claim("P.jpg")],
                           "P463": [claim({"id": "Q2"})], "P214": [claim("17")]},
                "sitelinks": {"frwiki": {"title": "Nom d’artiste"}},
            }}})
        if request.url.host == "viaf.org":
            return httpx.Response(200, json={"ns1:VIAFCluster": {
                "ns1:viafID": 17, "ns1:mainHeadings": {"ns1:data": [
                    {"ns1:text": "اسم", "ns1:sources": {"ns1:s": ["EGAXA", "BNF", "LC"]}},
                ]},
            }})
        if request.url.host == "api.discogs.com":
            return httpx.Response(200, json={"id": 101, "artists": [{"id": 42, "anv": "Nom édité"},
                                                                 {"id": 99, "anv": "Someone else"}]})
        return httpx.Response(200, json={"wikibase_item": "Q1", "extract": "Biographie"})

    calls = []
    with httpx.Client(transport=httpx.MockTransport(send)) as http:
        client = ArtistCrosswalk(http, lane=SimpleNamespace(), limiter=SimpleNamespace(admit=lambda *_: True))
        result = client.qids([ARTIST, *[f"10000000-0000-0000-0000-{i:012d}" for i in range(2, 53)]], ["42"])
        assert result["mbid", ARTIST] == ["Q1"]
        assert len(calls) == 3
        entities = client.entities(f"Q{i}" for i in range(1, 52))
        assert [len(request.url.params["ids"].split("|")) for request in calls[3:]] == [50, 1]
        wd = wikidata_artist(entities["Q1"], "Q1")
        assert wd["ids"]["discogs"] == ["42"] and wd["neighbors"][0]["id"] == "Q2"
        assert wd["portrait"] == PORTRAIT
        assert client.biography("fr", wd["titles"]["fr"], "Q1")["bio"] == "Biographie"
        assert client.biography("fr", wd["titles"]["fr"], "Q2") == {}
        assert {row["source"] for row in client.viaf("17")["spellings"]} == {"viaf:EGAXA", "viaf:BNF", "viaf:LC"}
        assert client.discogs("42", "101")["spellings"] == [
            {"text": "Nom édité", "source": "discogs", "lang": "", "credited_release_id": "101"},
        ]


def test_worker_refresh_after_import_prunes_scope_and_retains_last_good_source(tmp_path, monkeypatch):
    path = tmp_path / search.STORE_FILE
    fixture_store(path)
    with connection(path) as db:
        write_part(db, 1, "removed", "musicbrainz", part(OTHER, {"ids": {"mbid": [OTHER]}}))
    librarian = SimpleNamespace(DATA_DIR=tmp_path, DISCOVERY_DB=None, _discovery_settings_read=lambda: {})
    monkeypatch.setattr(import_hooks, "_listeners", [])
    monkeypatch.setattr(refresh, "navidrome_generation", lambda _: 1)
    monkeypatch.setattr("app.library_resync.navidrome_generation", lambda _: 1)
    monkeypatch.setattr(refresh.discovery_store, "read_prefix", lambda *_: {})
    monkeypatch.setattr(refresh, "discogs_token_and_source", lambda *_: ("", None))
    forces = []

    def owned(_, generation, *, force):
        assert generation == 1
        forces.append(force)
        return [ARTISTS[0]], ALBUMS[:1]

    class FailingCrosswalk:
        token = ""

        def __getattr__(self, attr):
            return lambda *args: {} if attr in ("qids", "entities") else None

    monkeypatch.setattr(refresh, "snapshot_lists", owned)
    monkeypatch.setattr(refresh, "ArtistCrosswalk", lambda *_: FailingCrosswalk())
    install_crosswalk_hook(lambda: librarian)
    import_hooks.notify_imported("Félix Nadar", "One")
    with connection(path) as db:
        requested = pending_refresh(db, 1)
        assert requested is not None
    assert not refresh.entry(librarian, path, Event()).due(requested + 1, requested)
    assert refresh.entry(librarian, path, Event()).due(requested + 11, requested)
    refresh.refresh_once(librarian, path, Event(), now=lambda: requested + 11)
    with connection(path) as db:
        rows = read_parts(db, 1)
        assert set(rows) == {"a"}
        assert rows["a"]["bio:fr"].data["bio"] == "Un texte en français."
        assert rows["a"]["bio:fr"].refreshed_at == 1
        assert pending_refresh(db, 1) is None
        assert [tuple(row) for row in db.execute("SELECT * FROM artist_identity_link")] == [(1, "a", "a")]
    assert forces == [True]


def test_e0_confirmed_variants_and_negative_controls_replay_offline(tmp_path):
    """Replay E0 names as provider-attested fixture evidence, without any requests."""
    gold = json.loads((Path(__file__).parent / "fixtures/east_gold_v1.json").read_text())
    artists = []
    path = tmp_path / "store.sqlite3"
    with connection(path) as db:
        for row in gold["artists"]:
            for idx, name in enumerate(row["queries"][:2]):
                artists.append({"id": f"{row['key']}-{idx}", "name": name, "mbid": row["mbid"]})
            if row["mbid"]:
                write_part(db, 1, f"{row['key']}-0", "musicbrainz", part(row["mbid"], {
                    "spellings": [{"text": text, "source": "musicbrainz", "lang": "", "credited_release_id": ""}
                                  for text in row["queries"]],
                }))
    data = build(path, artists=artists, albums=[])
    confirmed = [row for row in gold["artists"] if row["evidence"] == "catalog" and row["mbid"]]
    checks = []
    for row in confirmed:
        expected = f"{row['key']}-0"
        for query in row["queries"]:
            hits = search_owned(data, normalize_key(query), ("artist",), raw_query=query)["artist"]
            checks.append(bool(hits and hits[0]["id"] == expected))
    assert sum(checks) / len(checks) >= 0.95
    for name in ("ensemble", "short_name", "near_name"):
        control = gold["controls"][name]
        query, forbidden = control["query"], control["forbidden_artist"]
        results = search_owned(data, normalize_key(query), ("artist",), raw_query=query)["artist"]
        assert all(hit["id"] not in {f"{forbidden}-0", f"{forbidden}-1"} for hit in results), (name, query, results)


def test_compound_credit_with_solo_tag_cannot_join_soloist(tmp_path):
    path = tmp_path / "store.sqlite3"
    artists = [{"id": "solo", "name": "Cheb Khaled", "mbid": ARTIST},
               {"id": "credit", "name": "Cheb Khaled & Safy Boutella", "mbid": ARTIST}]
    with connection(path) as db:
        write_part(db, 1, "credit", "credit_check", part(ARTIST, {
            "spellings": [{"text": "Khaled", "source": "musicbrainz", "lang": "", "credited_release_id": ""}],
        }))
    data = build(path, artists=artists, albums=[])
    assert len(data.artists) == 2
    result = search_owned(data, normalize_key(artists[1]["name"]), ("artist",))["artist"][0]
    assert result["id"] == "credit" and result["mbid"] is None


def test_verified_band_name_with_ampersand_keeps_mbid(tmp_path):
    path = tmp_path / "store.sqlite3"
    artist = {"id": "band", "name": "Nina & Luca", "mbid": ARTIST}
    spelling = {"text": artist["name"], "source": "musicbrainz", "lang": "", "credited_release_id": ""}
    with connection(path) as db:
        write_part(db, 1, "band", "credit_check", part(ARTIST, {"spellings": [spelling]}))
    assert build(path, artists=[artist], albums=[]).artists[0]["mbid"] == ARTIST


def test_mongo_santamaria_merges_accented_credits_and_keeps_orchestra_separate(tmp_path):
    path = tmp_path / "store.sqlite3"
    artists = [{"id": "a", "name": "Mongo Santamaria", "mbid": ARTIST},
               {"id": "b", "name": "Mongo Santamaría", "mbid": ARTIST},
               {"id": "c", "name": "Mongo Santamaria & His Latin-Jazz Orch.", "mbid": OTHER}]
    with connection(path):
        data = build(path, artists=artists)
    for artist in artists[:2]:
        name = artist["name"]
        hits = search_owned(data, normalize_key(name), ("artist",), raw_query=name)["artist"]
        assert hits[0]["id"] == "a"
        assert all(hit["id"] != "b" for hit in hits)
    assert data.artist_identities.groups == {"a": ("a", "b"), "c": ("c",)}


def test_worker_fetches_crosswalk_and_serves_cached_portrait(tmp_path, monkeypatch):
    path = tmp_path / search.STORE_FILE
    with connection(path):
        pass
    librarian = SimpleNamespace(DATA_DIR=tmp_path, DISCOVERY_DB=None, _discovery_settings_read=lambda: {})
    monkeypatch.setattr(refresh, "navidrome_generation", lambda _: 1)
    monkeypatch.setattr(refresh.discovery_store, "read_prefix", lambda *_: {})
    monkeypatch.setattr(refresh, "discogs_token_and_source", lambda *_: ("token", None))
    monkeypatch.setattr(refresh, "snapshot_lists", lambda *_, **_kw: ([ARTISTS[0]], ALBUMS[:1]))

    class Providers:
        token = "token"

        def musicbrainz(self, mbid):
            return {"ids": {"mbid": [mbid]}, "type": "Person"}

        def qids(self, mbids, _discogs):
            return {("mbid", mbid): ["Q1"] for mbid in mbids}

        def entities(self, qids):
            return {qid: {"claims": {"P18": [claim("P.jpg")]}} for qid in qids}

        def portrait(self, url):
            assert url == PORTRAIT["url"]
            return "image/jpeg", b"portrait"

    monkeypatch.setattr(refresh, "ArtistCrosswalk", lambda *_: Providers())
    refresh.refresh_once(librarian, path, Event(), now=lambda: 100)
    view = IndexView("fresh", build(path, artists=ARTISTS[:1], albums=ALBUMS[:1]), None)
    monkeypatch.setattr(library, "owned_view", lambda _: view)
    monkeypatch.setattr(search, "owned_view", lambda _: view)
    route = "/api/library/artists/a/portrait"
    assert view.data.artist_identities.evidence["a"]["portrait"]["url"] == route
    assert view.data.artist_identities.evidence["a"]["portrait"]["remote_url"] == PORTRAIT["url"]
    app = FastAPI()
    app.include_router(library.router)
    app.include_router(metadata.router)
    app.dependency_overrides[library.get_librarian] = lambda: librarian
    app.dependency_overrides[metadata.get_librarian] = lambda: librarian
    client = TestClient(app)
    response = client.get(route)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == b"portrait"
    image = client.get("/api/artist-image", params={"name": ARTISTS[0]["name"]})
    assert image.status_code == 200
    assert image.json()["artwork_url"] == route
