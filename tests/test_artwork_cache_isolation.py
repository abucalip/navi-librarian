"""Regression guard for independent album-year and artwork request caches."""
import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "static" / "app.js"


def load_page_script():
    return SOURCE.read_text(encoding="utf-8")


class ArtworkCacheIsolationTests(unittest.TestCase):
    def test_album_lookup_passes_release_group_and_distinguishes_cached_editions(self):
        page = load_page_script()
        lookup = page[page.index("function albumArtworkKey"):page.index("function attachArtwork")]
        self.assertIn("(rgid || '').toLowerCase()", lookup)
        self.assertIn("query.set('rgid', rgid)", lookup)
        self.assertIn("requestAlbumArtwork(item.artist, item.name, rgid)", page)
        self.assertIn("return item.release_group_mbid || item.mbid || null;", page)

    def test_album_year_and_artwork_use_distinct_request_caches(self):
        page = load_page_script()

        self.assertIn("const artworkRequests = new Map();", page)
        self.assertIn("const albumYearRequests = new Map();", page)
        self.assertIn("albumYearRequests.set(cacheKey, new Promise(", page)
        self.assertIn("'/api/album-years'", page)
        self.assertIn(
            "cachedJSONRequest(artworkRequests, cacheKey, '/api/artwork?'",
            page,
        )


if __name__ == "__main__":
    unittest.main()
