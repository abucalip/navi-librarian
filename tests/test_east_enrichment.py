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
from discovery.context_links import CONTEXT_LINK_SPECS, artist_context_links, eligible_context_providers
from integrations.context_links import (
    CONTEXT_LINK_PROVIDERS,
    ContextLinkResolver,
    candidate_slugs,
    format_imslp_slug,
)
from discovery.search.artist_identity import artist_evidence
from discovery.search.index import IndexView, build_owned_data
from integrations.apple_storefront import APPLE_BIO_LANGUAGES, AppleStorefrontClient, bio_matches_language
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
                return httpx.Response(200, text=_apple_page(APPLE_ID, "Dahmane El Harrachi", "<p>Biographie de l'artiste en français.</p>"), request=request)
            if locale == "en" and request.url.path.startswith("/us/"):
                return httpx.Response(200, text=_apple_page(APPLE_ID, "Dahmane El Harrachi", "<p>He was a famous Algerian chaabi singer and songwriter.</p>"), request=request)
            return httpx.Response(404, request=request)
        if host == "www.radiofrance.fr":
            return httpx.Response(200, request=request)
        if host == "www.marefa.org":
            field = "search" if request.url.params.get("list") else "pages"
            return httpx.Response(200, json={"query": {field: []}}, request=request)
        if host == "www.amar-foundation.org":
            return httpx.Response(200, json=[], request=request)
        if host == "arabmusicmagazine.org":
            return httpx.Response(200, text='<dt class="result-title"><a href="/item/123">دحمان الحراشي</a></dt>')
        if host == "elcinema.com":
            if request.url.path == "/search/":
                return httpx.Response(200, text='<a href="/person/123/">دحمان الحراشي</a>')
            return httpx.Response(200, text='<p>ولد الفنان في الجزائر<a id="read-more">اقرأ المزيد</a> العاصمة.</p>')
        if request.method == "HEAD":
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
    # Apple Music fetches all supported locales (ar/fr/en) even when Wikipedia already has 'en', with a 180-day TTL.
    assert parts["bio:en"].data["bio"] == "English Wikipedia bio."
    assert parts["bio:en"].retry_at == 1000.0 + 180 * 86400
    assert parts["apple_bio:en"].data["bio"] == "He was a famous Algerian chaabi singer and songwriter."
    assert parts["apple_bio:ar"].data["bio"] == "سيرة من أبل ميوزك."
    assert parts["apple_bio:fr"].data["bio"] == "Biographie de l'artiste en français."
    assert parts["context_link:radio_france"].data["url"] == "https://www.radiofrance.fr/personnes/dahmane-el-harrachi"

    assert parts["arab_music_mag"].data["articles"][0]["url"] == "https://arabmusicmagazine.org/item/123"
    assert parts["elcinema"].data["url"] == "https://elcinema.com/person/123/"
    assert parts["elcinema_details"].data["bio"] == "ولد الفنان في الجزائر العاصمة."

    # Simulate an Apple Music outage after 180-day expiry: cached bios remain intact and artist page stays available.
    def outage_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "music.apple.com":
            raise httpx.ConnectError("Apple storefront unreachable", request=request)
        return ok_handler(request)

    monkeypatch.setattr(refresh.httpx, "Client", lambda: real_client(transport=httpx.MockTransport(outage_handler)))
    assert refresh.refresh_once(librarian, path, Event(), now=lambda: 1000.0 + 190 * 86400) is None
    with closing(open_store(path)) as db:
        after_outage = read_parts(db, 1)["a"]
    assert after_outage["apple_bio:ar"].data["bio"] == "سيرة من أبل ميوزك."
    assert after_outage["apple_bio:ar"].retry_at == 1000.0 + 190 * 86400 + 6 * 3600


def test_apple_bio_language_mismatch_guard_and_priority(tmp_path):
    assert bio_matches_language("سيرة فنية عربية عن المغني.", "ar") is True
    assert bio_matches_language("He was born in Cairo and became a famous singer.", "ar") is False
    assert bio_matches_language("Il est un chanteur célèbre de la musique algérienne.", "fr") is True
    assert bio_matches_language("He was born in Algiers and became a famous singer of chaabi music.", "fr") is False
    assert bio_matches_language("He was born in Algiers and became a famous singer.", "en") is True
    assert bio_matches_language("Il est un chanteur célèbre de la musique algérienne.", "en") is False
    assert bio_matches_language("ሙላቱ አስታጥቄ ኢትዮጵያዊ ሙዚቀኛ ነው።", "am") is False

    _, lane, _ = _gate_lane(tmp_path)

    def mismatch_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/eg/"):
            return httpx.Response(200, text=_apple_page(APPLE_ID, "دحمان الحراشي", "<p>He was a famous singer from Algiers.</p>"), request=request)
        if request.url.path.startswith("/ma/") and request.url.params.get("l") == "ar":
            return httpx.Response(200, text=_apple_page(APPLE_ID, "دحمان الحراشي", "<p>سيرة فنية عربية موثقة.</p>"), request=request)
        if request.url.path.startswith("/fr/") or request.url.path.startswith("/ma/"):
            return httpx.Response(200, text=_apple_page(APPLE_ID, "Dahmane El Harrachi", "<p>He was a famous singer and songwriter from Algiers.</p>"), request=request)
        return httpx.Response(404, request=request)

    with httpx.Client(transport=httpx.MockTransport(mismatch_handler)) as http:
        client = AppleStorefrontClient(http, lane=lane)
        ar = client.biography(APPLE_ID, "ar")
        fr = client.biography(APPLE_ID, "fr")

    assert ar["bio"] == "سيرة فنية عربية موثقة."
    assert ar["storefront"] == "ma"
    assert "bio" not in fr
    assert fr["name"] == "Dahmane El Harrachi"

    # Apple Music bio takes priority over Wikipedia; Amharic bios are excluded.
    parts = {
        "qid": CachePart(ARTIST_MBID + "|", {"qid": ["Q3011965"]}, 1, 10),
        "wikidata": CachePart("Q3011965", {"ids": {"qid": ["Q3011965"], "apple": [APPLE_ID]}}, 1, 10),
        "bio:en": CachePart("Q3011965", {"bio": "Wikipedia EN bio.", "source": "wikidata"}, 1, 10),
        "bio:fr": CachePart("Q3011965", {"bio": "Biographie Wikipédia FR.", "source": "wikidata"}, 1, 10),
        "bio:am": CachePart("Q3011965", {"bio": "የአማርኛ ታሪክ።", "source": "wikidata"}, 1, 10),
        "apple_bio:en": CachePart(APPLE_ID, {"bio": "Apple Music EN bio.", "source": "apple_music"}, 1, 10),
    }
    evidence = artist_evidence({"id": "a", "name": "Dahmane El Harrachi", "mbid": ARTIST_MBID}, {}, None, [], parts)
    assert evidence["biographies"]["en"]["bio"] == "Apple Music EN bio."
    assert evidence["biographies"]["en"]["source"] == "apple_music"
    assert evidence["biographies"]["fr"]["bio"] == "Biographie Wikipédia FR."
    assert "am" not in evidence["biographies"]


def test_context_link_resolver_and_eligibility():
    assert set(CONTEXT_LINK_PROVIDERS) == set(CONTEXT_LINK_SPECS) - {
        "amar", "marefa_catalog", "arab_music_mag", "elcinema", "britannica", "concert_archives",
    }
    assert len(CONTEXT_LINK_PROVIDERS) == 25
    assert {spec.category for spec in CONTEXT_LINK_SPECS.values()} == {
        "archive", "encyclopedia", "database", "editorial",
    }

    arab = eligible_context_providers(
        artist_name="Umm Kulthum",
        genre="Tarab",
        spellings=[{"text": "أم كلثوم", "source": "apple_music"}],
    )
    assert "amar" in arab and "radio_france" in arab and "music_in_africa" not in arab

    african_jazz = eligible_context_providers(
        artist_name="Mulatu Astatke",
        genre="Ethio-Jazz",
        spellings=[{"text": "ሙላቱ አስታጥቄ", "source": "wikidata"}],
    )
    assert {"radio_france", "music_in_africa", "pan_african_music", "all_about_jazz", "jazztimes"} <= set(african_jazz)
    assert "amar" not in african_jazz

    classical_person = eligible_context_providers(artist_name="Claude Debussy", genre="Classical", artist_type="Person")
    classical_group = eligible_context_providers(artist_name="Kronos Quartet", genre="Classical", artist_type="Group")
    assert "imslp" in classical_person
    assert "imslp" not in classical_group

    brazil = eligible_context_providers(artist_name="Caetano Veloso", genre="MPB")
    assert "cravo_albin" in brazil
    country = eligible_context_providers(artist_name="Dolly Parton", genre="Country")
    assert "cmhof" in country
    latin = eligible_context_providers(artist_name="Soda Stereo", genre="Rock en Español")
    assert {"musica_popular_cl", "rock_com_ar"} <= set(latin)
    soundtrack = eligible_context_providers(artist_name="Yoko Kanno", genre="Soundtrack")
    assert "radio_france" in soundtrack and "amar" not in soundtrack and "imslp" not in soundtrack

    slugs = candidate_slugs("Oum Koulsoum", [{"text": "Umm Kulthum"}, {"text": "أم كلثوم"}])
    assert slugs == ("oum-koulsoum", "umm-kulthum")
    assert format_imslp_slug("claude-debussy") == "Debussy,_Claude"
    assert format_imslp_slug("johann-sebastian-bach") == "Bach,_Johann_Sebastian"
    assert format_imslp_slug("madonna") is None

    class _FakeHeadClient:
        def __init__(self, responses):
            self.responses = responses
            self.calls = []

        def head(self, url, **_kwargs):
            self.calls.append(url)
            entry = self.responses.get(url, 404)
            if isinstance(entry, tuple):
                status, final_url = entry
            else:
                status, final_url = entry, url
            return SimpleNamespace(status_code=status, url=final_url)

    client = _FakeHeadClient({
        "https://www.radiofrance.fr/personnes/mulatu-astatke": 200,
        "https://www.musicinafrica.net/directory/mulatu-astatke": 503,
        "https://www.musicinafrica.net/directory/bach": (200, "https://musicinafrica.net/fr/directory/bachirou-diagne/"),
        "https://www.musicinafrica.net/directory/cheb-khaled": (200, "https://musicinafrica.net/fr/directory/cheb-khaled/"),
        "https://trouserpress.com/reviews/radiohead/": 200,
        "https://trouserpress.com/reviews/unknown-artist/": (200, "https://trouserpress.com/reviews/"),
        "https://www.treccani.it/enciclopedia/lucio-battisti/": 200,
        "https://www.treccani.it/enciclopedia/unknown-artist/": (200, "https://www.treccani.it/"),
        "https://imslp.org/wiki/Category:Debussy,_Claude": (200, "https://imslp.org/wiki/Category:Debussy%2C_Claude"),
        "https://thequietus.com/artist/sade/": 200,
        "https://thequietus.com/tag/sade/": 200,
        "https://thequietus.com/tag/rare-artist/": 200,
        "https://www.jazztimes.com/?s=sonny+rollins": 200,
        "https://www.jazztimes.com/?s=unknown+artist": (200, "https://www.jazztimes.com/"),
    })
    resolver = ContextLinkResolver(client)
    assert resolver.resolve("amar", slugs) == {}
    assert not client.calls
    # Fuzzy/prefix CMS redirects are rejected when the final path segment does not match the slug.
    assert resolver.resolve("amar", ("archive",)) == {}
    assert resolver.resolve("music_in_africa", ("bach",)) == {}
    assert resolver.resolve("music_in_africa", ("cheb-khaled",)) == {
        "url": "https://musicinafrica.net/fr/directory/cheb-khaled/",
    }
    assert resolver.resolve("radio_france", ("mulatu-astatke",)) == {
        "url": "https://www.radiofrance.fr/personnes/mulatu-astatke",
    }
    assert resolver.resolve("radio_france", ("unknown-artist",)) == {}
    assert resolver.resolve("music_in_africa", ("mulatu-astatke",)) is None
    # Cloudflare-blocked sites are retired and not probed.
    assert "britannica" not in eligible_context_providers(artist_name="Miles Davis")
    assert "concert_archives" not in eligible_context_providers(artist_name="Miles Davis")
    assert resolver.resolve("britannica", ("miles-davis",)) == {}
    assert resolver.resolve("concert_archives", ("miles-davis",)) == {}
    # A 403 refusal short-circuits that provider for the rest of the batch.
    blocked_client = _FakeHeadClient({
        "https://www.radiofrance.fr/personnes/first-artist": 403,
        "https://www.radiofrance.fr/personnes/second-artist": 200,
    })
    blocked_resolver = ContextLinkResolver(blocked_client)
    assert blocked_resolver.resolve("radio_france", ("first-artist", "alt-slug")) is None
    assert blocked_resolver.resolve("radio_france", ("second-artist",)) is None
    assert blocked_client.calls == ["https://www.radiofrance.fr/personnes/first-artist"]
    # Trouser Press & Treccani reject redirects to parent index pages.
    assert resolver.resolve("trouser_press", ("radiohead",)) == {"url": "https://trouserpress.com/reviews/radiohead/"}
    assert resolver.resolve("trouser_press", ("unknown-artist",)) == {}
    assert resolver.resolve("treccani", ("lucio-battisti",)) == {"url": "https://www.treccani.it/enciclopedia/lucio-battisti/"}
    assert resolver.resolve("treccani", ("unknown-artist",)) == {}
    # IMSLP formats Last,_First and skips groups.
    assert resolver.resolve("imslp", ("claude-debussy",), artist_type="Person") == {
        "url": "https://imslp.org/wiki/Category:Debussy%2C_Claude",
    }
    assert resolver.resolve("imslp", ("claude-debussy",), artist_type="Group") == {}
    # The Quietus prefers /artist/{slug}/ and falls back to /tag/{slug}/.
    assert resolver.resolve("the_quietus", ("sade",)) == {"url": "https://thequietus.com/artist/sade/"}
    assert resolver.resolve("the_quietus", ("rare-artist",)) == {"url": "https://thequietus.com/tag/rare-artist/"}
    # JazzTimes uses ?s=<plus-separated artist name> and rejects redirects to the homepage.
    assert resolver.resolve("jazztimes", ("sonny-rollins",)) == {
        "url": "https://www.jazztimes.com/?s=sonny+rollins",
    }
    assert resolver.resolve("jazztimes", ("unknown-artist",)) == {}

    # Cached links from retired providers are still served (and kept in scope), never re-probed.
    links = artist_context_links(resolved_links={
        "amar": "https://www.amar-foundation.org/ar/umm-kulthum/",
        "radio_france": "https://www.radiofrance.fr/personnes/oum-kalthoum",
        "britannica": "https://www.britannica.com/biography/Miles-Davis",
        "concert_archives": "https://www.concertarchives.org/bands/miles-davis",
        "genius": "https://genius.com/artists/Miles-Davis",
        "the_quietus": "https://thequietus.com/artist/miles-davis/",
        "buda_musique": "https://www.budamusique.com/",
    })
    assert [item["id"] for item in links] == [
        "amar", "radio_france", "britannica", "genius", "concert_archives", "the_quietus",
    ]
    assert [item["category"] for item in links] == [
        "archive", "archive", "encyclopedia", "database", "database", "editorial",
    ]
    _, keep = refresh._scope([{"id": "a"}], {"a": []}, {"a": {}})
    assert "context_link:britannica" in keep["a"]
    assert "context_link:concert_archives" in keep["a"]
    assert links[0]["url"] == "https://www.amar-foundation.org/ar/umm-kulthum/"
    assert artist_context_links(resolved_links={}) == []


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
        write_part(db, 1, "a", "context_link:amar", CachePart("dahmane-el-harrachi", {
            "url": "https://www.amar-foundation.org/ar/dahmane-el-harrachi/",
        }, 1, 10))
        write_part(db, 1, "a", "context_link:radio_france", CachePart("dahmane-el-harrachi", {
            "url": "https://www.radiofrance.fr/personnes/dahmane-el-harrachi",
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
    assert [link["id"] for link in artist["context_links"]] == ["radio_france"]
    assert artist["context_links"][0]["url"] == "https://www.radiofrance.fr/personnes/dahmane-el-harrachi"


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
        for idx, row in enumerate(gold_artists[:8]):
            aid = f"id-{idx}"
            slug = f"artist-{idx}"
            write_part(db, 1, aid, "context_link:radio_france", CachePart(slug, {
                "url": f"https://www.radiofrance.fr/personnes/{slug}",
            }, 1, 10))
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
