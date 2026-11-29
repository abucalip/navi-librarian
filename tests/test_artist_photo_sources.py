"""Tests for fallback artist photo sources (Deezer, Apple Music, Wikipedia) and owner photo choices."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import metadata
from app.services import artist_photo_sources


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._json


class _FakeLibrarian:
    def __init__(self, data_dir: Path):
        self.DATA_DIR = data_dir


class ArtistPhotoSourcesTests(unittest.TestCase):
    def test_parse_apple_artist_photo_from_serialized_server_data(self):
        payload = [
            {
                "data": {
                    "contentDescriptor": {
                        "kind": "artist",
                        "identifiers": {"storeAdamID": "12345"},
                    },
                    "title": "Boards of Canada",
                    "circleArtwork": {
                        "template": "https://is1-ssl.mzstatic.com/image/thumb/abc/{w}x{h}{c}.{f}"
                    },
                }
            }
        ]
        html = f'<script id="serialized-server-data">{json.dumps(payload)}</script>'
        url = artist_photo_sources.parse_apple_artist_photo(html, "Boards of Canada", artist_id=12345)
        self.assertEqual(url, "https://is1-ssl.mzstatic.com/image/thumb/abc/800x800cc.jpg")

    def test_parse_apple_artist_photo_falls_back_to_og_image_mzstatic(self):
        html = '<meta property="og:image" content="https://is1-ssl.mzstatic.com/image/thumb/photo.jpg">'
        url = artist_photo_sources.parse_apple_artist_photo(html, "Boards of Canada", artist_id=99999)
        self.assertEqual(url, "https://is1-ssl.mzstatic.com/image/thumb/photo.jpg")

    def test_parse_wikipedia_artist_photo_rejects_svg_and_accepts_raster(self):
        entities = [{"id": "Q1", "label": "Aphex Twin", "description": "British electronic musician"}]
        svg_summary = {
            "title": "Aphex Twin",
            "wikibase_item": "Q1",
            "extract": "Richard David James, better known as Aphex Twin, is a British musician.",
            "originalimage": {"source": "https://upload.wikimedia.org/logo.svg"},
            "thumbnail": {"source": "https://upload.wikimedia.org/thumb/aphex.jpg"},
        }
        result = artist_photo_sources.parse_wikipedia_artist_photo(svg_summary, entities, "Aphex Twin")
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "Wikipedia")
        self.assertEqual(result["artwork_url"], "https://upload.wikimedia.org/thumb/aphex.jpg")

    def test_fallback_order_deezer_then_apple_then_wikipedia(self):
        def fake_get(url, **kwargs):
            if "api.deezer.com" in url:
                return _FakeResponse(json_data={"data": []})
            if "itunes.apple.com" in url:
                return _FakeResponse(
                    json_data={"results": [{"wrapperType": "artist", "artistName": "Four Tet", "artistId": 42}]}
                )
            if "music.apple.com" in url:
                return _FakeResponse(
                    text='<meta property="og:image" content="https://is1-ssl.mzstatic.com/image/thumb/fourtet.jpg">'
                )
            return _FakeResponse(status_code=404)

        loaded = artist_photo_sources.load_artist_image(fake_get, "Four Tet")
        self.assertEqual(loaded.value["source"], "Apple Music")
        self.assertEqual(loaded.value["artwork_url"], "https://is1-ssl.mzstatic.com/image/thumb/fourtet.jpg")
        self.assertTrue(loaded.persist)

    def test_fallback_reaches_wikipedia_when_deezer_and_apple_miss(self):
        def fake_get(url, **kwargs):
            if "api.deezer.com" in url:
                return _FakeResponse(json_data={"data": []})
            if "itunes.apple.com" in url:
                return _FakeResponse(json_data={"results": []})
            if "wikidata.org" in url:
                return _FakeResponse(
                    json_data={"search": [{"id": "Q1", "label": "Burial", "description": "British electronic musician"}]}
                )
            if "en.wikipedia.org" in url:
                return _FakeResponse(
                    json_data={
                        "title": "Burial (musician)",
                        "wikibase_item": "Q1",
                        "extract": "William Emmanuel Bevan, known as Burial, is a British electronic musician.",
                        "originalimage": {"source": "https://upload.wikimedia.org/burial.jpg"},
                    }
                )
            return _FakeResponse(status_code=404)

        loaded = artist_photo_sources.load_artist_image(fake_get, "Burial")
        self.assertEqual(loaded.value["source"], "Wikipedia")
        self.assertEqual(loaded.value["artwork_url"], "https://upload.wikimedia.org/burial.jpg")

    def test_load_artist_image_options_collects_all_sources(self):
        def fake_get(url, **kwargs):
            if "api.deezer.com" in url:
                return _FakeResponse(
                    json_data={"data": [{"name": "Burial", "nb_fan": 100, "picture_xl": "https://cdn.deezer.com/b.jpg"}]}
                )
            if "itunes.apple.com" in url:
                return _FakeResponse(
                    json_data={"results": [{"wrapperType": "artist", "artistName": "Burial", "artistId": 7}]}
                )
            if "music.apple.com" in url:
                return _FakeResponse(
                    text='<meta property="og:image" content="https://is1-ssl.mzstatic.com/image/thumb/b.jpg">'
                )
            if "wikidata.org" in url:
                return _FakeResponse(
                    json_data={"search": [{"id": "Q1", "label": "Burial", "description": "British electronic musician"}]}
                )
            if "en.wikipedia.org" in url:
                return _FakeResponse(
                    json_data={
                        "title": "Burial",
                        "wikibase_item": "Q1",
                        "extract": "Burial is a British electronic musician.",
                        "originalimage": {"source": "https://upload.wikimedia.org/b.jpg"},
                    }
                )
            return _FakeResponse(status_code=404)

        options = artist_photo_sources.load_artist_image_options(fake_get, "Burial")
        self.assertEqual([item["source"] for item in options], ["Deezer", "Apple Music", "Wikipedia"])

    def test_apple_photo_picks_primary_exact_match_when_namesakes_exist(self):
        requested_urls = []

        def fake_get(url, **kwargs):
            requested_urls.append(url)
            if "itunes.apple.com" in url:
                return _FakeResponse(
                    json_data={
                        "results": [
                            {"wrapperType": "artist", "artistName": "Radiohead", "artistId": 657515},
                            {"wrapperType": "artist", "artistName": "Radio Head", "artistId": 1104137377},
                        ]
                    }
                )
            if "music.apple.com/us/artist/x/657515" in url:
                return _FakeResponse(
                    text='<meta property="og:image" content="https://is1-ssl.mzstatic.com/image/thumb/radiohead.jpg">'
                )
            return _FakeResponse(status_code=404)

        result, answered = artist_photo_sources.lookup_apple_artist_photo(fake_get, "Radiohead")
        self.assertTrue(answered)
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "Apple Music")
        self.assertEqual(result["artwork_url"], "https://is1-ssl.mzstatic.com/image/thumb/radiohead.jpg")
        self.assertTrue(any("657515" in u for u in requested_urls))

    def test_wikipedia_photo_resolves_disambiguated_enwiki_sitelink(self):
        def fake_get(url, **kwargs):
            params = kwargs.get("params") or {}
            if "wikidata.org" in url and params.get("action") == "wbsearchentities":
                return _FakeResponse(
                    json_data={
                        "search": [
                            {"id": "Q16511993", "label": "Queen", "description": "female monarch"},
                            {"id": "Q15862", "label": "Queen", "description": "British rock band"},
                        ]
                    }
                )
            if "wikidata.org" in url and params.get("action") == "wbgetentities":
                return _FakeResponse(
                    json_data={
                        "entities": {
                            "Q15862": {
                                "sitelinks": {"enwiki": {"title": "Queen (band)"}},
                            }
                        }
                    }
                )
            if url.endswith("/Queen"):
                return _FakeResponse(
                    json_data={
                        "title": "Queen",
                        "type": "disambiguation",
                        "wikibase_item": "Q16511993",
                        "extract": "Queen may refer to...",
                    }
                )
            if url.endswith("/Queen_%28band%29"):
                return _FakeResponse(
                    json_data={
                        "title": "Queen (band)",
                        "wikibase_item": "Q15862",
                        "extract": "Queen are a British rock band formed in London in 1970.",
                        "originalimage": {"source": "https://upload.wikimedia.org/queen_band.jpg"},
                    }
                )
            return _FakeResponse(status_code=404)

        result, answered = artist_photo_sources.lookup_wikipedia_artist_photo(fake_get, "Queen")
        self.assertTrue(answered)
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "Wikipedia")
        self.assertEqual(result["artwork_url"], "https://upload.wikimedia.org/queen_band.jpg")


class ArtistPhotoChoiceRouteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        fake_lib = _FakeLibrarian(Path(self._tmp.name))
        app = FastAPI()
        app.include_router(metadata.router)
        app.dependency_overrides[metadata.get_librarian] = lambda: fake_lib
        self.client = TestClient(app)

    def test_set_get_and_clear_artist_photo_choice(self):
        put = self.client.put(
            "/api/artist-image/choice",
            json={"name": "Burial", "artwork_url": "https://upload.wikimedia.org/burial.jpg", "source": "Wikipedia"},
        )
        self.assertEqual(put.status_code, 200)
        self.assertEqual(put.json()["source"], "Wikipedia")

        img = self.client.get("/api/artist-image", params={"name": "Burial"})
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img.json()["artwork_url"], "https://upload.wikimedia.org/burial.jpg")
        self.assertTrue(img.json()["chosen"])

        choices = self.client.get("/api/artist-image/choices")
        self.assertEqual(choices.status_code, 200)
        self.assertIn("burial", choices.json()["choices"])

        bad = self.client.put(
            "/api/artist-image/choice",
            json={"name": "Burial", "artwork_url": "http://insecure.example/x.jpg", "source": "Custom"},
        )
        self.assertEqual(bad.status_code, 400)

        deleted = self.client.delete("/api/artist-image/choice", params={"name": "Burial"})
        self.assertEqual(deleted.status_code, 200)
        self.assertIsNone(deleted.json()["artwork_url"])
        self.assertEqual(self.client.get("/api/artist-image/choices").json()["choices"], {})

    def test_options_route_returns_candidates_and_chosen(self):
        self.client.put(
            "/api/artist-image/choice",
            json={"name": "Burial", "artwork_url": "https://cdn.deezer.com/b.jpg", "source": "Deezer"},
        )
        fake_options = [
            {"source": "Deezer", "artwork_url": "https://cdn.deezer.com/b.jpg", "matched_artist": "Burial"},
            {"source": "Apple Music", "artwork_url": "https://is1-ssl.mzstatic.com/b.jpg", "matched_artist": "Burial"},
        ]
        with patch.object(artist_photo_sources, "load_artist_image_options", return_value=fake_options):
            resp = self.client.get("/api/artist-image/options", params={"name": "Burial"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["chosen"]["source"], "Deezer")
        self.assertEqual(len(body["options"]), 2)


if __name__ == "__main__":
    unittest.main()
