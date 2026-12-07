"""Library artist ordering and counts from the saved all-time taste window."""

from contextlib import closing
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import library
from app.api.dependencies import get_librarian
from discovery.search.index import build_owned_data
from intelligence.store import open_store
from intelligence.taste.profiles import DAY
from intelligence.taste.refresh import refresh_taste


def test_play_count_sort_uses_saved_full_profile_and_stable_ties(tmp_path, monkeypatch):
    data = build_owned_data(
        artists=[{"id": "a", "name": "Aïwa"}, {"id": "b", "name": "Björk"},
                 {"id": "c", "name": "Cymande"}, {"id": "d", "name": "D'Angelo"}],
        albums=[], songs=[], generation=1, built_at=10,
    )
    monkeypatch.setattr(library, "owned_view", lambda _: SimpleNamespace(data=data, state="fresh"))
    app = FastAPI()
    app.include_router(library.router)
    app.dependency_overrides[get_librarian] = lambda: SimpleNamespace(DATA_DIR=tmp_path)
    client = TestClient(app)

    def page(**params):
        response = client.get("/api/library/artists", params={"sort": "play_count", **params})
        assert response.status_code == 200
        return response.json()

    def items(body):
        return [(item["id"], item["play_count"]) for item in body["items"]]

    assert items(page()) == [("a", 0), ("b", 0), ("c", 0), ("d", 0)]

    # Every owned credit is below the old ten-entry cutoff.
    credits = [f"Unowned {i}" for i in range(12) for _ in range(5)]
    credits += [" AIWA ", "Aïwa", "Bjork", "BJÖRK", "Cymande", "CYMANDE", "Cymande"]
    raw = [{"listened_at": DAY, "track_metadata": {"artist_name": credit}} for credit in credits]
    with closing(open_store(tmp_path / library.STORE_FILE)) as db:
        refresh_taste(db, read_listens=lambda: raw, clock=lambda: 2 * DAY)

    first = page(limit=2)
    assert items(first) == [("c", 3), ("a", 2)]
    assert first["total"] == 4
    assert items(page(limit=2, cursor=first["next_cursor"])) == [("b", 2), ("d", 0)]
    assert items(page(order="asc")) == [("d", 0), ("a", 2), ("b", 2), ("c", 3)]
    assert items(page(q="bjork")) == [("b", 2)]
    assert items(page(sort="name")) == [("a", 2), ("b", 2), ("c", 3), ("d", 0)]
