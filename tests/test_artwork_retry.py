"""Regression tests for retryable artwork-provider failures."""
import unittest
from unittest.mock import patch

from app.api import metadata
from app.services.layered_cache import LayeredCache


class FailingArtworkProvider:
    def get(self, _url):
        raise TimeoutError("simulated Deezer timeout")


class _Resp:
    def __init__(self, payload=None, text=""):
        self._payload = payload
        self.text = text

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class ArtworkRetryTests(unittest.TestCase):
    def test_provider_timeout_is_retryable_and_not_negative_cached(self):
        cache = LayeredCache("album-artwork")
        with patch.object(metadata, "_EXTERNAL_HTTP", FailingArtworkProvider()), \
             patch.object(metadata, "_artwork_cache", cache):
            result = metadata.album_artwork(
                artist="Example Artist",
                album="Example Album",
            )

        self.assertIsNone(result["artwork_url"])
        self.assertTrue(result["retryable"])
        self.assertEqual(len(cache), 0)

    def test_deezer_http_200_quota_error_falls_back_to_apple_music(self):
        cache = LayeredCache("album-artwork")
        quota_error = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}
        apple = {"results": [{
            "artistName": "Radiohead",
            "collectionName": "OK Computer",
            "artworkUrl100": "https://i/100x100bb.jpg",
        }]}
        with patch.object(metadata, "_EXTERNAL_HTTP") as client, \
             patch.object(metadata, "_artwork_cache", cache), \
             patch.object(metadata.persistent_metadata, "read", return_value=None), \
             patch.object(metadata.persistent_metadata, "write"):
            client.get.side_effect = [_Resp(quota_error), _Resp(apple)]
            result = metadata.album_artwork(artist="Radiohead", album="OK Computer")

        self.assertEqual(result["source"], "Apple Music")
        self.assertEqual(result["artwork_url"], "https://i/600x600bb.jpg")
        self.assertFalse(result.get("retryable"))

    def test_deezer_quota_error_with_empty_fallbacks_is_retryable_and_not_negative_cached(self):
        cache = LayeredCache("album-artwork")
        quota_error = {"error": {"type": "Exception", "message": "Quota limit exceeded", "code": 4}}
        with patch.object(metadata, "_EXTERNAL_HTTP") as client, \
             patch.object(metadata, "_artwork_cache", cache), \
             patch.object(metadata.persistent_metadata, "read", return_value=None), \
             patch.object(metadata.persistent_metadata, "write"):
            client.get.side_effect = [_Resp(quota_error), _Resp({"results": []}), _Resp(text="<html></html>")]
            result = metadata.album_artwork(artist="Radiohead", album="OK Computer")

        self.assertIsNone(result["artwork_url"])
        self.assertTrue(result.get("retryable"))
        self.assertEqual(len(cache), 0)

    def test_apple_failure_still_falls_back_to_qobuz(self):
        cache = LayeredCache("album-artwork")
        qobuz_html = (
            '<div data-live-props-value="{&quot;albums&quot;: '
            '&quot;{\\&quot;1\\&quot;: {\\&quot;title\\&quot;: \\&quot;OK Computer\\&quot;, '
            '\\&quot;artists\\&quot;: [{\\&quot;name\\&quot;: \\&quot;Radiohead\\&quot;}], '
            '\\&quot;image\\&quot;: {\\&quot;large\\&quot;: \\&quot;https://s/1_600.jpg\\&quot;}}}&quot;}"></div>'
        )
        with patch.object(metadata, "_EXTERNAL_HTTP") as client, \
             patch.object(metadata, "_artwork_cache", cache), \
             patch.object(metadata.persistent_metadata, "read", return_value=None), \
             patch.object(metadata.persistent_metadata, "write"):
            client.get.side_effect = [
                _Resp({"data": []}),
                _Resp({"data": []}),
                TimeoutError("Apple Music timeout"),
                _Resp(text=qobuz_html),
            ]
            result = metadata.album_artwork(artist="Radiohead", album="OK Computer")

        self.assertEqual(result["source"], "Qobuz")
        self.assertEqual(result["artwork_url"], "https://s/1_600.jpg")
        self.assertFalse(result.get("retryable"))


if __name__ == "__main__":
    unittest.main()
