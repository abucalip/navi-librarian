"""AMAR WordPress parsing, pacing and scoped offline reads."""

from contextlib import closing
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from app.services import artist_crosswalk_refresh as refresh
from discovery.search.artist_identity import artist_evidence
from discovery.search.artist_page import artist_page
from discovery.search.index import IndexView, build_owned_data
from integrations.amar import AmarFoundationClient
from integrations.provider_gate import Lane, ProviderGate
from intelligence.store import open_store
from intelligence.store.artist_crosswalk import load_crosswalk

NAME = "أم كلثوم"
URL = "https://www.amar-foundation.org/ar/artists/أم-كلثوم/"
POST_URL = "https://www.amar-foundation.org/ar/78rpm/"
CARD = {
    "id": 14981, "link": URL, "artist_role": [1], "artist_instrument": [2],
    "acf": {
        "name_ar": "أمّ كلثوم", "name_latin": "Umm Kulthūm", "bio": "<p>مطربة مصرية.</p>",
        "birth": {"year": "1898", "circa": "1", "place": "طماي الزهايرة"},
        "death": {"year": 1975, "circa": False, "place": "القاهرة"},
    },
}
ARTIST = {"id": "a", "name": NAME}


def _response(request):
    assert request.method == "GET"
    if request.url.path.endswith("/artist-cards") and request.url.params.get("search") == "Umm Kulthum":
        return httpx.Response(200, json=[])
    data = {
        "artist-cards": [CARD, {**CARD, "id": 2, "acf": {"name_ar": "أم كلثوم أخرى"}}],
        "artist_role": [{"id": 1, "name": "غناء"}],
        "artist_instrument": [{"id": 2, "name": "العود"}],
        "posts": [
            {"title": {"rendered": "تسجيلات أم كلثوم 78 دورة"}, "link": POST_URL},
            {"title": {"rendered": "تسجيلات كلثوم"}, "link": "https://www.amar-foundation.org/ar/no/"},
        ],
    }
    return httpx.Response(200, json=data[request.url.path.rsplit("/", 1)[-1]])


def _lane(tmp_path):
    return Lane(ProviderGate(tmp_path / "gate.sqlite3", intervals={"amar": 0}), "amar")


def test_artist_card_and_archives_reuse_taxonomies(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        return _response(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = AmarFoundationClient(http, lane=_lane(tmp_path))
        card = client.artist([NAME])
        assert client.artist(["Umm Kulthum"]) == card
    assert card["birth"] == {"year": 1898, "circa": True, "place": "طماي الزهايرة"}
    assert card["death"] == {"year": 1975, "circa": False, "place": "القاهرة"}
    assert card["roles"] == ["غناء"]
    assert card["instruments"] == ["العود"]
    assert card["bio_ar"] == "مطربة مصرية."
    assert card["posts"] == [{"title": "تسجيلات أم كلثوم 78 دورة", "url": POST_URL}]
    assert calls == [
        "artist-cards", "artist_role", "artist_instrument", "posts", "artist-cards", "artist-cards", "posts",
    ]


@pytest.mark.parametrize(("status", "expected"), [(404, {}), (None, None), (503, None)])
def test_missing_and_transient_responses_are_distinct(status, expected, tmp_path):
    def handler(request):
        if status is None:
            raise httpx.ReadTimeout("offline", request=request)
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert AmarFoundationClient(http, lane=_lane(tmp_path)).artist([NAME]) == expected


def test_worker_refresh_and_offline_read(tmp_path, monkeypatch):
    path = tmp_path / "store.sqlite3"
    with closing(open_store(path)):
        pass
    artist = {**ARTIST, "name": "Umm Kulthum"}
    albums = [{"artist_id": "a", "genre": "Egyptian classical"}]
    monkeypatch.setattr(refresh, "snapshot_lists", lambda *args, **kwargs: ([artist], albums))
    monkeypatch.setattr(refresh, "load_identities", lambda *args: {})
    monkeypatch.setattr(refresh, "navidrome_generation", lambda *args: 1)
    monkeypatch.setattr(refresh, "discogs_token_and_source", lambda *args: ("", None))
    original_client = httpx.Client
    online = True

    def handler(request):
        if request.method == "HEAD":
            return httpx.Response(404)
        if not online:
            raise httpx.ConnectError("offline", request=request)
        if request.url.host in {"arabmusicmagazine.org", "elcinema.com"}:
            return httpx.Response(200, text="<html></html>")
        assert request.url.host == "www.amar-foundation.org"
        return _response(request)

    monkeypatch.setattr(refresh.httpx, "Client", lambda: original_client(transport=httpx.MockTransport(handler)))
    librarian = SimpleNamespace(DISCOVERY_DB=path, _discovery_settings_read=dict, api_call=lambda *a, **k: {})

    assert refresh.refresh_once(librarian, path, Event(), now=lambda: 100) is None
    online = False
    assert refresh.refresh_once(librarian, path, Event(), now=lambda: 100 + 181 * 86400) is None
    parts, _, _ = load_crosswalk(path, 1)
    assert parts["a"]["amar"].data["roles"] == ["غناء"]
    assert parts["a"]["amar"].refreshed_at == 100

    evidence = artist_evidence(artist, {}, None, [], parts["a"])
    assert evidence["era"] == {"end": "1975"}
    data = build_owned_data(
        generation=1, built_at=100, artists=[artist], albums=[], songs=[],
        load_crosswalk=lambda generation: load_crosswalk(path, generation),
    )
    view = IndexView(state="fresh", data=data, reason=None)
    page = artist_page(view, "umm kulthum", "a", language="ar")
    payload = page.sections["artist"]["artist"]
    assert page.sections["bio"]["bio"] == {"text": "مطربة مصرية.", "source": "amar"}
    assert {row["text"] for row in payload["credited_spellings"] if row["source"] == "amar"} == {
        "أمّ كلثوم", "Umm Kulthūm",
    }
    assert [link["url"] for link in payload["context_links"]] == [URL, POST_URL]
