"""Authenticated Fresh Releases API using the real cached LB reader."""

from contextlib import closing
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest

from app import main
from app.api import fresh_releases as api
from app.api.dependencies import get_librarian
from discovery.search.index import IndexView
from integrations.listenbrainz import fresh_releases as source
from test_api_playlist_inbox import FakeLibrarian, sign_in
from test_fresh_release_view import EMPTY, RELEASE, row
from test_listenbrainz_fresh_releases import Limiter, body

URL = "/api/discovery/fresh-releases"


@pytest.fixture
def releases(tmp_path, monkeypatch):
    librarian = FakeLibrarian(tmp_path)
    librarian.settings.update(listenbrainz_username="owner", listenbrainz_token="fixture-token")
    cache, calls = {}, []
    librarian._discovery_read_list = lambda key: {"payload": cache[key]} if key in cache else None
    librarian._discovery_write_list = cache.__setitem__
    librarian.discovery_get_list = lambda **kw: {"list": "new_releases", "items": [row()]}
    state = SimpleNamespace(view=IndexView("fresh", EMPTY, None), body=body(), status=200)

    def handle(request):
        calls.append(request)
        return httpx.Response(state.status, json=state.body)

    def fetch(*args, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            return source.fresh_releases(*args, **kwargs, client=client)

    monkeypatch.setattr(api, "fresh_releases", fetch)
    monkeypatch.setattr(api, "LIMITER", Limiter())
    monkeypatch.setattr(api, "owned_view", lambda _: state.view)
    monkeypatch.delenv("LISTENBRAINZ_TOKEN", raising=False)
    monkeypatch.setattr(main, "get_librarian", lambda: librarian)
    monkeypatch.setattr(main, "_AUTH_SECRET", b"fresh-releases-test-secret")
    monkeypatch.setitem(main.app.dependency_overrides, get_librarian, lambda: librarian)
    with closing(TestClient(main.app, follow_redirects=False)) as client:
        yield SimpleNamespace(client=client, librarian=librarian, cache=cache, calls=calls, state=state)


def test_auth_route_order_validation_and_filters(releases):
    assert releases.client.get(URL).status_code == 401
    sign_in(releases.client)
    for params in ({"view": "global"}, {"release_type": "Broadcast"}, {"count": 0}, {"count": 151}):
        assert releases.client.get(URL, params=params).status_code == 422
    assert not releases.calls
    response = releases.client.get(URL, params={"release_type": "Album", "count": 1})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["total_count"] == 2 and len(response.json()["items"]) == 1
    assert response.json()["index_state"] == "fresh"
    assert "fixture-token" not in response.text


def test_local_day_and_ownership_recomputed_on_cache_hits(releases, monkeypatch):
    class LocalDate(date):
        current = date(2026, 11, 19)

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(api, "date", LocalDate)
    first = releases.client
    sign_in(first)
    assert first.get(URL).json()["items"][0]["upcoming"] is True
    LocalDate.current = date(2026, 11, 20)
    response = first.get(URL).json()
    assert response["as_of"] == "2026-11-20"
    assert response["items"][0]["acquisition_available"] is True
    owned = replace(EMPTY, albums=({"id": "imported", "release_mbid": RELEASE},))
    releases.state.view = IndexView("stale", owned, None)
    response = first.get(URL).json()
    assert response["items"][0]["label"] == "Owned"
    assert response["items"][0]["album_id"] == "imported"
    assert response["index_state"] == "stale"
    releases.state.view = IndexView("building", None, None)
    assert first.get(URL).json()["items"][0]["owned"] is None
    assert len(releases.calls) == 1


@pytest.mark.parametrize("status", [429, 503])
def test_unavailable_preserves_musicbrainz_fallback(releases, status):
    sign_in(releases.client)
    releases.state.status = status
    response = releases.client.get(URL)
    assert response.status_code == 200 and response.json()["state"] == "unavailable"
    assert response.json()["items"] == [] and not releases.cache
    fallback = releases.client.get(response.json()["fallback"])
    assert fallback.status_code == 200 and fallback.json()["items"] == [row()]


def test_unconfigured_and_empty_states(releases):
    sign_in(releases.client)
    for missing in ("listenbrainz_token", "listenbrainz_username"):
        previous = releases.librarian.settings.pop(missing)
        assert releases.client.get(URL).json()["state"] == "unconfigured"
        releases.librarian.settings[missing] = previous
    assert not releases.calls
    releases.state.body = {"payload": {"releases": []}}
    assert releases.client.get(URL).json()["state"] == "empty"
    assert releases.client.get(URL, params={"view": "upcoming"}).json()["total_count"] == 0
    assert len(releases.calls) == 1
