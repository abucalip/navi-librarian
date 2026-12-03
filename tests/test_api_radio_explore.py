"""Offline HTTP contracts for Explore and token-only preview playback."""
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import radio
from app.api.dependencies import get_librarian
from app.security.app_login_middleware import create_app_login_middleware
from integrations.radio import explore, explore_station, safe_fetch
from tests.test_api_radio_routes import Chunks

UID = "962cc6df-0601-11e8-ae97-52543be04c81"
BASE = "/api/radio/explore/"
FIXTURES = Path(__file__).resolve().parent / "fixtures/contract-fixtures/librarian"
STREAM = "https://radio.example/live"


@pytest.fixture
def api(tmp_path, monkeypatch):
    owned = []
    def nav(method, **params):
        if method == "createInternetRadioStation":
            owned.append(dict(params, id="17"))
            return {}
        if method == "updateInternetRadioStation":
            assert owned[0]["id"] == params["id"]
            owned[0].update(params)
            return {}
        assert method == "getInternetRadioStations"
        return {"internetRadioStations": {"internetRadioStation": owned}}

    def provider(request):
        endpoint = request.url.path.split("/json/")[1]
        row = dict(stationuuid=UID, url_resolved=STREAM, url="https://fallback.example/",
                   name="Example FM", codec="AAC", tags="ambient", bitrate=256)
        values = {"countries": [dict(name="France", iso_3166_1="FR", stationcount=4)],
                  "languages": [dict(name="French", iso_639="fr", stationcount=2)],
                  "tags": [dict(name="Ambient", stationcount=3)], "stats": {"stations": 4},
                  "stations/search": [row], f"stations/byuuid/{UID}": [row], f"url/{UID}": {}}
        return httpx.Response(200, json=values[endpoint])

    app = FastAPI()
    app.middleware("http")(create_app_login_middleware(auth_configured=lambda: True,
                            session_username=lambda cookie: cookie == "ok", cookie_name="session"))
    app.include_router(radio.router)
    app.dependency_overrides[get_librarian] = lambda: SimpleNamespace(DATA_DIR=tmp_path, api_call=nav)
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        monkeypatch.setattr(radio, "directory", explore.Directory(client))
        monkeypatch.setattr(safe_fetch, "resolve_host", lambda host: ["1.1.1.1"])
        with TestClient(app, cookies={"session": "ok"}) as browser:
            yield browser


def contract(name, body):
    path = FIXTURES / f"radio_explore_{name}.json"
    assert json.loads(path.read_text())["response"]["body"] == body


def test_directory_and_add_contracts(api):
    for endpoint in ("hub", "facets", "search"):
        contract(endpoint, api.get(BASE + endpoint).json())
    for query in ("limit=51", "bitrate_min=100", "offset=-1", "sort=bad"):
        assert api.get(BASE + "search?" + query).status_code == 422
    for _ in range(2):
        contract("add", api.post(BASE + "add", json=dict(stationuuid=UID)).json())
    result = api.get(BASE + "search").json()["items"][0]
    assert result["already_added"] and result["owned_station_id"] == "17"
    assert api.get(BASE + "logo/" + UID).headers["content-type"] == "image/png"


@pytest.mark.parametrize("private", [False, True])
def test_preview_redirect(api, monkeypatch, private):
    issued = api.post(BASE + "preview", json=dict(stationuuid=UID)).json()
    url = issued["preview_url"]
    contract("preview", dict(issued, preview_url=url.replace(url.split("/")[-1], "example")))
    hosts = []
    def resolve(host):
        hosts.append(host)
        return ["127.0.0.1" if private and host == "next.example" else "1.1.1.1"]
    monkeypatch.setattr(safe_fetch, "resolve_host", resolve)
    requests = []
    def upstream(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": "https://next.example/music"})
        return httpx.Response(200, headers={"content-type": "audio/aac", "icy-metaint": "3"},
                              stream=Chunks(b"abc\x00def"))
    monkeypatch.setattr(radio, "client_factory", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(upstream), **kw))
    api.cookies.clear()
    assert api.get(BASE + "facets").status_code == 401
    result = api.get(url)
    assert hosts == ["radio.example", "next.example"]
    if private:
        assert result.status_code == 502 and len(requests) == 1
    else:
        assert result.content == b"abcdef"
        assert result.headers["X-Discair-Icy-Metaint"] == "1"
        assert requests[1].url.host == "1.1.1.1"
        assert requests[1].headers["host"] == "next.example"


def test_private_source_refused(api, monkeypatch):
    monkeypatch.setattr(safe_fetch, "resolve_host", lambda _: ["127.0.0.1"])
    for endpoint in ("preview", "add"):
        assert api.post(BASE + endpoint, json=dict(stationuuid=UID)).status_code == 400


def test_token_eviction_and_expiry():
    now = [0]
    tokens = explore_station.PreviewTokens(lambda: now[0])
    issued = [tokens.issue(UID, STREAM) for _ in range(33)]
    assert tokens.resolve(issued[0]) is None
    assert tokens.resolve(issued[1]) == STREAM
    now[0] = 900
    assert tokens.resolve(issued[-1]) is None

def test_added_station_can_enable_relay(api, monkeypatch):
    api.put("/api/radio/settings", json={"app_url": "https://discair.example"})
    result = api.post(BASE + "add", json=dict(stationuuid=UID, auto_tag=False, tags=["Local"])).json()
    assert result["relay_enabled"] and result["relay_note"] is None
    assert result["station"]["tags"] == ["Local"]
    station, = api.get("/api/radio/stations").json()["items"]
    assert station["proxied"] and station["stream_url"] == STREAM
    assert api.get(BASE + "search").json()["items"][0]["already_added"]

    monkeypatch.setattr(safe_fetch, "resolve_host", lambda _: ["127.0.0.1"])
    path = station["playable_url"].removeprefix("https://discair.example")
    assert api.get(path).status_code == 502
