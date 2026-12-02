"""Offline directory provider checks."""
import httpx
import pytest

from integrations.radio.explore import Directory

UID = "962cc6df-0601-11e8-ae97-52543be04c81"


def test_search_normalizes_and_warms_lookup():
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=[dict(stationuuid=UID, codec="AAC+", hls="0",
                                              tags=" Jazz,jazz,Ambient", url="private")])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        directory = Directory(client)
        result = directory.search(q=" Test ")
        item, = result["items"]
        assert item["tags"] == ["Jazz", "Ambient"]
        assert item["relay_ready"] and "url" not in item
        assert directory.search(q="test") == result
        assert directory.lookup(UID)["url"] == "private"
        assert len(calls) == 1


def test_facets_stale_during_cooldown():
    now = [0]
    calls = []

    def handle(request):
        calls.append(request)
        if now[0]:
            return httpx.Response(503)
        return httpx.Response(200, json=[dict(name="Jazz", stationcount=7)])

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        directory = Directory(client, lambda: now[0])
        facets = directory.facets()
        assert facets["genres"][0]["stationcount"] == 7
        now[0] = 86401
        assert directory.facets() == directory.facets() == facets
        assert len(calls) == 4
        with pytest.raises(ValueError):
            directory.lookup("../stats")
