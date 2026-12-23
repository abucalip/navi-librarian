"""Counts and HTTP contract of ``GET /api/library/summary``."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import library_summary as route
from app.api.dependencies import get_librarian
from discovery.search.index import IndexView, build_owned_data
from discovery.search.library_summary import DAY_SECONDS, library_summary
from discovery.search.query import library_albums_page

NOW = datetime(2026, 12, 22, 12, tzinfo=timezone.utc).timestamp()
FIXTURE = Path(__file__).parent / "fixtures" / "library_summary.json"


def _iso(days_ago):
    return datetime.fromtimestamp(NOW - days_ago * DAY_SECONDS, tz=timezone.utc).isoformat()


def _owned(*albums):
    """Each album is ``(added days ago, [(plays, last played days ago), ...])``."""
    rows, songs = [], []
    for number, (added, tracks) in enumerate(albums):
        album_id = f"al{number}"
        rows.append({"id": album_id, "artist": "The Band", "artist_id": "ar1", "album": f"Album {number}",
                     "created": None if added is None else _iso(added)})
        for track, (plays, played) in enumerate(tracks, start=1):
            songs.append({"id": f"{album_id}-{track}", "title": f"Song {track}", "albumId": album_id, "track": track,
                          "playCount": plays, "played": None if played is None else _iso(played)})
    return build_owned_data(
        generation=1, built_at=NOW, artists=[{"id": "ar1", "name": "The Band"}], albums=rows, songs=songs,
    )


def test_counts_each_album_once():
    data = _owned(
        (5, [(3, 400), (1, 2)]),       # one old song, one played this week: not quiet
        (30, [(2, 400), (4, 366)]),    # quiet, and added on the 30-day edge
        (31, [(1, 365)]),              # exactly a year is not more than a year
        (900, [(0, None), (0, None)]),  # never played
        (None, [(2, None)]),           # played at an unknown time, added at an unknown time
    )
    assert library_summary(data, now=NOW) == {
        "albums": 5, "artists": 1, "added_30_days": 2,
        "played_30_days": 1, "played_6_months": 0, "played_year": 1,
        "not_played_for_year": 1, "never_played": 1, "last_played_unknown": 1,
    }


def test_the_shelf_counts_meet_at_their_limits_and_add_up():
    days = (0, 30, 30.5, 182, 182.5, 365, 365.5)
    counts = library_summary(_owned(*((900, [(1, day)]) for day in days), (900, [(0, None)]), (900, [(2, None)])), now=NOW)
    shelf = [counts[name] for name in ("played_30_days", "played_6_months", "played_year", "not_played_for_year")]
    assert shelf == [2, 2, 2, 1]
    assert sum(shelf) + counts["never_played"] + counts["last_played_unknown"] == counts["albums"]


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(route.router)
    app.dependency_overrides[get_librarian] = object
    monkeypatch.setattr(route.time, "time", lambda: NOW)
    return TestClient(app)


def test_route_matches_the_contract_fixture(client, monkeypatch):
    data = _owned((5, [(3, 2)]), (90, [(2, 400)]), (900, [(0, None)]))
    monkeypatch.setattr(route, "owned_view", lambda _: IndexView("fresh", data, None))
    response = client.get("/api/library/summary")
    assert response.status_code == 200
    assert response.json() == json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("state", ["building", "unavailable"])
def test_missing_index_is_not_an_empty_library(client, monkeypatch, state):
    monkeypatch.setattr(route, "owned_view", lambda _: IndexView(state, None, None))
    response = client.get("/api/library/summary")
    assert response.status_code == 200
    assert response.json() == {"summary": None, "index_state": state, "snapshot_at": None}


def test_the_app_serves_the_route():
    from app.main import app  # pylint: disable=import-outside-toplevel
    assert "/api/library/summary" in app.openapi()["paths"]


def test_library_album_rows_carry_the_release_group():
    """A client needs it to open the booklet of an owned album; an unknown one is null."""
    group = "11111111-1111-1111-1111-111111111111"
    data = build_owned_data(
        generation=1, built_at=NOW, artists=[],
        albums=[{"id": "al1", "artist": "A", "album": "One"}, {"id": "al2", "artist": "A", "album": "Two"}],
        songs=[], identities={"album:al1": {"release_group_mbid": group}},
    )
    items, _, _ = library_albums_page(data, query="", sort="name", offset=0, limit=10, order="asc")
    assert [item["release_group_mbid"] for item in items] == [group, None]
