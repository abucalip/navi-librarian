"""Authenticated cover-color discovery with the real parser and normalized cache."""

from contextlib import closing
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from app import main
from app.api import cover_color as api
from app.api.dependencies import get_librarian
from app.services.layered_cache import LayeredCache
from discovery.search.index import IndexView, OwnedData
from integrations.listenbrainz import cover_color as source
from test_api_playlist_inbox import FakeLibrarian, sign_in
from test_listenbrainz_cover_color import FIRST, SECOND, THIRD, Limiter, body, release

URL = "/api/discovery/cover-color"


@pytest.fixture
def cover_api(tmp_path, monkeypatch):
    librarian = FakeLibrarian(tmp_path)
    librarian.settings.update(listenbrainz_username="owner", listenbrainz_token="fixture-token")
    owned = OwnedData(None, 0, (), (), ())
    state = SimpleNamespace(view=IndexView("fresh", owned, None), status=200, calls=[],
                            data=body(release(SECOND, caa_id=None, dist=20), release(FIRST)))
    limiter = Limiter()

    def handle(request):
        state.calls.append(request)
        return httpx.Response(state.status, json=state.data)

    def fetch(color, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            return source.cover_releases(color, stream=client.stream, **kwargs)

    monkeypatch.setattr(api, "_CACHE", LayeredCache("test_cover_color", max_entries=2))
    monkeypatch.setattr(api, "cover_releases", fetch)
    monkeypatch.setattr(api, "LIMITER", limiter)
    monkeypatch.setattr(api, "owned_view", lambda _: state.view)
    monkeypatch.delenv("LISTENBRAINZ_TOKEN", raising=False)
    monkeypatch.setattr(main, "get_librarian", lambda: librarian)
    monkeypatch.setattr(main, "_AUTH_SECRET", b"cover-color-test-signing-secret")
    monkeypatch.setitem(main.app.dependency_overrides, get_librarian, lambda: librarian)
    with closing(TestClient(main.app, follow_redirects=False)) as client:
        yield SimpleNamespace(client=client, librarian=librarian, state=state)


def test_auth_validation_and_normalized_cache(cover_api):
    client = cover_api.client
    assert client.get(URL, params={"color": "3b82f6"}).status_code == 401
    sign_in(client)
    for params in ({}, {"color": ""}, {"color": "fff"}, {"color": "gggggg"},
                   {"color": "12/345"}, {"color": "##3b82f6"}, {"color": "３b82f6"},
                   {"color": "3b82f6", "count": 0}, {"color": "3b82f6", "count": 26}):
        assert client.get(URL, params=params).status_code == 422
    assert cover_api.state.calls == []

    response = client.get(URL, params={"color": " #3B82F6 ", "count": 1})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["state"] == "ready" and result["color"] == "3b82f6"
    assert result["total_count"] == 2 and len(result["items"]) == 1
    assert result["items"][0]["release_mbid"] == FIRST

    items = client.get(URL, params={"color": "3b82f6"}).json()["items"]
    assert [item["release_mbid"] for item in items] == [FIRST, SECOND]
    assert items[1]["cover_url"] is None
    assert len(cover_api.state.calls) == 1
    client.get(URL, params={"color": "000000"})
    client.get(URL, params={"color": "ffffff"})
    client.get(URL, params={"color": "3b82f6"})
    assert len(cover_api.state.calls) == 4


def test_ownership_uses_current_index_on_cache_hits(cover_api):
    client, state = cover_api.client, cover_api.state
    sign_in(client)
    state.data = body(
        release(FIRST, release_name="Provider title"),
        release(SECOND, release_name="Untagged"),
        release(THIRD, release_name="Conflict"),
        release("a1000000-0000-4000-8000-000000000004", release_name="Ambiguous"),
    )
    params = {"color": "3b82f6"}
    assert all(item["owned"] is False for item in client.get(URL, params=params).json()["items"])

    albums = (
        {"id": "z", "release_mbid": FIRST},
        {"id": "a", "release_mbid": FIRST.upper(), "artist_key": "local artist", "name_key": "local title"},
        {"id": "b", "artist": "Artist", "name": "Untagged"},
        {"id": "c", "artist": "Artist", "name": "Conflict", "release_mbid": FIRST},
        {"id": "d", "artist": "Artist", "name": "Ambiguous"},
        {"id": "e", "artist": "The Artist", "name": "Ambiguous"},
    )
    state.view = IndexView("stale", OwnedData(None, 0, (), albums, ()), None)
    result = client.get(URL, params=params).json()
    items = result["items"]
    assert result["index_state"] == "stale"
    assert [(item["owned"], item["album_id"]) for item in items] == [
        (True, "a"), (True, "b"), (False, None), (False, None),
    ]
    assert (items[0]["artist_key"], items[0]["album_key"]) == ("local artist", "local title")

    state.view = IndexView("building", None, None)
    items = client.get(URL, params=params).json()["items"]
    assert all(item["owned"] is None and item["album_id"] is None for item in items)
    assert len(state.calls) == 1


@pytest.mark.parametrize(("status", "payload"), [(429, body()), (503, body()), (200, {})])
def test_provider_failure_can_retry_and_empty_success_is_cached(cover_api, status, payload):
    client, state = cover_api.client, cover_api.state
    sign_in(client)
    params = {"color": "3b82f6"}
    state.status, state.data = status, payload
    failed = client.get(URL, params=params)
    assert failed.status_code == 200 and failed.json()["state"] == "unavailable"
    state.status, state.data = 200, body()
    assert client.get(URL, params=params).json()["state"] == "empty"
    assert client.get(URL, params=params).json()["items"] == []
    assert len(state.calls) == 2


def test_unconfigured_skips_provider(cover_api):
    client = cover_api.client
    sign_in(client)
    for setting in ("listenbrainz_username", "listenbrainz_token"):
        value = cover_api.librarian.settings.pop(setting)
        assert client.get(URL, params={"color": "3b82f6"}).json()["state"] == "unconfigured"
        cover_api.librarian.settings[setting] = value
    assert cover_api.state.calls == []
