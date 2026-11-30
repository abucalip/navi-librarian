"""Deezer biography lookup and miss handling."""

import json

import httpx
import pytest

from app.services.deezer_artist_bio import lookup_artist_biography


def test_reads_the_exact_artist_biography_as_plain_text():
    def respond(request):
        if request.url.host == "api.deezer.com":
            assert request.url.params["q"] == "Charles Mingus"
            return httpx.Response(200, json={"data": [
                {"id": 123, "name": "Charles Mingus Tribute"},
                {"id": 456, "name": "Charles Mingus"},
            ]})
        if request.url.host == "auth.deezer.com":
            return httpx.Response(200, json={"jwt": "anonymous-token"})
        assert request.url == "https://pipe.deezer.com/api"
        assert request.headers["Authorization"] == "Bearer anonymous-token"
        assert request.headers["Accept-Language"] == "en"
        assert json.loads(request.content)["variables"] == {"artistId": "456"}
        return httpx.Response(200, json={"data": {"artist": {"bio": {
            "full": "<p>Jazz bassist &amp; composer.</p><p>He led the Jazz Workshop.</p>",
        }}}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert lookup_artist_biography(client, "Charles Mingus") == (
            "Jazz bassist & composer.\n\nHe led the Jazz Workshop.", True,
        )


@pytest.mark.parametrize(("payload", "answered"), [
    ({"error": {"code": 4}}, False),
    ({"data": []}, True),
    ({"data": [{"id": 1, "name": "Artist"}, {"id": 2, "name": "Artist"}]}, True),
])
def test_stops_after_a_failed_or_ambiguous_search(payload, answered):
    def respond(request):
        assert request.url.host == "api.deezer.com"
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert lookup_artist_biography(client, "Artist") == (None, answered)
