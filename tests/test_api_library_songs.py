"""HTTP contract for the owned Songs table."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import library
from app.api.dependencies import get_librarian
from discovery.search.index import IndexView, build_owned_data

SONGS_URL = "/api/library/songs"


@pytest.fixture
def client(monkeypatch):
    data = build_owned_data(
        generation=1, built_at=0,
        artists=[{"id": "ar1", "name": "The Band"}],
        albums=[{"id": "al1", "artist": "Various Artists", "album": "Mélange"}],
        songs=[
            {"id": "s3", "title": "Écho", "artist": "The Band", "artistId": "ar1",
             "album": "Mélange", "albumId": "al1"},
            {"id": "s2", "title": "Last", "artist": "Ash", "album": "Zulu",
             "year": 2020, "created": "2025-01-01T01:00:00+02:00"},
            {"id": "s1", "title": "Écho", "artist": "The Band", "artistId": "ar1",
             "album": "Mélange", "albumId": "al1", "year": 2000, "created": "2025-01-01T00:00:00Z",
             "duration": 284, "track": 3, "discNumber": 2, "bitRate": 1411, "suffix": "flac",
             "samplingRate": 44100, "bitDepth": 16},
        ],
    )
    monkeypatch.setattr(library, "owned_view", lambda _: IndexView("fresh", data, None))
    app = FastAPI()
    app.include_router(library.router)
    app.dependency_overrides[get_librarian] = object
    return TestClient(app)


def test_playback_ready_page_and_stable_continuation(client):
    first = client.get(SONGS_URL, params={"q": "echo", "limit": 1})
    assert first.status_code == 200
    body = first.json()
    assert body["total"] == 2
    assert body["index_state"] == "fresh"
    assert body["snapshot_at"] == "1970-01-01T00:00:00Z"
    assert body["items"] == [{
        "id": "s1", "navidrome_id": "s1", "title": "Écho", "artist": "The Band",
        "artist_key": "band", "album": "Mélange", "album_key": "melange", "album_id": "al1",
        "album_artist_key": "various artists", "duration": 284, "bit_rate": 1411, "suffix": "flac",
        "sampling_rate": 44100, "bit_depth": 16, "track_number": 3, "disc_number": 2,
        "artwork_url": "/api/owned/artwork/al1", "year": 2000, "added": "2025-01-01T00:00:00+00:00",
    }]

    second = client.get(SONGS_URL, params={"q": "ÉCHO", "cursor": body["next_cursor"], "limit": 2}).json()
    assert second["total"] == 2
    assert second["next_cursor"] is None
    assert [item["navidrome_id"] for item in second["items"]] == ["s3"]
    assert second["items"][0]["disc_number"] == 1
    assert second["items"][0]["added"] is None


@pytest.mark.parametrize(("sort", "order", "expected"), [
    ("title", None, ["s1", "s3", "s2"]),
    ("artist", None, ["s2", "s1", "s3"]),
    ("album", None, ["s1", "s3", "s2"]),
    ("added", None, ["s1", "s2", "s3"]),
    ("added", "asc", ["s2", "s1", "s3"]),
    ("year", None, ["s2", "s1", "s3"]),
    ("year", "asc", ["s1", "s2", "s3"]),
])
def test_sorts(client, sort, order, expected):
    params = {"sort": sort}
    if order is not None:
        params["order"] = order
    assert [item["id"] for item in client.get(SONGS_URL, params=params).json()["items"]] == expected


@pytest.mark.parametrize(("query", "expected"), [("MELANGE", 2), ("the band", 2), ("The Band Écho", 2), ("nobody", 0)])
def test_query_filters_before_counting(client, query, expected):
    body = client.get(SONGS_URL, params={"q": query, "limit": 1}).json()
    assert body["total"] == expected
    assert len(body["items"]) == min(expected, 1)


@pytest.mark.parametrize("params", [
    {"sort": "name"}, {"order": "up"}, {"limit": "0"}, {"limit": "201"}, {"limit": "one"}, {"cursor": "%%%"},
])
def test_invalid_parameters(client, params):
    assert client.get(SONGS_URL, params=params).status_code == 400


def test_cursor_is_bound_to_collection_filter_sort_and_order(client):
    params = {"sort": "artist", "limit": 1}
    cursor = client.get(SONGS_URL, params=params).json()["next_cursor"]
    for overrides in ({"q": "echo"}, {"sort": "album"}, {"order": "desc"}):
        assert client.get(SONGS_URL, params={**params, "cursor": cursor, **overrides}).status_code == 400
    assert client.get(SONGS_URL, params={**params, "cursor": cursor + "%%%%"}).status_code == 400
    assert client.get("/api/library/albums", params={**params, "cursor": cursor}).status_code == 400


@pytest.mark.parametrize("state", ["building", "unavailable"])
def test_missing_index(client, monkeypatch, state):
    monkeypatch.setattr(library, "owned_view", lambda _: IndexView(state, None, None))
    response = client.get(SONGS_URL)
    assert response.status_code == 200
    assert response.json() == {
        "items": [], "next_cursor": None, "total": None, "index_state": state, "snapshot_at": None,
    }
