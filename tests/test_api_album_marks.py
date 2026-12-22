"""HTTP contract of the album marks routes: the favourite and the song ratings."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import album_marks as route
from app.api.dependencies import get_librarian
from integrations.navidrome.client import NavidromeAPIError


class FakeLibrarian:
    def __init__(self):
        self.calls = []
        self.starred = False
        self.fail = {}

    def api_call(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            raise self.fail[method]
        if method == "getAlbum":
            if params["id"] != "al1":
                raise NavidromeAPIError(70, "Album not found")
            album = {"id": "al1", "song": [{"id": "s1", "userRating": 3}, {"id": "s2"}, {"id": "s3", "userRating": 0}]}
            return {"album": album | ({"starred": "2026-12-01T10:00:00Z"} if self.starred else {})}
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


def test_marks_leave_out_songs_with_no_rating(client):
    assert client.get("/api/library/albums/al1/marks").json() == {"id": "al1", "favourite": False, "ratings": {"s1": 3}}


def test_set_repeat_and_clear(client, librarian):
    for choice in (True, True, False):
        answer = client.put("/api/library/albums/al1/favourite", json={"favourite": choice})
        assert answer.json() == {"id": "al1", "favourite": choice}
        assert client.get("/api/library/albums/al1/marks").json()["favourite"] is choice
    writes = [call for call in librarian.calls if call[0] != "getAlbum"]
    assert writes == [("star", {"albumId": "al1"}), ("star", {"albumId": "al1"}), ("unstar", {"albumId": "al1"})]


def test_an_unknown_album_is_404_and_nothing_is_written(client, librarian):
    assert client.get("/api/library/albums/no/marks").status_code == 404
    assert client.put("/api/library/albums/no/favourite", json={"favourite": True}).status_code == 404
    assert {method for method, _ in librarian.calls} == {"getAlbum"}


@pytest.mark.parametrize("body", [{}, {"favourite": "yes"}, {"favourite": 1}, {"favourite": None}])
def test_a_body_that_is_not_a_boolean_is_refused(client, librarian, body):
    assert client.put("/api/library/albums/al1/favourite", json=body).status_code == 422
    assert not librarian.calls


@pytest.mark.parametrize("error", [OSError("down"), NavidromeAPIError(50, "not authorized")])
def test_no_success_that_navidrome_did_not_confirm(client, librarian, error):
    librarian.fail["star"] = error
    answer = client.put("/api/library/albums/al1/favourite", json={"favourite": True})
    assert answer.status_code == 502
    assert "authorized" not in answer.text and "down" not in answer.text
    assert client.get("/api/library/albums/al1/marks").json()["favourite"] is False


def test_the_app_serves_the_routes_behind_sign_in():
    from app.main import app  # pylint: disable=import-outside-toplevel
    paths = app.openapi()["paths"]
    assert "get" in paths["/api/library/albums/{album_id}/marks"]
    assert "put" in paths["/api/library/albums/{album_id}/favourite"]
