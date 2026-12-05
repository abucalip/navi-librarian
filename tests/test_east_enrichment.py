"""East E4 localized Apple Music storefront enrichment, Tier 3 context links, and outage isolation."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from app.api import library, search
from app.services import artist_crosswalk_refresh as refresh
from discovery.context_links import artist_context_links
from discovery.search.index import IndexView, build_owned_data
from integrations.apple_storefront import APPLE_BIO_LANGUAGES, AppleStorefrontClient
from integrations.provider_gate import Lane, ProviderGate
from intelligence.store import open_store
from intelligence.store.artist_crosswalk import CachePart, load_crosswalk, read_parts, write_part
from scripts import east_probe

ARTIST_MBID = "1cadd654-c6fa-4d22-852f-d18b0cd1ed8c"
APPLE_ID = "987654"
GOLD_PATH = Path(__file__).resolve().parent / "fixtures/east_gold_v1.json"


def _apple_page(artist_id: str, title: str, bio: str | None = None) -> str:
    header: dict = {
        "contentDescriptor": {"kind": "artist", "identifiers": {"storeAdamID": artist_id}},
        "title": title,
        "circleArtwork": {},
    }
    if bio is not None:
        header["bio"] = bio
    payload = [{"data": {"sections": [{"items": [header]}]}}]
    return f'<html><script id="serialized-server-data" type="application/json">{json.dumps(payload)}</script></html>'


def _gate_lane(tmp_path, *, max_wait=5.0):
    clock = [1000.0]
    gate = ProviderGate(tmp_path / "gate.sqlite3", clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    return gate, Lane(gate, "apple_music", max_wait=max_wait), clock


def test_apple_storefront_client_localized_fallback_and_gate_pacing(tmp_path):
    gate, lane, clock = _gate_lane(tmp_path)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.url.params.get("l")))
        if request.url.path.startswith("/eg/"):
            return httpx.Response(404, request=request)
        if request.url.path.startswith("/ma/") and request.url.params.get("l") == "ar":
            return httpx.Response(200, text=_apple_page(APPLE_ID, "دحمان الحراشي", "<p>سيرة فنية عربية.</p>"), request=request)
        if request.url.path.startswith("/fr/"):
            return httpx.Response(200, text=_apple_page(APPLE_ID, "Dahmane El Harrachi", "<p>Biographie en français.</p>"), request=request)
        return httpx.Response(404, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = AppleStorefrontClient(http, lane=lane)
        ar = client.biography(APPLE_ID, "ar")
        fr = client.biography(APPLE_ID, "fr")
        bad = client.biography("not-a-number", "ar")

    assert seen == [
        (f"/eg/artist/x/{APPLE_ID}", "ar"),
        (f"/ma/artist/x/{APPLE_ID}", "ar"),
        (f"/fr/artist/x/{APPLE_ID}", "fr"),
    ]
    assert ar["bio"] == "سيرة فنية عربية."
    assert ar["name"] == "دحمان الحراشي"
    assert ar["source"] == "apple_music"
    assert ar["storefront"] == "ma"
    assert ar["locale"] == "ar"
    assert fr["bio"] == "Biographie en français."
    assert fr["storefront"] == "fr"
    assert bad == {}
    assert gate.snapshot()["apple_music"]["day_count"] == 3
    assert clock[0] >= 1002.0


def test_apple_storefront_rejects_redirect_mismatch_and_handles_outages(tmp_path):
    gate, lane, _ = _gate_lane(tmp_path)

    def mismatch_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/{APPLE_ID}"):
            return httpx.Response(302, headers={"Location": "https://music.apple.com/us/artist/other/111111"}, request=request)
        return httpx.Response(200, text=_apple_page("111111", "Wrong", "<p>Wrong</p>"), request=request)

    with httpx.Client(transport=httpx.MockTransport(mismatch_handler)) as http:
        assert AppleStorefrontClient(http, lane=lane).biography(APPLE_ID, "en") is None

    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"}, request=request)

    with httpx.Client(transport=httpx.MockTransport(rate_limit_handler)) as http:
        assert AppleStorefrontClient(http, lane=lane).biography(APPLE_ID, "en") is None
    assert gate.snapshot()["apple_music"]["blocked_until"] > 1000.0

    # When blocked beyond max_wait, lane.acquire() returns False and no HTTP request is issued.
    calls = []

    def should_not_call(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, request=request)

    with httpx.Client(transport=httpx.MockTransport(should_not_call)) as http:
        assert AppleStorefrontClient(http, lane=lane).biography(APPLE_ID, "en") is None
    assert calls == []


def test_crosswalk_refresh_caches_apple_bios_and_survives_outage(tmp_path, monkeypatch):
    path = tmp_path / "store.sqlite3"
    with closing(open_store(path)):
        pass
    artists = [{"id": "a", "name": "Dahmane El Harrachi", "mbid": ARTIST_MBID}]

    def ok_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "musicbrainz.org":
            return httpx.Response(200, json={"id": ARTIST_MBID, "name": "Dahmane El Harrachi", "relations": []}, request=request)
        if host == "query.wikidata.org":
            return httpx.Response(200, json={"results": {"bindings": [
                {"id": {"value": ARTIST_MBID}, "item": {"value": "http://www.wikidata.org/entity/Q3011965"}},
            ]}}, request=request)
        if host == "www.wikidata.org":
            return httpx.Response(200, json={"entities": {"Q3011965": {
                "claims": {
                    "P434": [{"mainsnak": {"datavalue": {"value": ARTIST_MBID}}}],
                    "P2850": [{"mainsnak": {"datavalue": {"value": APPLE_ID}}}],
                },
                "sitelinks": {"enwiki": {"title": "Dahmane El Harrachi"}},
            }}}, request=request)
        if host == "en.wikipedia.org":
            return httpx.Response(200, json={"wikibase_item": "Q3011965", "extract": "English Wikipedia bio."}, request=request)
        if host == "music.apple.com":
            locale = request.url.params.get("l")
            if locale == "ar" and request.url.path.startswith("/eg/"):
                return httpx.Response(200, text=_apple_page(APPLE_ID, "دحمان الحراشي", "<p>سيرة من أبل ميوزك.</p>"), request=request)
            if locale == "fr" and request.url.path.startswith("/fr/"):
                return httpx.Response(200, text=_apple_page(APPLE_ID, "Dahmane El Harrachi", "<p>Bio Apple Music FR.</p>"), request=request)
            return httpx.Response(404, request=request)
        raise AssertionError(f"Unexpected request: {request.url}")

    _, lane, _ = _gate_lane(tmp_path)
    real_client = httpx.Client
    monkeypatch.setattr(refresh, "snapshot_lists", lambda *_a, **_k: (artists, []))
    monkeypatch.setattr(refresh, "load_identities", lambda *_a, **_k: {})
    monkeypatch.setattr(refresh, "navidrome_generation", lambda *_a: 1)
    monkeypatch.setattr(refresh, "discogs_token_and_source", lambda *_a: ("", None))
    monkeypatch.setattr("integrations.apple_storefront.apple_music_lane", lambda max_wait=5: lane)
    monkeypatch.setattr(refresh.httpx, "Client", lambda: real_client(transport=httpx.MockTransport(ok_handler)))
    librarian = SimpleNamespace(DISCOVERY_DB=tmp_path / "d.sqlite3", _discovery_settings_read=dict)

    assert refresh.refresh_once(librarian, path, Event(), now=lambda: 1000.0) is None
    with closing(open_store(path)) as db:
        parts = read_parts(db, 1)["a"]
    # Wikipedia covered 'en', so Apple Music filled 'ar' and 'fr' without duplicating 'en'.
    assert parts["bio:en"].data["bio"] == "English Wikipedia bio."
    assert "apple_bio:en" not in parts
    assert parts["apple_bio:ar"].data["bio"] == "سيرة من أبل ميوزك."
    assert parts["apple_bio:fr"].data["bio"] == "Bio Apple Music FR."

    # Simulate an Apple Music outage after expiry: cached bios remain intact and artist page stays available.
    def outage_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "music.apple.com":
            raise httpx.ConnectError("Apple storefront unreachable", request=request)
        return ok_handler(request)

    monkeypatch.setattr(refresh.httpx, "Client", lambda: real_client(transport=httpx.MockTransport(outage_handler)))
    assert refresh.refresh_once(librarian, path, Event(), now=lambda: 1000.0 + 40 * 86400) is None
    with closing(open_store(path)) as db:
        after_outage = read_parts(db, 1)["a"]
    assert after_outage["apple_bio:ar"].data["bio"] == "سيرة من أبل ميوزك."
    assert after_outage["apple_bio:ar"].retry_at == 1000.0 + 40 * 86400 + 6 * 3600


def test_tier3_context_links_generalize_without_false_matches():
    arab_links = artist_context_links(
        artist_name="Dahmane El Harrachi",
        genre="Chaabi",
        spellings=[{"text": "دحمان الحراشي", "source": "apple_music"}],
        neighbors=[{"kind": "label", "name": "Habibi Funk"}],
    )
    arab_ids = {item["id"] for item in arab_links}
    assert {"habibi_funk", "amar", "maqamworld", "qdl", "ia_arab"} <= arab_ids
    assert "ilam" not in arab_ids

    african_links = artist_context_links(
        artist_name="Mahmoud Ahmed",
        genre="Ethio-Jazz",
        spellings=[{"text": "ማሕሙድ አሕመድ", "source": "wikidata"}],
        owned_albums=[{"name": "Éthiopiques 19: Alèmyé"}],
    )
    african_ids = {item["id"] for item in african_links}
    assert {"buda_musique", "ilam", "music_in_africa", "british_library_world", "radio_france_ocora", "ia_78rpm"} <= african_ids
    assert "amar" not in african_ids

    unrelated = artist_context_links(
        artist_name="Yoko Kanno",
        genre="Soundtrack",
        spellings=[{"text": "菅野よう子", "source": "wikidata"}],
    )
    assert unrelated == []


def test_offline_artist_page_serves_apple_bio_and_context_links(tmp_path, monkeypatch):
    path = tmp_path / search.STORE_FILE
    with closing(open_store(path)) as db:
        write_part(db, 1, "a", "qid", CachePart(ARTIST_MBID + "|", {"qid": ["Q3011965"]}, 1, 10))
        write_part(db, 1, "a", "wikidata", CachePart("Q3011965", {"ids": {"qid": ["Q3011965"], "apple": [APPLE_ID]}}, 1, 10))
        write_part(db, 1, "a", "apple_bio:ar", CachePart(APPLE_ID, {
            "bio": "سيرة موثقة من متجر أبل.",
            "name": "دحمان الحراشي",
            "url": f"https://music.apple.com/eg/artist/x/{APPLE_ID}?l=ar",
            "source": "apple_music",
            "storefront": "eg",
            "locale": "ar",
        }, 1, 10))

    artists = [{"id": "a", "name": "Dahmane El Harrachi", "mbid": ARTIST_MBID, "genre": "Chaabi"}]
    data = build_owned_data(
        generation=1, built_at=1, artists=artists, albums=[], songs=[],
        load_crosswalk=lambda generation: load_crosswalk(path, generation),
    )
    app = FastAPI()
    for adapter in (search, library):
        app.include_router(adapter.router)
    app.dependency_overrides[search.get_librarian] = lambda: SimpleNamespace(DATA_DIR=tmp_path)
    monkeypatch.setattr(search, "owned_view", lambda _lib: IndexView(state="fresh", data=data, reason=None))

    with TestClient(app) as client:
        response = client.get("/api/artists/dahmane-el-harrachi", params={"id": "a", "offline": True, "lang": "ar"})
    assert response.status_code == 200
    sections = response.json()["sections"]
    assert sections["bio"]["bio"] == {"text": "سيرة موثقة من متجر أبل.", "source": "apple_music"}
    artist = sections["artist"]["artist"]
    assert any(row["text"] == "دحمان الحراشي" and row["source"] == "apple_music" for row in artist["credited_spellings"])
    assert any(link["id"] == "amar" for link in artist["context_links"])
    assert all(link["url"].startswith("https://") for link in artist["context_links"])


def test_gold_set_measurable_enrichment_gain(tmp_path, monkeypatch):
    gold = json.loads(GOLD_PATH.read_text(encoding="utf-8"))
    # Build an owned library from the E0 gold set (non-null MBID artists) and measure baseline vs E4 gain.
    gold_artists = [row for row in gold["artists"] if row["mbid"]]
    owned_rows = [
        {"id": f"id-{idx}", "name": row["queries"][0], "mbid": row["mbid"]}
        for idx, row in enumerate(gold_artists)
    ]
    path = tmp_path / search.STORE_FILE
    with closing(open_store(path)) as db:
        for idx, row in enumerate(gold_artists[:6]):
            aid = f"id-{idx}"
            qid = row["qid"] or f"Q{9000 + idx}"
            apple = str(100000 + idx)
            write_part(db, 1, aid, "qid", CachePart(row["mbid"] + "|", {"qid": [qid]}, 1, 10))
            write_part(db, 1, aid, "wikidata", CachePart(qid, {"ids": {"qid": [qid], "apple": [apple]}}, 1, 10))
            write_part(db, 1, aid, "apple_bio:ar", CachePart(apple, {
                "bio": f"Verified Arabic bio for {row['key']}.",
                "name": row["queries"][0],
                "url": f"https://music.apple.com/eg/artist/x/{apple}?l=ar",
                "source": "apple_music",
                "storefront": "eg",
                "locale": "ar",
            }, 1, 10))

    data = build_owned_data(
        generation=1, built_at=1, artists=owned_rows, albums=[], songs=[],
        load_crosswalk=lambda generation: load_crosswalk(path, generation),
    )
    app = FastAPI()
    for adapter in (search, library):
        app.include_router(adapter.router)
    app.dependency_overrides[search.get_librarian] = lambda: SimpleNamespace(DATA_DIR=tmp_path)
    monkeypatch.setattr(search, "owned_view", lambda _lib: IndexView(state="fresh", data=data, reason=None))

    results = {
        row["queries"][0]: [{"id": f"id-{idx}", "name": row["queries"][0], "mbid": row["mbid"]}]
        for idx, row in enumerate(gold_artists)
    }
    with TestClient(app) as client:
        summary = east_probe.enrichment_coverage(client, results, gold)
    assert summary["artists_checked"] == len(gold_artists)
    assert summary["apple_music_bios"] == 6
    assert summary["apple_music_names"] == 6
    # Gold set spans Arabic, Ethiopic, and Tifinagh artists well beyond the two seed examples.
    assert summary["artists_with_context_links"] >= 8
    assert APPLE_BIO_LANGUAGES == ("ar", "fr", "en")
