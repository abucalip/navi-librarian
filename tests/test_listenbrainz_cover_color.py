"""Provider parsing and request bounds for cover-color discovery."""

import httpx
import pytest

from integrations.listenbrainz import cover_color as source

FIRST = "a1000000-0000-4000-8000-000000000001"
SECOND = "a1000000-0000-4000-8000-000000000002"
THIRD = "a1000000-0000-4000-8000-000000000003"


def release(mbid=FIRST, **fields):
    return {"release_mbid": mbid, "artist_name": "The Artist", "release_name": "Album",
            "dist": 10.5, "color": [59, 130, 246], "caa_id": 1234, **fields}


def body(*rows):
    return {"payload": {"releases": list(rows)}}


def test_rank_deduplicate_and_keep_missing_art():
    rows = source.parse_releases(body(
        release(FIRST, dist=42), release(THIRD, dist=8),
        release(FIRST.upper(), dist=8, caa_id=None, color=[1, 2, 256]),
        release(SECOND, dist=31), release("broken-mbid"), release(SECOND, dist=float("nan")),
    ))
    assert [row["release_mbid"] for row in rows] == [THIRD, FIRST, SECOND]
    assert [row["distance"] for row in rows] == [8, 8, 31]
    assert rows[1]["cover_url"] is None and rows[1]["rgb"] is None
    assert rows[2]["cover_url"] == f"https://coverartarchive.org/release/{SECOND}/1234-250.jpg"
    assert rows[2]["rgb"] == [59, 130, 246]


@pytest.mark.parametrize("payload", [
    {}, body(None), body(release(dist=True)), body(release(release_name=" ")),
    body(*[release()] * (source.MAX_RELEASES + 1)),
])
def test_reject_malformed_or_oversized_rows(payload):
    with pytest.raises(ValueError):
        source.parse_releases(payload)


class Limiter:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = []

    def admit(self, name, remaining):
        self.calls.append((name, remaining))
        return self.allowed


def test_provider_stream_is_paced_and_bounded(monkeypatch):
    limiter = Limiter()
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=body())

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert source.cover_releases("3b82f6", limiter=limiter, stream=client.stream) == []
        monkeypatch.setattr(source, "MAX_RESPONSE_BYTES", 2)
        assert source.cover_releases("3b82f6", limiter=limiter, stream=client.stream) is None
        assert source.cover_releases("3b82f6", limiter=Limiter(False), stream=client.stream) is None
    assert len(calls) == len(limiter.calls) == 2
    assert all(name == "listenbrainz" and 0 < wait < source.REQUEST_BUDGET for name, wait in limiter.calls)
    assert str(calls[0].url) == "https://api.listenbrainz.org/1/explore/color/3b82f6?count=25"
    assert calls[0].headers["user-agent"].startswith("Discair/")
    assert "authorization" not in calls[0].headers
