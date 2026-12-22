"""Draw rules and HTTP contract of ``GET /api/library/shuffle``."""
import random

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import library_shuffle as route
from app.api.dependencies import get_librarian
from discovery.search.index import IndexView, build_owned_data
from discovery.search.library_shuffle import shuffled_songs
from discovery.search.query import library_songs_page


def _owned(songs):
    return build_owned_data(
        generation=1, built_at=0, artists=[{"id": "ar1", "name": "The Band"}],
        albums=[{"id": "al1", "artist": "The Band", "artist_id": "ar1", "album": "One"}],
        songs=[{"id": f"s{n}", "title": f"Song {n}", "artist": "The Band", "albumId": "al1", "track": n} for n in range(songs)],
    )


def test_draws_different_songs_in_the_library_shape():
    data = _owned(30)
    rows, _, _ = library_songs_page(data, query="", sort="title", offset=0, limit=200, order="asc")
    by_id = {row["id"]: row for row in rows}
    drawn = shuffled_songs(data, 10, random.Random(1))
    assert len({song["id"] for song in drawn}) == 10
    assert all(song == by_id[song["id"]] and song["navidrome_id"] for song in drawn)
    assert [s["id"] for s in drawn] != [s["id"] for s in shuffled_songs(data, 10, random.Random(2))]


def test_a_small_library_gives_all_it_has():
    assert {s["id"] for s in shuffled_songs(_owned(3), 200, random.Random(1))} == {"s0", "s1", "s2"}
    assert not shuffled_songs(_owned(0), 200, random.Random(1))


@pytest.fixture(name="client")
def _client():
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[get_librarian] = object
    return TestClient(app)


def test_route(client, monkeypatch):
    monkeypatch.setattr(route, "owned_view", lambda _: IndexView("fresh", _owned(5), None))
    body = client.get("/api/library/shuffle?count=2").json()
    assert (len(body["items"]), body["index_state"], body["snapshot_at"]) == (2, "fresh", "1970-01-01T00:00:00Z")
    assert client.get("/api/library/shuffle?count=0").status_code == 422
    assert client.get("/api/library/shuffle?count=501").status_code == 422


def _genres():
    return build_owned_data(
        generation=1, built_at=0, artists=[{"id": "ar1", "name": "The Band"}],
        albums=[{"id": "al1", "artist": "The Band", "artist_id": "ar1", "album": "One", "genre": "Spiritual  Jazz"},
                {"id": "al2", "artist": "The Band", "artist_id": "ar1", "album": "Two", "genre": "Dub"},
                {"id": "al3", "artist": "The Band", "artist_id": "ar1", "album": "Three"}],
        songs=[{"id": f"{album}-{n}", "title": f"Song {n}", "artist": "The Band", "albumId": album, "track": n}
               for album in ("al1", "al2", "al3") for n in range(4)],
    )


def test_a_genre_draws_only_from_its_own_albums_and_says_which(client, monkeypatch):
    monkeypatch.setattr(route, "owned_view", lambda _: IndexView("fresh", _genres(), None))
    body = client.get("/api/library/shuffle", params={"genre": "spiritual JAZZ"}).json()
    assert ({s["id"] for s in body["items"]}, body["genre"]) == ({f"al1-{n}" for n in range(4)}, "spiritual jazz")
    none = client.get("/api/library/shuffle", params={"genre": "polka"}).json()
    assert (none["items"], none["genre"], none["index_state"]) == ([], "polka", "fresh")
    assert client.get("/api/library/shuffle").json()["genre"] is None
    assert client.get("/api/library/shuffle", params={"genre": "  "}).status_code == 422
    assert client.get("/api/library/shuffle", params={"genre": "a" * 101}).status_code == 422


def test_missing_index_is_not_an_empty_library(client, monkeypatch):
    monkeypatch.setattr(route, "owned_view", lambda _: IndexView("building", None, None))
    assert client.get("/api/library/shuffle").json() == {"items": [], "index_state": "building", "genre": None, "snapshot_at": None}


def test_the_app_serves_the_route():
    from app.main import app  # pylint: disable=import-outside-toplevel
    assert "/api/library/shuffle" in app.openapi()["paths"]
