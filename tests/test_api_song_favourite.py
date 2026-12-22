"""HTTP contract of one song's favourite."""
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import song_favourite as route
from app.api.dependencies import get_librarian
from integrations.navidrome.client import NavidromeAPIError

URL = "/api/library/songs/s1/favourite"
FIXTURE = Path(__file__).parent / "fixtures" / "song_favourite.json"


class FakeLibrarian:
    def __init__(self):
        self.calls = []
        self.starred = False
        self.fail = {}

    def api_call(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            raise self.fail[method]
        if method == "getSong":
            if params["id"] != "s1":
                raise NavidromeAPIError(70, "Song not found")
            return {"song": {"id": "s1"} | ({"starred": "2026-12-01T10:00:00Z"} if self.starred else {})}
        self.starred = method == "star"
        return {"status": "ok"}


@pytest.fixture(name="librarian")
def _librarian():
    return FakeLibrarian()


@pytest.fixture(name="client")
def _client(librarian):
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[get_librarian] = lambda: librarian
    return TestClient(app)


def test_set_repeat_and_clear(client, librarian):
    assert client.get(URL).json() == {"id": "s1", "favourite": False}
    for choice in (True, True, False):
        assert client.put(URL, json={"favourite": choice}).json() == {"id": "s1", "favourite": choice}
        assert client.get(URL).json()["favourite"] is choice
    writes = [call for call in librarian.calls if call[0] != "getSong"]
    assert writes == [("star", {"id": "s1"}), ("star", {"id": "s1"}), ("unstar", {"id": "s1"})]


def test_the_answer_has_the_shape_of_the_fixture(client, librarian):
    librarian.starred = True
    assert client.get(URL).json() == json.loads(FIXTURE.read_text())


def test_an_unknown_song_is_404_and_nothing_is_written(client, librarian):
    assert client.get(URL.replace("s1", "no")).status_code == 404
    assert client.put(URL.replace("s1", "no"), json={"favourite": True}).status_code == 404
    assert {method for method, _ in librarian.calls} == {"getSong"}


@pytest.mark.parametrize("body", [{}, {"favourite": "yes"}, {"favourite": 1}, {"favourite": None}])
def test_a_body_that_is_not_a_boolean_is_refused(client, librarian, body):
    assert client.put(URL, json=body).status_code == 400
    assert not librarian.calls


@pytest.mark.parametrize("error", [OSError("down"), NavidromeAPIError(50, "not authorized")])
def test_no_success_that_navidrome_did_not_confirm(client, librarian, error):
    librarian.fail["star"] = error
    answer = client.put(URL, json={"favourite": True})
    assert answer.status_code == 502
    assert "authorized" not in answer.text and "down" not in answer.text
    assert client.get(URL).json()["favourite"] is False


def test_the_app_serves_the_routes_behind_sign_in():
    from app.main import app  # pylint: disable=import-outside-toplevel
    assert {"get", "put"} <= set(app.openapi()["paths"]["/api/library/songs/{song_id}/favourite"])
    client = TestClient(app)
    assert client.get(URL).status_code in (401, 403)
    assert client.put(URL, json={"favourite": True}).status_code in (401, 403)
