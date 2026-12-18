import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import radio
from integrations.radio import logos
from integrations.radio import now as radio_now
from integrations.radio.listening import ListenTracker
from integrations.radio.now import NowHolder
from integrations.radio.tile import tile_png
from app.api.dependencies import get_librarian
from app.security.app_login_middleware import create_app_login_middleware
from tests.test_radio_icy import block


class Clock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now


class FakeLibrarian:
    def __init__(self, data_dir):
        self.DATA_DIR = Path(data_dir)
        self.api_call = mock.Mock()
        self.acquisition_runtime = mock.Mock()


class Chunks(httpx.AsyncByteStream):
    """A streamed body, as a real station sends it (a plain ``content=`` is marked as read)."""

    def __init__(self, data, size=5):
        self.parts = [data[i:i + size] for i in range(0, len(data), size)]

    async def __aiter__(self):
        for part in self.parts:
            yield part


def upstream_stream(metaint=8):
    return (b"A" * metaint + block("StreamTitle='Pink Floyd - Time';") + b"B" * metaint)


class RadioRouteTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        radio._STORES.clear()
        self.now = NowHolder()
        self.now_patch = mock.patch.object(radio_now, "NOW", self.now)
        self.now_patch.start()
        self.librarian = FakeLibrarian(self.dir.name)
        self.client = self.make_client(gated=False)
        self.gated = self.make_client(gated=True)
        self.store = radio.get_store(self.librarian)
        self.store.save_station("1", "tok", "Rock FM", "http://rock.example/live")

    def test_station_writes_require_a_session(self):
        path = "/api/radio/stations/1"
        self.assertEqual(self.gated.put(path, json={}).status_code, 401)
        self.assertEqual(self.gated.delete(path).status_code, 401)
        self.librarian.api_call.assert_not_called()

    def make_client(self, gated):
        app = FastAPI()
        if gated:
            app.middleware("http")(create_app_login_middleware(
                auth_configured=lambda: True, session_username=lambda token: None, cookie_name="c"))
        app.include_router(radio.router)
        app.dependency_overrides[get_librarian] = lambda: self.librarian
        return TestClient(app)

    def test_app_address_is_saved_and_read_back(self):
        self.librarian.api_call.return_value = {}
        saved = self.client.put("/api/radio/settings", json={"app_url": "http://box.tailnet.ts.net:8000/"})
        self.assertEqual(saved.json(), {"app_url": "http://box.tailnet.ts.net:8000", "moved": 0})
        self.assertEqual(self.client.get("/api/radio/settings").json(), {"app_url": "http://box.tailnet.ts.net:8000"})
        self.assertEqual(self.client.put("/api/radio/settings", json={"app_url": "ftp://x"}).status_code, 400)

    def tearDown(self):
        radio.client_factory = httpx.AsyncClient
        radio._STORES.clear()
        self.now_patch.stop()
        self.dir.cleanup()

    def serve(self, handler):
        radio.client_factory = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw)

    def ok_handler(self, request):
        self.seen_headers = request.headers
        return httpx.Response(200, stream=Chunks(upstream_stream()),
                              headers={"content-type": "audio/mpeg", "icy-metaint": "8", "icy-name": "Rock FM"})

    def test_stream_needs_no_session_but_api_does(self):
        self.serve(self.ok_handler)
        self.assertEqual(self.gated.get("/radio/stream/tok").status_code, 200)
        self.assertEqual(self.gated.get("/api/radio/plays").status_code, 401)

    def test_unknown_token_is_404(self):
        self.assertEqual(self.client.get("/radio/stream/nope").status_code, 404)

    def test_client_without_metadata_gets_audio_only_and_the_title_is_logged(self):
        self.serve(self.ok_handler)
        calls = []

        def clock():
            # The song starts at 100 s; every later reading is 200 s (a 100 s listen).
            calls.append(None)
            return 100.0 if len(calls) == 1 else 200.0
        real = radio.ListenTracker
        with mock.patch.object(radio, "ListenTracker",
                               lambda *a, **kw: real(*a, clock=clock, **kw)):
            response = self.client.get("/radio/stream/tok")
        self.assertEqual(response.content, b"A" * 8 + b"B" * 8)
        self.assertNotIn("icy-metaint", response.headers)
        self.assertEqual(self.seen_headers["icy-metadata"], "1")
        plays = self.store.list_plays()
        self.assertEqual([(p["artist"], p["title"], p["station_name"]) for p in plays],
                         [("Pink Floyd", "Time", "Rock FM")])

    def test_client_asking_for_metadata_gets_the_stream_untouched(self):
        self.serve(self.ok_handler)
        response = self.client.get("/radio/stream/tok", headers={"Icy-MetaData": "1"})
        self.assertEqual(response.content, upstream_stream())
        self.assertEqual(response.headers["icy-metaint"], "8")

    def test_playlist_or_error_upstream_is_refused(self):
        for status, kind in ((200, "audio/x-mpegurl"), (200, "text/html"), (404, "audio/mpeg")):
            self.serve(lambda request, s=status, k=kind: httpx.Response(s, stream=Chunks(b"x"), headers={"content-type": k}))
            self.assertEqual(self.client.get("/radio/stream/tok").status_code, 502, (status, kind))

    def test_unreachable_upstream_is_502(self):
        def boom(request):
            raise httpx.ConnectError("down")
        self.serve(boom)
        self.assertEqual(self.client.get("/radio/stream/tok").status_code, 502)

    def logged_play(self, artist="Pink Floyd", title="Time"):
        return self.store.record_play("1", "Rock FM", f"{artist} - {title}", artist, title, 90)

    def test_get_reuses_now_playing_album_without_provider_retry(self):
        play = self.logged_play()
        self.now.remember_resolved_album("1", "Pink Floyd - Time", "Dark Side")
        with mock.patch.object(radio, "lookup_recording_album") as lookup, \
                mock.patch.object(radio.track_service, "request_track",
                                  return_value={"ok": True, "status": "downloading"}) as request:
            body = self.client.post(f"/api/radio/plays/{play}/get").json()
        lookup.assert_not_called()
        self.assertTrue(body["ok"])
        self.assertEqual(request.call_args.args[2], "Dark Side")
        self.assertEqual(self.store.get_play(play)["album"], "Dark Side")

    def test_get_looks_up_the_album_once_and_hands_the_song_to_the_track_get(self):
        play = self.logged_play()
        self.now.remember_resolved_album("1", "Another Song", "Wrong Album")
        with mock.patch.object(radio, "lookup_recording_album",
                               return_value={"album": "The Dark Side of the Moon", "year": 1973}) as lookup, \
                mock.patch.object(radio.track_service, "request_track",
                                  return_value={"ok": True, "status": "downloading"}) as request:
            body = self.client.post(f"/api/radio/plays/{play}/get").json()
            self.client.post(f"/api/radio/plays/{play}/get")
        self.assertTrue(body["ok"])
        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(request.call_args.args[1:], (
            "Pink Floyd", "The Dark Side of the Moon", "Time", None, 1973, None))
        self.assertEqual(self.store.get_play(play)["grabbed"], 1)

    def test_heard_list_marks_songs_already_in_the_library_once_per_song(self):
        from integrations.radio import library_match
        owned_cache = library_match.OwnedCache()
        play = self.logged_play()
        self.store.record_play("1", "Rock FM", "Jingle", None, "Jingle", 90)
        self.librarian.api_call.return_value = {"searchResult3": {"song": [
            {"artist": "Pink Floyd", "title": "Time", "coverArt": "x"}]}}
        with mock.patch.object(library_match, "OWNED", owned_cache):
            first = self.client.get("/api/radio/plays").json()["items"]
            self.client.get("/api/radio/plays")
        by_title = {row["title"]: row for row in first}
        self.assertTrue(by_title["Time"]["in_library"])
        self.assertEqual(by_title["Time"]["id"], play)
        self.assertFalse(by_title["Jingle"]["in_library"])
        self.assertEqual(self.librarian.api_call.call_count, 1)

    def test_heard_list_survives_a_failed_library_search_and_retries_it(self):
        from integrations.radio import library_match
        owned_cache = library_match.OwnedCache()
        self.logged_play()
        self.librarian.api_call.side_effect = RuntimeError("down")
        with mock.patch.object(library_match, "OWNED", owned_cache):
            self.assertFalse(self.client.get("/api/radio/plays").json()["items"][0]["in_library"])
            self.librarian.api_call.side_effect = None
            self.librarian.api_call.return_value = {"searchResult3": {"song": [
                {"artist": "Pink Floyd", "title": "Time"}]}}
            self.assertTrue(self.client.get("/api/radio/plays").json()["items"][0]["in_library"])

    def test_clear_all_empties_the_log(self):
        self.logged_play()
        self.store.record_play("1", "Rock FM", "Jingle", None, "Jingle", 90)
        body = self.client.delete("/api/radio/plays").json()
        self.assertEqual(body, {"ok": True, "removed": 2})
        self.assertEqual(self.store.list_plays(), [])

    def test_get_without_artist_or_album_does_not_search(self):
        unnamed = self.store.record_play("1", "Rock FM", "Jingle", None, "Jingle", 90)
        play = self.logged_play()
        with mock.patch.object(radio, "lookup_recording_album", return_value=None), \
                mock.patch.object(radio.track_service, "request_track") as request:
            self.assertFalse(self.client.post(f"/api/radio/plays/{unnamed}/get").json()["ok"])
            self.assertFalse(self.client.post(f"/api/radio/plays/{play}/get").json()["ok"])
        request.assert_not_called()
        self.assertEqual(self.store.get_play(play)["grabbed"], 0)



ROWS = [{"id": "1", "name": "Rock FM", "streamUrl": "http://rock.example/live", "homepageUrl": ""}]


def navidrome(method, **params):
    if method == "getInternetRadioStations":
        return {"internetRadioStations": {"internetRadioStation": ROWS}}
    return {}


class StationFieldRouteTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        radio._STORES.clear()
        self.librarian = FakeLibrarian(self.dir.name)
        self.librarian.api_call = mock.Mock(side_effect=navidrome)
        self.store = radio.get_store(self.librarian)
        app = FastAPI()
        app.include_router(radio.router)
        app.dependency_overrides[get_librarian] = lambda: self.librarian
        self.client = TestClient(app)
        # No outside request is made by any route test; logos come from the generated tile.
        patcher = mock.patch.object(logos, "_find_remote", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.dir.cleanup()

    def test_update_and_delete_station_forward_the_selected_id(self):
        path = "/api/radio/stations/1"
        response = self.client.put(path, json={"name": "New FM", "stream_url": "https://new.example/live"})
        self.assertEqual(response.status_code, 200)
        self.librarian.api_call.assert_called_with("updateInternetRadioStation", id="1", name="New FM",
                                                  streamUrl="https://new.example/live", homepageUrl="")
        self.assertEqual(self.client.delete(path).status_code, 200)
        self.librarian.api_call.assert_called_with("deleteInternetRadioStation", id="1")

    def test_favourite_and_tags_are_saved_and_listed(self):
        self.assertEqual(self.client.put("/api/radio/stations/1/favourite", json={"favourite": True}).json(),
                         {"id": "1", "favourite": True})
        self.assertEqual(self.client.put("/api/radio/stations/1/tags", json={"tags": ["rock", "Rock"]}).json(),
                         {"id": "1", "tags": ["rock"]})
        row = self.client.get("/api/radio/stations").json()["items"][0]
        self.assertEqual((row["favourite"], row["tags"], row["logo_url"]),
                         (True, ["rock"], "/api/radio/stations/1/logo"))
        self.assertEqual(row["playable_url"], "http://rock.example/live")

    def test_bad_favourite_or_tags_are_400(self):
        self.assertEqual(self.client.put("/api/radio/stations/1/favourite", json={"favourite": "yes"}).status_code,
                         400)
        self.assertEqual(self.client.put("/api/radio/stations/1/tags", json={"tags": "rock"}).status_code, 400)
        self.assertEqual(self.client.put("/api/radio/stations/99/favourite", json={"favourite": True}).status_code,
                         400)

    def test_logo_without_a_found_image_is_the_generated_png_tile(self):
        for size in (128, 512):
            with self.subTest(size=size):
                response = self.client.get(f"/api/radio/stations/1/logo?size={size}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "image/png")
                self.assertEqual(response.content[:8], b"\x89PNG\r\n\x1a\n")
                self.assertIn("max-age", response.headers["cache-control"])
        self.assertEqual(self.client.get("/api/radio/stations/1/logo?size=100").status_code, 400)

    def test_logo_for_an_unknown_station_is_400_and_bad_ids_are_refused(self):
        self.assertEqual(self.client.get("/api/radio/stations/99/logo").status_code, 400)
        self.assertEqual(self.client.get("/api/radio/stations/..%2Fx/logo").status_code, 404)

    def test_owner_logo_is_stored_served_and_cleared(self):
        png = tile_png("Upload", 16)
        put = self.client.put("/api/radio/stations/1/logo", content=png,
                              headers={"content-type": "image/png"})
        self.assertEqual(put.json(), {"id": "1", "logo_url": "/api/radio/stations/1/logo", "source": "override"})
        got = self.client.get("/api/radio/stations/1/logo?size=512")
        self.assertEqual((got.headers["content-type"], got.content), ("image/png", png))
        self.assertEqual(self.client.delete("/api/radio/stations/1/logo").json()["ok"], True)
        self.assertIsNone(self.store.get_logo_state("1"))
        self.assertEqual(self.client.get("/api/radio/stations/1/logo").headers["content-type"], "image/png")

    def test_logo_upload_refuses_other_content_and_oversize_bodies(self):
        svg = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        self.assertEqual(self.client.put("/api/radio/stations/1/logo", content=svg).status_code, 400)
        too_big = b"\x89PNG\r\n\x1a\n" + b"0" * (logos.MAX_UPLOAD_BYTES + 1)
        self.assertEqual(self.client.put("/api/radio/stations/1/logo", content=too_big).status_code, 413)
        self.assertIsNone(self.store.get_logo_state("1"))


class NowRouteTests(unittest.TestCase):
    """GET /api/radio/stations/{id}/now and GET /api/radio/now (contract sections 3.2 and 3.3)."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        radio._STORES.clear()
        self.now = NowHolder(clock=lambda: 0.0)
        self.now_patch = mock.patch.object(radio_now, "NOW", self.now)
        self.now_patch.start()
        self.librarian = FakeLibrarian(self.dir.name)
        self.client = TestClient(self.make_app())
        self.store = radio.get_store(self.librarian)
        self.store.save_station("1", "tok", "Rock FM", "http://rock.example/live")
        self.clock = Clock()

    def tearDown(self):
        radio.client_factory = httpx.AsyncClient
        radio._STORES.clear()
        self.now_patch.stop()
        self.dir.cleanup()

    def make_app(self):
        app = FastAPI()
        app.include_router(radio.router)
        app.dependency_overrides[get_librarian] = lambda: self.librarian
        return app

    def listen(self, raw, seconds, has_metadata=True):
        tracker = ListenTracker(self.store, "1", "Rock FM", clock=self.clock,
                                holder=self.now, has_metadata=has_metadata)
        tracker.set_title(raw if has_metadata else None)
        self.clock.now += seconds
        tracker.tick()
        return tracker

    def library_has(self, *songs):
        self.librarian.api_call.side_effect = None
        self.librarian.api_call.return_value = {"searchResult3": {"song": list(songs)}}

    def test_nobody_listening_is_idle_and_makes_no_library_call(self):
        body = self.client.get("/api/radio/stations/1/now").json()
        self.assertEqual(body["state"], "idle")
        self.assertIsNone(body["play_id"])
        self.librarian.api_call.assert_not_called()

    def test_disabled_or_unknown_station_is_not_proxied(self):
        self.assertEqual(self.client.get("/api/radio/stations/9/now").json()["state"], "not_proxied")
        self.store.disable_station("1")
        self.assertEqual(self.client.get("/api/radio/stations/1/now").json()["state"], "not_proxied")

    def test_live_song_gets_a_play_id_after_thirty_seconds_and_a_library_match(self):
        self.library_has({"id": "s1", "artist": "Pink Floyd", "title": "Time", "coverArt": "al-42"})
        tracker = self.listen("Pink Floyd - Time", 29)
        self.assertIsNone(self.client.get("/api/radio/stations/1/now").json()["play_id"])
        self.clock.now += 1
        tracker.tick()
        body = self.client.get("/api/radio/stations/1/now").json()
        play = self.store.list_plays()[0]
        self.assertEqual(body, {"state": "ok", "raw_title": "Pink Floyd - Time", "artist": "Pink Floyd",
                                "title": "Time", "album": None, "play_id": play["id"], "in_library": True,
                                "cover_url": "/api/owned/artwork/al-42", "metadata_source": "icy"})

    def test_library_is_asked_once_per_song_not_per_request(self):
        self.library_has()
        self.listen("A - Song", 5)
        self.client.get("/api/radio/stations/1/now")
        self.client.get("/api/radio/stations/1/now")
        self.assertEqual(self.librarian.api_call.call_count, 1)
        self.assertEqual(self.librarian.api_call.call_args.args[0], "search3")

    def test_failed_library_lookup_is_not_in_library_and_is_retried(self):
        self.librarian.api_call.side_effect = RuntimeError("navidrome down")
        self.listen("A - Song", 5)
        first = self.client.get("/api/radio/stations/1/now").json()
        self.assertEqual((first["state"], first["in_library"], first["cover_url"]), ("ok", False, None))
        self.library_has({"id": "s1", "artist": "A", "title": "Song", "coverArt": "al-1"})
        second = self.client.get("/api/radio/stations/1/now").json()
        self.assertTrue(second["in_library"])

    def test_station_without_icy_titles_is_no_metadata(self):
        self.listen(None, 40, has_metadata=False)
        self.assertEqual(self.client.get("/api/radio/stations/1/now").json()["state"], "no_metadata")

    def test_title_without_artist_and_title_is_unparsed_and_not_looked_up(self):
        self.listen("Station jingle", 40)
        body = self.client.get("/api/radio/stations/1/now").json()
        self.assertEqual((body["state"], body["raw_title"], body["artist"]), ("unparsed", "Station jingle", None))
        self.librarian.api_call.assert_not_called()

    def test_relay_that_could_not_reach_the_station_says_unavailable(self):
        def boom(request):
            raise httpx.ConnectError("down")
        radio.client_factory = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(boom), **kw)
        app = self.make_app()
        self.assertEqual(TestClient(app).get("/radio/stream/tok").status_code, 502)
        self.assertEqual(self.client.get("/api/radio/stations/1/now").json()["state"], "unavailable")

    def test_all_stations_endpoint_lists_every_relayed_station(self):
        self.store.save_station("2", "tok2", "Jazz FM", "http://jazz.example/live")
        self.listen("A - Song", 35)
        items = self.client.get("/api/radio/now").json()["items"]
        by_id = {item["id"]: item for item in items}
        self.assertEqual(set(by_id), {"1", "2"})
        self.assertEqual(by_id["1"]["state"], "ok")
        self.assertIsNotNone(by_id["1"]["play_id"])
        self.assertEqual(by_id["2"]["state"], "idle")
        self.assertEqual(set(by_id["2"]), {"id", "state", "raw_title", "artist", "title", "album",
                                           "play_id", "in_library", "cover_url", "metadata_source"})

    def test_icy_only_station_resolves_album_in_background_once(self):
        import threading
        import time

        self.listen("Massive Attack - Teardrop", 10)
        done = threading.Event()

        def fake_lookup(artist, title):
            done.set()
            return {"album": "Mezzanine", "year": 1998}

        with mock.patch("app.api.radio.lookup_recording_album", side_effect=fake_lookup) as patched:
            first = self.client.get("/api/radio/stations/1/now").json()
            self.assertEqual(first["state"], "ok")
            self.assertTrue(done.wait(timeout=2.0))
            # Wait briefly for remember_resolved_album after fake_lookup returns.
            for _ in range(20):
                second = self.client.get("/api/radio/stations/1/now").json()
                if second["album"] == "Mezzanine":
                    break
                time.sleep(0.01)
            self.assertEqual(second["album"], "Mezzanine")
            self.assertEqual(patched.call_count, 1)

    def test_icy_album_lookup_retries_after_transient_error(self):
        import threading
        import time

        self.listen("Black Roots - Tribal war", 10)
        attempts = 0
        first_done = threading.Event()
        second_done = threading.Event()

        def flaky_lookup(artist, title):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first_done.set()
                raise RuntimeError("503")
            second_done.set()
            return {"album": "In session", "year": 1984}

        with mock.patch("app.api.radio.lookup_recording_album", side_effect=flaky_lookup):
            self.client.get("/api/radio/stations/1/now")
            self.assertTrue(first_done.wait(timeout=2.0))
            for _ in range(20):
                res = self.client.get("/api/radio/stations/1/now").json()
                if second_done.is_set() and res["album"] == "In session":
                    break
                time.sleep(0.01)
            self.assertTrue(second_done.wait(timeout=2.0))
            for _ in range(20):
                res = self.client.get("/api/radio/stations/1/now").json()
                if res["album"] == "In session":
                    break
                time.sleep(0.01)
            self.assertEqual(res["album"], "In session")
            self.assertEqual(attempts, 2)

    def test_metadata_url_persists_validates_and_clears(self):
        self.librarian.api_call.side_effect = lambda endpoint, **kw: (
            {"internetRadioStations": {"internetRadioStation": [
                {"id": "1", "name": "FIP", "streamUrl": "http://app/radio/stream/tok", "homepageUrl": ""},
            ]}}
            if endpoint == "getInternetRadioStations"
            else {}
        )
        with mock.patch("integrations.radio.safe_fetch.resolve_host", return_value=["93.184.216.34"]):
            res = self.client.put("/api/radio/stations/1", json={
                "name": "FIP",
                "stream_url": "https://icecast.radiofrance.fr/fip-hifi.aac",
                "homepage_url": "",
                "metadata_url": "https://www.radiofrance.fr/fip",
            })
            self.assertEqual(res.status_code, 200)
            listed = self.client.get("/api/radio/stations").json()["items"]
            self.assertEqual(listed[0]["metadata_url"], "https://www.radiofrance.fr/fip")

            # Omitting metadata_url keeps the saved value.
            res = self.client.put("/api/radio/stations/1", json={
                "name": "FIP",
                "stream_url": "https://icecast.radiofrance.fr/fip-hifi.aac",
                "homepage_url": "",
            })
            self.assertEqual(res.status_code, 200)
            self.assertEqual(self.store.get_metadata_url("1"), "https://www.radiofrance.fr/fip")

            # Clearing with blank string removes it.
            res = self.client.put("/api/radio/stations/1", json={
                "name": "FIP",
                "stream_url": "https://icecast.radiofrance.fr/fip-hifi.aac",
                "homepage_url": "",
                "metadata_url": "   ",
            })
            self.assertEqual(res.status_code, 200)
            self.assertIsNone(self.store.get_metadata_url("1"))

        # Private/loopback metadata_url is rejected.
        with mock.patch("integrations.radio.safe_fetch.resolve_host", return_value=["127.0.0.1"]):
            bad = self.client.put("/api/radio/stations/1", json={
                "name": "FIP",
                "stream_url": "https://icecast.radiofrance.fr/fip-hifi.aac",
                "homepage_url": "",
                "metadata_url": "http://127.0.0.1/feed.xml",
            })
            self.assertEqual(bad.status_code, 400)

    def test_external_feed_poller_feeds_tracker_now_and_proxied_cover(self):
        self.store.save_station("1", "tok", "FIP", "https://icecast.radiofrance.fr/fip-hifi.aac")
        self.library_has()
        png_bytes = tile_png("FIP", 128)
        fip_payload = (
            b'{"now":{"firstLine":{"title":"Breathe"},"secondLine":{"title":"Pink Floyd"},'
            b'"cover":"https://images.example/cover.png","endTime":2000}}'
        )

        def stream_handler(request):
            class _TwoChunks(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b"A" * 16
                    import asyncio
                    for _ in range(50):
                        if poller.cached("1") is not None:
                            break
                        await asyncio.sleep(0.01)
                    yield b"B" * 16

            return httpx.Response(200, stream=_TwoChunks(), headers={"content-type": "audio/aac"})

        def feed_handler(request):
            return httpx.Response(200, content=fip_payload, headers={"content-type": "application/json"})

        radio.client_factory = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(stream_handler), **kw)
        poller = radio.metadata_feed.MetadataFeedPoller(
            clock=self.clock,
            wall_clock=lambda: 1980.0,
            client=httpx.Client(transport=httpx.MockTransport(feed_handler)),
        )
        cover_cache = radio_now.LiveCoverCache(clock=self.clock)
        calls = []

        def listen_clock():
            calls.append(None)
            return 100.0 if len(calls) == 1 else 200.0

        real_tracker = radio.ListenTracker
        with mock.patch.object(radio, "FEED_POLLER", poller), \
                mock.patch.object(radio_now, "LIVE_COVERS", cover_cache), \
                mock.patch("integrations.radio.safe_fetch.resolve_host", return_value=["93.184.216.34"]), \
                mock.patch.object(radio, "ListenTracker",
                                  lambda *a, **kw: real_tracker(*a, clock=listen_clock, **kw)):
            response = TestClient(self.make_app()).get("/radio/stream/tok")
            self.assertEqual(response.status_code, 200)

            # Play was logged through the same ListenTracker pipeline.
            plays = self.store.list_plays()
            self.assertEqual([(p["artist"], p["title"]) for p in plays], [("Pink Floyd", "Breathe")])

            # While listening, /now returns metadata_source="auto" and a proxied cover_url.
            tracker = real_tracker(self.store, "1", "FIP", clock=self.clock, holder=self.now, has_metadata=False)
            tracker.set_title("Pink Floyd - Breathe", source="auto", cover_url="https://images.example/cover.png")
            now_body = self.client.get("/api/radio/stations/1/now").json()
            self.assertEqual(now_body["state"], "ok")
            self.assertEqual(now_body["metadata_source"], "auto")
            self.assertTrue(now_body["cover_url"].startswith("/api/radio/stations/1/now-cover?v="))
            self.assertNotIn("images.example", now_body["cover_url"])

            # /now-cover fetches once through safe_fetch.fetch_image and caches in memory.
            with mock.patch("integrations.radio.safe_fetch.fetch_image",
                            return_value=(png_bytes, "image/png")) as fetch_img:
                first = self.client.get(now_body["cover_url"])
                second = self.client.get(now_body["cover_url"])
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first.headers["content-type"], "image/png")
            self.assertEqual(first.content, png_bytes)
            self.assertEqual(second.status_code, 200)
            self.assertEqual(fetch_img.call_count, 1)

            # Unknown station or mismatched version returns 404.
            self.assertEqual(self.client.get("/api/radio/stations/999/now-cover").status_code, 404)
            self.assertEqual(self.client.get("/api/radio/stations/1/now-cover?v=wrong").status_code, 404)

    def test_radio_stream_does_not_block_on_slow_metadata_poll(self):
        import asyncio
        import threading

        self.store.save_station("1", "tok", "FIP", "https://icecast.radiofrance.fr/fip-hifi.aac")
        self.library_has()
        poll_started = threading.Event()
        release_poll = threading.Event()
        fip_payload = (
            b'{"now":{"firstLine":{"title":"Breathe"},"secondLine":{"title":"Pink Floyd"},'
            b'"cover":"https://images.example/cover.png","endTime":2000}}'
        )

        def feed_handler(request):
            poll_started.set()
            release_poll.wait(timeout=5.0)
            return httpx.Response(200, content=fip_payload, headers={"content-type": "application/json"})

        class _SlowStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"FIRST_AUDIO_CHUNK"
                # Wait until the test has verified the first chunk arrived while poll is still blocked.
                for _ in range(100):
                    if release_poll.is_set() and poller.cached("1") is not None:
                        break
                    await asyncio.sleep(0.01)
                yield b"SECOND_AUDIO_CHUNK"

        def stream_handler(request):
            return httpx.Response(200, stream=_SlowStream(), headers={"content-type": "audio/aac"})

        radio.client_factory = lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(stream_handler), **kw)
        poller = radio.metadata_feed.MetadataFeedPoller(
            clock=self.clock,
            wall_clock=lambda: 1980.0,
            client=httpx.Client(transport=httpx.MockTransport(feed_handler)),
        )
        with mock.patch.object(radio, "FEED_POLLER", poller), \
                mock.patch("integrations.radio.safe_fetch.resolve_host", return_value=["93.184.216.34"]):
            with TestClient(self.make_app()).stream("GET", "/radio/stream/tok") as response:
                self.assertEqual(response.status_code, 200)
                chunks = response.iter_bytes()
                first = next(chunks)
                self.assertEqual(first, b"FIRST_AUDIO_CHUNK")
                # Metadata poll is running in the background and has not blocked the first audio chunk.
                self.assertTrue(poll_started.wait(timeout=2.0))
                self.assertFalse(release_poll.is_set())
                release_poll.set()
                second = next(chunks)
                self.assertEqual(second, b"SECOND_AUDIO_CHUNK")
        self.assertIsNotNone(poller.cached("1"))
        self.assertEqual(poller.cached("1").raw_title, "Pink Floyd - Breathe")


if __name__ == "__main__":
    unittest.main()
