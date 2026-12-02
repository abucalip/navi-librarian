"""Direct-import tests for Apple Music artist biography matching and fallback safety."""

import unittest

import httpx

from app.services import apple_artist_bio


class AppleArtistBioTests(unittest.TestCase):
    def test_extracts_full_artist_page_bio_and_preserves_paragraphs(self):
        page = """
        <script type="application/json" id="serialized-server-data">
        {"data":[{"data":{"sections":[{"items":[
          {"title":"Fela Kuti","contentDescriptor":{"kind":"artist","identifiers":{"storeAdamID":"55088"}},
           "bio":"First paragraph.<br />Second <i>paragraph</i>.\\n\\nThird paragraph.","circleArtwork":{}}
        ]}]}}]}
        </script>
        <script type="application/ld+json">
        {"@type":"MusicGroup","name":"Fela Kuti","description":"Short summary."}
        </script>
        """
        self.assertEqual(
            apple_artist_bio.parse_artist_biography(page, "Fela Kuti", 55088),
            "First paragraph.\nSecond paragraph.\n\nThird paragraph.",
        )

    def test_full_artist_bio_is_selected_by_artist_id_not_a_repeated_link(self):
        page = """
        <script type="application/json" id="serialized-server-data">
        {"data":[{"data":{"sections":[{"items":[
          {"title":"Wrong link","contentDescriptor":{"kind":"artist","identifiers":{"storeAdamID":"123"}}},
          {"title":"Another artist","contentDescriptor":{"kind":"artist","identifiers":{"storeAdamID":"456"}},
           "bio":"Wrong biography.","circleArtwork":{}}
        ]}]}}]}
        </script>
        """
        self.assertIsNone(apple_artist_bio.parse_artist_biography(page, "Requested Artist", 123))

    def test_full_artist_bio_requires_artist_content_descriptor(self):
        page = """
        <script type="application/json" id="serialized-server-data">
        {"data":[{"data":{"sections":[{"items":[
          {"title":"Not an artist","contentDescriptor":{"kind":"album","identifiers":{"storeAdamID":"123"}},
           "bio":"Not an artist biography.","circleArtwork":{}}
        ]}]}}]}
        </script>
        """
        self.assertIsNone(apple_artist_bio.parse_artist_biography(page, "Requested Artist", 123))

    def test_preserves_paragraph_breaks_in_json_ld_fallback(self):
        page = """
        <script type="application/ld+json">
        {"@type":"MusicGroup","name":"Portishead","description":"First paragraph.\\n\\nSecond paragraph."}
        </script>
        """
        self.assertEqual(
            apple_artist_bio.parse_artist_biography(page, "Portishead"),
            "First paragraph.\n\nSecond paragraph.",
        )

    def test_extracts_exact_artist_json_ld_description(self):
        page = """
        <script type="application/ld+json">
        {"@type":"MusicGroup","name":"Portishead","description":"English band formed in Bristol."}
        </script>
        """
        self.assertEqual(
            apple_artist_bio.parse_artist_biography(page, "PORTISHEAD"),
            "English band formed in Bristol.",
        )

    def test_rejects_a_different_artist_even_when_the_page_contains_a_description(self):
        page = """
        <script type="application/ld+json">
        {"@type":"MusicGroup","name":"Portishead Tribute","description":"A tribute band."}
        </script>
        """
        self.assertIsNone(apple_artist_bio.parse_artist_biography(page, "Portishead"))

    def test_rejects_generic_apple_music_promotion(self):
        page = """
        <script type="application/ld+json">
        {"@type":"MusicGroup","name":"Unknown Artist","description":"Listen to music by Unknown Artist on Apple Music."}
        </script>
        """
        self.assertIsNone(apple_artist_bio.parse_artist_biography(page, "Unknown Artist"))

    def test_handles_json_ld_graph_and_html_entities(self):
        page = """
        <script type="application/ld+json">
        {"@graph":[{"@type":"https://schema.org/Person","name":"Björk","description":"Singer &amp; composer."}]}
        </script>
        """
        self.assertEqual(
            apple_artist_bio.parse_artist_biography(page, "Bjork"),
            "Singer & composer.",
        )

    def test_prefers_the_first_exact_artist_to_normalized_variants_and_namesakes(self):
        results = [
            {"wrapperType": "artist", "artistName": "Sadé", "artistId": 1},
            {"wrapperType": "collection", "artistName": "Sade", "artistId": 2},
            {"wrapperType": "artist", "artistName": "Sade", "artistId": 475591},
            {"wrapperType": "artist", "artistName": "Sade", "artistId": 409092966},
        ]
        self.assertEqual(apple_artist_bio.pick_apple_artist_id(results, "sade"), 475591)
        self.assertEqual(apple_artist_bio.pick_apple_artist_id(results, "Sadé"), 1)
        self.assertEqual(apple_artist_bio.pick_apple_artist_id(results, "Sa.De."), 1)

    def test_lookup_uses_itunes_id_then_the_apple_artist_page(self):
        page = """
        <script type="application/json" id="serialized-server-data">
        {"data":[{"title":"Portishead","contentDescriptor":{"kind":"artist","identifiers":{"storeAdamID":"123"}},
         "bio":"Long artist biography.","circleArtwork":{}}]}
        </script>
        <script type="application/ld+json">
        {"@type":"MusicGroup","name":"Portishead","description":"Short summary."}
        </script>
        """
        calls = []
        id_page = "https://music.apple.com/us/artist/x/123"
        artist_page = "https://music.apple.com/us/artist/portishead/123"

        def respond(request):
            calls.append(request.url)
            if request.url.host == "itunes.apple.com":
                return httpx.Response(200, json={"results": [
                    {"wrapperType": "artist", "artistName": "Portishead", "artistId": 123},
                    {"wrapperType": "artist", "artistName": "Portishead", "artistId": 456},
                ]})
            if str(request.url) == id_page:
                return httpx.Response(301, headers={"Location": artist_page})
            self.assertEqual(str(request.url), artist_page)
            return httpx.Response(200, text=page)

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            result = apple_artist_bio.lookup_artist_biography(client.get, "Portishead")
        self.assertEqual(result, ("Long artist biography.", True))
        self.assertEqual([str(url) for url in calls[1:]], [id_page, artist_page])
        self.assertEqual(calls[0].params["entity"], "musicArtist")
        self.assertEqual(calls[0].params["attribute"], "artistTerm")

    def test_rejects_an_artist_page_redirected_to_a_namesake(self):
        def respond(request):
            if request.url.host == "itunes.apple.com":
                return httpx.Response(200, json={"results": [
                    {"wrapperType": "artist", "artistName": "Artist", "artistId": 123},
                ]})
            if request.url.host == "classical.music.apple.com":
                return httpx.Response(404)
            if request.url.path.endswith("/123"):
                return httpx.Response(301, headers={"Location": "/us/artist/artist/456"})
            return httpx.Response(200, text="""
                <script type="application/ld+json">
                {"@type":"MusicGroup","name":"Artist","description":"Biography of a different artist."}
                </script>
            """)

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            result = apple_artist_bio.lookup_artist_biography(client.get, "Artist")
        self.assertEqual(result, (None, False))

    def test_provider_failure_is_not_reported_as_a_definitive_no_bio(self):
        def broken(*args, **kwargs):
            raise OSError("offline")

        self.assertEqual(apple_artist_bio.lookup_artist_biography(broken, "Artist"), (None, False))

    def test_classical_bio_fills_a_gap_in_the_regular_apple_catalog(self):
        def respond(request):
            if request.url.host == "itunes.apple.com":
                return httpx.Response(200, json={"results": [
                    {"wrapperType": "artist", "artistName": "Charles Mingus", "artistId": 478880},
                ]})
            if request.url.host == "music.apple.com":
                return httpx.Response(200, text="<h1>Charles Mingus</h1>")
            self.assertEqual(str(request.url), "https://classical.music.apple.com/us/artist/478880")
            return httpx.Response(200, text="""
                <h2>Biography</h2>
                <p>Mingus was a jazz bassist &amp; composer.</p>
                <p>He led the Jazz Workshop.</p>
                <h2>Similar Artists</h2>
                <p>Unrelated copy.</p>
            """)

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            result = apple_artist_bio.lookup_artist_biography(client.get, "Charles Mingus")
        self.assertEqual(result, ("Mingus was a jazz bassist & composer.\n\nHe led the Jazz Workshop.", True))

    def test_no_exact_artist_match_is_a_definitive_no_bio(self):
        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"results": [
                    {"wrapperType": "artist", "artistName": "Artist Tribute", "artistId": 123}
                ]}

        calls = []

        def get(url, **kwargs):
            calls.append(url)
            return Response()

        self.assertEqual(apple_artist_bio.lookup_artist_biography(get, "Artist"), (None, True))
        self.assertEqual(calls, [apple_artist_bio.APPLE_SEARCH_URL])


if __name__ == "__main__":
    unittest.main()
