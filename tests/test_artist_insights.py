"""Saved artist insights and the authenticated read-only route."""

from contextlib import closing
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import artist_insights
from app.api.dependencies import get_librarian
from app.security.app_login_middleware import create_app_login_middleware
from discovery.search.index import build_owned_data
from intelligence.api.artist_insights import build_artist_insights_body
from intelligence.store import open_store
from intelligence.taste.profiles import DAY
from intelligence.taste.refresh import refresh_taste

NOW = 1000 * DAY + 3600
URL = "/api/insights/artists/recent"
EMPTY = {"recent": [], "rediscover": [], "data_version": None}


def _listen(artist, days):
    return {"listened_at": NOW - days * DAY, "track_metadata": {"artist_name": artist}}


def _owned(names):
    return build_owned_data(
        artists=[{"id": str(i), "name": name} for i, name in enumerate(names)],
        albums=[], songs=[], generation=1, built_at=NOW,
    )


def test_refresh_persists_rankings_before_ownership_filter_and_get_is_read_only(tmp_path, monkeypatch):
    names = ["Aïwa", "Boundary", "Today", "Ambiguous", "Ambiguous"]
    data = _owned(names)
    raw = [_listen("AIWA", 190), _listen("Aïwa", 191), _listen("Boundary", 180),
           _listen("Today", 0), _listen("Today", 7), _listen("Today", -1), _listen("Ambiguous", 1)]
    raw.extend(_listen(f"Unowned {i}", 0.1) for i in range(25))
    raw.extend(_listen(f"Old unowned {i}", 200) for i in range(10) for _ in range(3))
    app = FastAPI()
    app.middleware("http")(create_app_login_middleware(
        auth_configured=lambda: True, session_username=lambda value: value, cookie_name="session",
    ))
    app.include_router(artist_insights.router)
    app.dependency_overrides[get_librarian] = lambda: SimpleNamespace(DATA_DIR=tmp_path)
    monkeypatch.setattr(artist_insights, "local_owned_view", lambda _: SimpleNamespace(data=data))

    with TestClient(app) as client:
        assert client.get(URL).status_code == 401
        client.cookies.set("session", "owner")
        assert client.get(URL).json() == EMPTY
        with closing(open_store(tmp_path / artist_insights.STORE_FILE)) as db:
            assert client.get(URL).json() == EMPTY
            assert refresh_taste(db, read_listens=lambda: raw, clock=lambda: NOW).state == "refreshed"

        response = client.get(URL)
        assert response.status_code == 200
        body = response.json()
        assert [entry["artist"] for entry in body["recent"]] == ["Today", "Boundary", "Aïwa"]
        assert body["recent"][0] == {
            "artist": "Today", "artist_id": "2", "last_listened_at": "1972-09-27T01:00:00Z", "listens_7d": 1,
        }
        assert body["rediscover"] == [{
            "artist": "Aïwa", "artist_id": "0", "last_listened_at": body["recent"][2]["last_listened_at"],
            "all_time_count": 2,
        }]
        assert body["data_version"]
        assert client.get(URL).json() == body

        monkeypatch.setattr(artist_insights, "local_owned_view", lambda _: SimpleNamespace(data=None))
        assert client.get(URL).json() == EMPTY


def test_limits_apply_after_filtering_and_stats_are_replaced_on_refresh():
    names = [f"Recent {i:02}" for i in range(21)] + [f"Older {i:02}" for i in range(9)]
    data = _owned(names)
    raw = [_listen(name, i / 21) for i, name in enumerate(names[:21])]
    raw += [_listen(name, 181 + i) for i, name in enumerate(names[21:]) for _ in range(i + 1)]
    with closing(open_store(":memory:")) as db:
        refresh_taste(db, read_listens=lambda: raw, clock=lambda: NOW)
        body = build_artist_insights_body(db, data)
        assert [item["artist"] for item in body["recent"]] == names[:20]
        assert [item["artist"] for item in body["rediscover"]] == names[:21:-1]

        next_run = NOW + 2 * 3600
        assert refresh_taste(db, read_listens=lambda: raw, clock=lambda: next_run).state == "unchanged"
        assert build_artist_insights_body(db, data) == body

        refresh_taste(db, read_listens=list, clock=lambda: next_run + 2 * 3600)
        assert build_artist_insights_body(db, data) == EMPTY
