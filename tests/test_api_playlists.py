"""General playlist routes tested through the Subsonic form-POST transport."""

from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main
from app.api.dependencies import get_librarian
from app.api.insights import STORE_FILE
from app.api.playlists import playlist_client, router
from app.security.app_login_middleware import create_app_login_middleware
from integrations.navidrome.playlists import PlaylistClient
from intelligence.store import ensure_store

URL = "/api/playlists"
CONFIG = ("https://navidrome.example", "listener", "secret")
TRACK = {
    "id": "one", "title": "One", "album": "Record", "artist": "Artist", "albumId": "album-id",
    "duration": 32, "bitRate": 950, "suffix": "flac", "samplingRate": 44100, "bitDepth": 16,
    "track": 3, "discNumber": 2,
}


def _reply(**payload):
    return httpx.Response(200, json={"subsonic-response": {"status": "ok", **payload}})


def _playlist(playlist_id, name, entries, owner=CONFIG[1]):
    return {
        "id": playlist_id, "name": name, "owner": owner, "public": False,
        "comment": "a note", "songCount": len(entries), "entry": entries,
        "duration": sum(entry.get("duration", 0) for entry in entries),
        "changed": "2026-12-06T12:34:56Z", "coverArt": "pl-cover_0123456789abcdef",
    }


class Navidrome:
    def __init__(self):
        self.rows = {"existing": _playlist("existing", "Existing playlist", [TRACK])}
        self.songs = {"one": TRACK, "two": {"id": "two", "title": "Two"}}
        self.calls = []
        self.unavailable = False
        self.keeps_visibility = False

    def handle(self, request):
        assert request.method == "POST"
        assert not request.url.query
        params = parse_qs(request.content.decode())
        assert params["u"] == [CONFIG[1]]
        assert "t" in params and "s" in params and "p" not in params
        method = request.url.path.rsplit("/", 1)[-1].removesuffix(".view")
        self.calls.append((method, params))
        if self.unavailable:
            raise httpx.ReadTimeout("hidden provider details", request=request)
        if method == "getPlaylists":
            return _reply(playlists={"playlist": [
                {key: value for key, value in row.items() if key != "entry"}
                for row in self.rows.values()
            ]})
        if method == "getPlaylist":
            row = self.rows.get(params["id"][0])
            return _reply(playlist=row) if row else _reply(status="failed", error={"code": 70})
        if method == "deletePlaylist":
            del self.rows[params["id"][0]]
            return _reply()

        playlist_id = params.get("playlistId", ["created"])[0]
        row = self.rows.get(playlist_id)
        if method == "createPlaylist":
            ids = params.get("songId", [])
            entries = [self.songs[song_id] for song_id in ids if song_id in self.songs]
            if row is None:
                row = _playlist(playlist_id, params["name"][0], entries)
            else:
                assert ids  # Navidrome leaves existing entries alone if there are no songId values.
                row.update(entry=entries, songCount=len(entries))
            self.rows[playlist_id] = row
            return _reply(playlist=row)

        assert method == "updatePlaylist"
        if "name" in params:
            row["name"] = params["name"][0]
        if "public" in params and not self.keeps_visibility:
            row["public"] = params["public"][0] == "true"
        if "songIndexToRemove" in params:
            indices = {int(index) for index in params["songIndexToRemove"]}
            entries = [entry for index, entry in enumerate(row["entry"]) if index not in indices]
            row.update(entry=entries, songCount=len(entries))
        return _reply()


@pytest.fixture
def playlist_api():
    server = Navidrome()
    provider = PlaylistClient(CONFIG, client_factory=lambda **kwargs: httpx.Client(
        transport=httpx.MockTransport(server.handle), **kwargs,
    ))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[playlist_client] = lambda: provider
    app.middleware("http")(create_app_login_middleware(
        auth_configured=lambda: True,
        session_username=lambda token: CONFIG[1] if token == "valid" else None,
        cookie_name="session",
    ))
    with TestClient(app, cookies={"session": "valid"}) as client:
        yield client, server


def test_list_and_detail_include_metadata_and_playback_fields(playlist_api):
    client, server = playlist_api
    listing = client.get(URL)
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "no-store"
    assert listing.json() == {"items": [{
        "id": "existing", "name": "Existing playlist", "owner": CONFIG[1], "comment": "a note",
        "public": False, "track_count": 1, "duration": 32, "changed": "2026-12-06T12:34:56Z",
        "artwork_url": "/api/owned/artwork/pl-cover_0123456789abcdef",
    }]}
    detail = client.get(f"{URL}/existing").json()
    assert detail == {**listing.json()["items"][0], "tracks": [{
        "id": "one", "navidrome_id": "one", "title": "One", "album": "Record", "artist": "Artist",
        "album_id": "album-id", "duration": 32, "bit_rate": 950, "suffix": "flac",
        "sampling_rate": 44100, "bit_depth": 16, "track_number": 3, "disc_number": 2,
        "artwork_url": "/api/owned/artwork/album-id",
    }]}
    assert [method for method, _ in server.calls] == ["getPlaylists", "getPlaylist"]


@pytest.mark.parametrize("track_ids", [None, ["two", "one", "two"]])
def test_create_returns_the_saved_order(playlist_api, track_ids):
    client, server = playlist_api
    body = {"name": "  My playlist  "}
    if track_ids is not None:
        body["track_ids"] = track_ids
    response = client.post(URL, json=body)
    assert response.status_code == 201
    playlist = response.json()
    assert playlist["name"] == "My playlist"
    assert [track["navidrome_id"] for track in playlist["tracks"]] == (track_ids or [])
    assert server.calls[0][0] == "createPlaylist"
    assert server.calls[0][1].get("songId", []) == (track_ids or [])


def test_patch_renames_replaces_and_clears_tracks(playlist_api):
    client, server = playlist_api
    path = f"{URL}/existing"
    assert client.patch(path, json={"name": "Renamed"}).json()["tracks"][0]["id"] == "one"
    for ids in (["one", "two", "two"], ["two", "one"], []):
        edited = client.patch(path, json={"name": "Changed", "track_ids": ids})
        assert edited.status_code == 200
        assert edited.json()["name"] == "Changed"
        assert [track["navidrome_id"] for track in edited.json()["tracks"]] == ids
    assert server.calls[-2][1]["songIndexToRemove"] == ["0", "1"]
    server.calls.clear()
    assert client.patch(path, json={"track_ids": []}).status_code == 200
    assert [method for method, _ in server.calls] == ["getPlaylist"]


def test_patch_changes_who_can_see_a_playlist_and_nothing_else(playlist_api):
    client, server = playlist_api
    path = f"{URL}/existing"
    before = client.get(path).json()
    shared = client.patch(path, json={"public": True})
    assert shared.status_code == 200
    assert shared.json() == {**before, "public": True}
    server.calls.clear()
    assert client.patch(path, json={"public": True}).status_code == 200
    assert [method for method, _ in server.calls] == ["getPlaylist"]
    assert client.patch(path, json={"public": False}).json() == before
    server.keeps_visibility = True
    assert client.patch(path, json={"public": True}).status_code == 502


def test_delete_removes_owned_playlist(playlist_api):
    client, _ = playlist_api
    path = f"{URL}/existing"
    response = client.delete(path)
    assert response.status_code == 204
    assert not response.content
    assert client.get(path).status_code == 404
    assert client.delete(path).status_code == 404
    assert client.get(URL).json() == {"items": []}


def test_foreign_playlist_can_be_read_but_not_modified(playlist_api):
    client, server = playlist_api
    server.rows["existing"].update(owner="someone-else", public=True)
    path = f"{URL}/existing"
    assert client.get(path).status_code == 200
    assert client.patch(path, json={"track_ids": []}).status_code == 403
    assert client.patch(path, json={"public": False}).status_code == 403
    assert client.delete(path).status_code == 403
    assert all(method == "getPlaylist" for method, _ in server.calls)


@pytest.mark.parametrize("body", [{}, {"name": " "}, {"name": None}, {"track_ids": None}, {"track_ids": [""]},
                                  {"public": None}, {"public": "yes"}])
def test_invalid_patch_never_reaches_navidrome(playlist_api, body):
    client, server = playlist_api
    assert client.patch(f"{URL}/existing", json=body).status_code == 422
    assert not server.calls


def test_unconfirmed_operations_report_fixed_errors(playlist_api):
    client, server = playlist_api
    path = f"{URL}/existing"
    assert client.patch(path, json={"track_ids": ["missing"]}).status_code == 502
    server.unavailable = True
    response = client.delete(path)
    assert response.status_code == 502
    assert response.json() == {"detail": "Navidrome did not confirm the playlist operation."}
    assert server.calls[-1][0] == "getPlaylist"


def test_session_required_before_writes(playlist_api):
    client, server = playlist_api
    client.cookies.clear()
    assert client.post(URL, json={"name": "Attempt"}).status_code == 401
    assert not server.calls


def test_unconfigured_navidrome_returns_service_unavailable():
    def no_config():
        raise ValueError("hidden config detail")

    class Librarian:
        _navidrome_config = staticmethod(no_config)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_librarian] = Librarian
    with TestClient(app) as client:
        response = client.get(URL)
    assert response.status_code == 503
    assert response.json() == {"detail": "Navidrome is not configured."}


def test_main_app_preserves_existing_playlist_routes(monkeypatch, tmp_path):
    ensure_store(tmp_path / STORE_FILE)

    class Librarian:
        DATA_DIR = tmp_path

        @staticmethod
        def _discovery_settings_read():
            return {}

    monkeypatch.setattr(main, "_auth_settings", lambda: {
        "app_auth_username": CONFIG[1], "app_auth_hash": "configured", "app_auth_salt": "configured",
    })
    monkeypatch.setattr(main, "_session_username", lambda token: CONFIG[1] if token == "valid" else None)
    monkeypatch.setitem(main.app.dependency_overrides, get_librarian, Librarian)
    monkeypatch.setitem(main.app.dependency_overrides, playlist_client, lambda: None)

    client = TestClient(main.app)
    try:
        assert client.get(URL).status_code == 401
        client.cookies.set(main.AUTH_COOKIE_NAME, "valid")
        assert client.get(f"{URL}/inbox").json()["state"] == "unconfigured"
        assert client.get(f"{URL}/smart").json()["playlists"] == []
    finally:
        client.close()
