import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.artwork as artwork_routes
from app.api.dependencies import get_librarian
from intelligence.artwork import ArtworkService, ArtworkStore
from tests.test_intelligence_artwork_cache import FakeFetchers
from app.api.owned_artwork import router
from integrations.navidrome import client as navidrome_client


class FakeLibrarian:
    def _navidrome_config(self):
        return "http://navidrome:4533", "owner", "stub-secret"


class OwnedArtworkRouteTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_librarian] = lambda: FakeLibrarian()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = ArtworkService(ArtworkStore(Path(tmp.name)), FakeFetchers())
        self.addCleanup(self.service._pool.shutdown)
        app.dependency_overrides[artwork_routes.get_service] = lambda: self.service
        self.client = TestClient(app)

    def test_serves_the_image_with_private_cache_headers(self):
        with mock.patch.object(navidrome_client, "cover_art", return_value=("image/png", b"png-bytes")) as fetch:
            response = self.client.get("/api/owned/artwork/al-1", params={"size": "128"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"png-bytes")
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.headers["cache-control"], "private, max-age=3600, immutable")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[1:], ("al-1",))
        self.assertEqual(fetch.call_args.kwargs["size"], 128)

    def test_disc_covers_keep_distinct_cache_entries_and_accept_encoded_colons(self):
        url = "/api/owned/artwork/dc-box_1"
        with mock.patch.object(navidrome_client, "cover_art", side_effect=[
            ("image/jpeg", b"third"), ("image/jpeg", b"fourth"),
        ]) as fetch:
            self.assertEqual(self.client.get(url + ":3").content, b"third")
            self.assertEqual(self.client.get(url + "%3A4").content, b"fourth")
            self.assertEqual(self.client.get(url + "%3A3").content, b"third")
        self.assertEqual([call.args[1] for call in fetch.call_args_list], ["dc-box_1:3", "dc-box_1:4"])

    def test_disk_hit_and_conditional_request_do_not_call_navidrome(self):
        url = "/api/owned/artwork/al-1"
        with mock.patch.object(navidrome_client, "cover_art", return_value=("image/png", b"first")) as fetch:
            first = self.client.get(url)
            cached = self.client.get(url, params={"size": "300"})
            unchanged = self.client.get(url, headers={"If-None-Match": f'W/{first.headers["etag"]}'})
            self.assertEqual((cached.content, cached.headers["etag"]), (first.content, first.headers["etag"]))
            self.assertEqual((unchanged.status_code, unchanged.content), (304, b""))
            self.assertEqual(unchanged.headers["etag"], first.headers["etag"])
            fetch.assert_called_once()
            self.client.get(url, params={"size": "128"})
            self.assertEqual(fetch.call_count, 2)

    def test_expired_disk_entry_fetches_new_bytes_and_etag(self):
        url = "/api/owned/artwork/al-1"
        with mock.patch.object(navidrome_client, "cover_art", return_value=("image/png", b"first")) as fetch:
            first = self.client.get(url)
            cached = next(self.service.store.files.glob("nav-*-owned.png"))
            os.utime(cached, (1, 1))
            fetch.return_value = ("image/jpeg", b"updated")
            refreshed = self.client.get(url, headers={"If-None-Match": first.headers["etag"]})
            self.assertEqual((refreshed.status_code, refreshed.content), (200, b"updated"))
            self.assertNotEqual(refreshed.headers["etag"], first.headers["etag"])
            self.assertFalse(cached.exists())
            self.assertEqual(fetch.call_count, 2)

    def test_default_size_is_300(self):
        with mock.patch.object(navidrome_client, "cover_art", return_value=("image/jpeg", b"x")) as fetch:
            self.client.get("/api/owned/artwork/al-1")
        self.assertEqual(fetch.call_args.kwargs["size"], 300)

    def test_named_sizes_share_cache_entries_with_their_pixel_sizes(self):
        url = "/api/owned/artwork/al-1"
        with mock.patch.object(navidrome_client, "cover_art", return_value=("image/jpeg", b"cover")) as fetch:
            for name, pixels in (("thumb", 128), ("display", 400)):
                with self.subTest(size=name):
                    fetch.reset_mock()
                    named = self.client.get(url, params={"size": name})
                    numeric = self.client.get(url, params={"size": pixels})
                    self.assertEqual((named.status_code, numeric.status_code), (200, 200))
                    self.assertEqual(named.headers["etag"], numeric.headers["etag"])
                    fetch.assert_called_once()
                    self.assertEqual(fetch.call_args.kwargs["size"], pixels)

    def test_bad_id_or_size_is_400_and_never_calls_navidrome(self):
        with mock.patch.object(navidrome_client, "cover_art") as fetch:
            for invalid in ("bad%20id", "box:3", "dc-:3", "dc-box:0", "dc-box:-1", "dc-box:3:4", "dc-box:3x"):
                with self.subTest(invalid=invalid):
                    self.assertEqual(self.client.get("/api/owned/artwork/" + invalid).status_code, 400)
            self.assertEqual(self.client.get("/api/owned/artwork/al-1", params={"size": "32"}).status_code, 400)
            self.assertEqual(self.client.get("/api/owned/artwork/al-1", params={"size": "big"}).status_code, 400)
        fetch.assert_not_called()

    def test_missing_artwork_is_404(self):
        with mock.patch.object(navidrome_client, "cover_art",
                               side_effect=navidrome_client.CoverArtUnavailable("none")):
            self.assertEqual(self.client.get("/api/owned/artwork/al-1").status_code, 404)

    def test_unconfigured_navidrome_is_503_and_failures_are_502(self):
        with mock.patch.object(navidrome_client, "cover_art", side_effect=ValueError("no url")):
            self.assertEqual(self.client.get("/api/owned/artwork/al-1").status_code, 503)
        with mock.patch.object(navidrome_client, "cover_art", side_effect=RuntimeError("down")):
            response = self.client.get("/api/owned/artwork/al-1")
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("stub-secret", response.text)


if __name__ == "__main__":
    unittest.main()
