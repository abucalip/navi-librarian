"""Focused unit tests for integrations.radio.metadata_feed (RM-1)."""
from __future__ import annotations

import json

import httpx
import pytest

from integrations.radio import metadata_feed, safe_fetch


class _FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    def fake_resolve(host: str) -> list[str]:
        if host in ("127.0.0.1", "localhost"):
            return ["127.0.0.1"]
        if host == "169.254.169.254":
            return ["169.254.169.254"]
        if host == "10.0.0.5":
            return ["10.0.0.5"]
        return ["93.184.216.34"]

    monkeypatch.setattr(safe_fetch, "resolve_host", fake_resolve)


def test_detect_from_stream_url_broadcasters():
    fip = metadata_feed.detect_from_stream_url("https://icecast.radiofrance.fr/fip-midfi.mp3")
    assert fip == metadata_feed.FeedSpec(
        kind="radio_france",
        url="https://api.radiofrance.fr/livemeta/pull/7",
        source="auto",
        channel="7",
    )

    fip_rock = metadata_feed.detect_from_stream_url("https://stream.radiofrance.fr/fiprock/fiprock_hifi.m3u8")
    assert fip_rock is not None
    assert fip_rock.kind == "radio_france"
    assert fip_rock.channel == "64"

    rp_main = metadata_feed.detect_from_stream_url("https://stream.radioparadise.com/aac-320")
    assert rp_main is not None
    assert rp_main.kind == "radio_paradise"
    assert rp_main.url == "https://api.radioparadise.com/api/now_playing?chan=0"

    rp_mellow = metadata_feed.detect_from_stream_url("https://stream.radioparadise.com/mellow-flacm")
    assert rp_mellow is not None
    assert rp_mellow.url == "https://api.radioparadise.com/api/now_playing?chan=1"

    kexp = metadata_feed.detect_from_stream_url("https://kexp-mp3-128.streamguys1.com/kexp128.mp3")
    assert kexp is not None
    assert kexp.kind == "kexp"
    assert kexp.url == "https://api.kexp.org/v2/plays/?limit=1"

    soma = metadata_feed.detect_from_stream_url("https://ice1.somafm.com/groovesalad-128-mp3")
    assert soma is not None
    assert soma.kind == "somafm"
    assert soma.url == "https://somafm.com/songs/groovesalad.json"

    nts1 = metadata_feed.detect_from_stream_url("https://stream-relay-geo.ntslive.net/stream")
    nts2 = metadata_feed.detect_from_stream_url("https://stream-relay-geo.ntslive.net/stream2")
    assert nts1 is not None and nts1.kind == "nts" and nts1.channel == "0"
    assert nts2 is not None and nts2.kind == "nts" and nts2.channel == "1"

    generic = metadata_feed.detect_from_stream_url("https://radio.example.org:8000/live.mp3")
    assert generic == metadata_feed.FeedSpec(
        kind="icecast_shoutcast",
        url="https://radio.example.org:8000/status-json.xsl",
        source="auto",
        channel="/live.mp3",
        fallback_urls=("https://radio.example.org:8000/stats?json=1",),
    )

    assert metadata_feed.detect_from_stream_url("ftp://radio.example.org/stream") is None


def test_resolve_custom_metadata_url_and_ssrf_refusal():
    rf = metadata_feed.resolve_custom_metadata_url("https://www.radiofrance.fr/fip/radio-monde")
    assert rf == metadata_feed.FeedSpec(
        kind="radio_france",
        url="https://api.radiofrance.fr/livemeta/pull/69",
        source="custom",
        channel="69",
    )


def test_parse_radio_france_pull_extracts_album():
    payload = json.dumps({
        "levels": [{"items": ["s1", "s2"], "position": 1}],
        "steps": {
            "s2": {
                "title": "Tribal war",
                "authors": "Black Roots",
                "titreAlbum": "In session",
                "visual": "https://www.radiofrance.fr/s3/example/400x400.jpg",
                "end": 1700000120,
            }
        },
    }).encode("utf-8")
    track = metadata_feed.parse_radio_france(payload, wall_clock=lambda: 1700000000.0)
    assert track is not None
    assert track.artist == "Black Roots"
    assert track.title == "Tribal War"
    assert track.album == "In Session"
    assert track.cover_url == "https://www.radiofrance.fr/s3/example/400x400.jpg"
    assert track.next_refresh_seconds == 120.0

    ice = metadata_feed.resolve_custom_metadata_url("https://radio.example.org/status-json.xsl")
    assert ice.kind == "icecast_shoutcast"
    assert ice.source == "custom"

    rss = metadata_feed.resolve_custom_metadata_url("https://radio.example.org/now.xml")
    assert rss.kind == "rss_atom"
    assert rss.source == "custom"

    with pytest.raises(safe_fetch.UnsafeURL):
        metadata_feed.resolve_custom_metadata_url("http://127.0.0.1/status-json.xsl")
    with pytest.raises(safe_fetch.UnsafeURL):
        metadata_feed.resolve_custom_metadata_url("http://10.0.0.5/feed.xml")
    with pytest.raises(safe_fetch.UnsafeURL):
        metadata_feed.resolve_custom_metadata_url("http://user:pass@radio.example.org/feed.xml")


def test_parsers_for_all_broadcasters():
    wall = _FakeClock(1700000000.0)
    rf_payload = json.dumps({
        "now": {
            "firstLine": {"title": "Teardrop"},
            "secondLine": {"title": "Massive Attack"},
            "startTime": 1699999900,
            "endTime": 1700000035,
            "cover": "12345678-1234-1234-1234-1234567890ab",
        }
    }).encode()
    rf_track = metadata_feed.parse_radio_france(rf_payload, wall_clock=wall)
    assert rf_track == metadata_feed.LiveTrack(
        artist="Massive Attack",
        title="Teardrop",
        cover_url="https://www.radiofrance.fr/pikapi/images/12345678-1234-1234-1234-1234567890ab/400x400",
        next_refresh_seconds=35.0,
        source="auto",
    )
    assert rf_track.raw_title == "Massive Attack - Teardrop"

    rp_payload = json.dumps({
        "artist": "Radiohead",
        "title": "Reckoner",
        "album": "In Rainbows",
        "time": 42,
        "cover": "https://img.radioparadise.com/covers/l/1234.jpg",
    }).encode()
    assert metadata_feed.parse_radio_paradise(rp_payload) == metadata_feed.LiveTrack(
        artist="Radiohead",
        title="Reckoner",
        album="In Rainbows",
        cover_url="https://img.radioparadise.com/covers/l/1234.jpg",
        next_refresh_seconds=42.0,
        source="auto",
    )

    kexp_track = json.dumps({
        "results": [{
            "play_type": "trackplay",
            "artist": "Khruangbin",
            "song": "Time (You and I)",
            "album": "Mordechai",
            "image_uri": "https://kexp.org/cover.jpg",
        }]
    }).encode()
    assert metadata_feed.parse_kexp(kexp_track) == metadata_feed.LiveTrack(
        artist="Khruangbin",
        title="Time (You And I)",
        album="Mordechai",
        cover_url="https://kexp.org/cover.jpg",
        source="auto",
    )
    kexp_airbreak = json.dumps({"results": [{"play_type": "airbreak"}]}).encode()
    assert metadata_feed.parse_kexp(kexp_airbreak) is None

    soma_payload = json.dumps({
        "songs": [{"artist": "Boards of Canada", "title": "Roygbiv", "album": "Music Has the Right to Children"}]
    }).encode()
    assert metadata_feed.parse_somafm(soma_payload) == metadata_feed.LiveTrack(
        artist="Boards Of Canada",
        title="Roygbiv",
        album="Music Has the Right To Children",
        cover_url=None,
        source="auto",
    )

    nts_payload = json.dumps({
        "results": [
            {"now": {"broadcast_title": "Floating Points - Morning Show", "media": {"picture_large": "https://nts.live/1.jpg"}}},
            {"now": {"broadcast_title": "Channel 2 Live", "embeds": {"details": {"media": {"picture_large": "https://nts.live/2.jpg"}}}}},
        ]
    }).encode()
    assert metadata_feed.parse_nts(nts_payload, channel="0") == metadata_feed.LiveTrack(
        artist="Floating Points",
        title="Morning Show",
        cover_url="https://nts.live/1.jpg",
        source="auto",
    )
    assert metadata_feed.parse_nts(nts_payload, channel="1") == metadata_feed.LiveTrack(
        artist=None,
        title="Channel 2 Live",
        cover_url="https://nts.live/2.jpg",
        source="auto",
    )

    icecast_payload = json.dumps({
        "icestats": {
            "source": [
                {"listenurl": "http://radio.example.org:8000/other.mp3", "title": "Other - Song"},
                {"listenurl": "http://radio.example.org:8000/live.mp3", "title": "Portishead - Roads"},
            ]
        }
    }).encode()
    assert metadata_feed.parse_icecast_shoutcast(icecast_payload, mount="/live.mp3") == metadata_feed.LiveTrack(
        artist="Portishead",
        title="Roads",
        cover_url=None,
        source="auto",
    )

    shoutcast_payload = json.dumps({"songtitle": "Air - La Femme d'Argent"}).encode()
    assert metadata_feed.parse_icecast_shoutcast(shoutcast_payload) == metadata_feed.LiveTrack(
        artist="Air",
        title="La Femme d'Argent",
        cover_url=None,
        source="auto",
    )


def test_parse_rss_and_atom_and_reject_unsafe_xml():
    rss = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
      <channel>
        <item>
          <title>Bonobo - Kerala</title>
          <media:thumbnail url="https://cdn.example.org/kerala.jpg" />
        </item>
      </channel>
    </rss>"""
    assert metadata_feed.parse_rss_atom(rss) == metadata_feed.LiveTrack(
        artist="Bonobo",
        title="Kerala",
        cover_url="https://cdn.example.org/kerala.jpg",
        source="custom",
    )

    atom = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
      <entry>
        <title>Four Tet - Lush</title>
        <itunes:image href="https://cdn.example.org/lush.jpg" />
      </entry>
    </feed>"""
    assert metadata_feed.parse_rss_atom(atom) == metadata_feed.LiveTrack(
        artist="Four Tet",
        title="Lush",
        cover_url="https://cdn.example.org/lush.jpg",
        source="custom",
    )

    xxe = b"""<?xml version="1.0"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <rss><channel><item><title>&xxe;</title></item></channel></rss>"""
    with pytest.raises(ValueError, match="DOCTYPE or ENTITY"):
        metadata_feed.parse_rss_atom(xxe)


def test_fetch_feed_checks_redirects_and_size_cap():
    def redirect_to_private(request: httpx.Request) -> httpx.Response:
        if request.url.host == "radio.example.org":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, content=b"{}")

    with httpx.Client(transport=httpx.MockTransport(redirect_to_private)) as client:
        with pytest.raises(safe_fetch.UnsafeURL):
            metadata_feed.fetch_feed("https://radio.example.org/feed.json", client=client)

    oversized = b"x" * (safe_fetch.PAGE_MAX_BYTES + 1)

    def too_big(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=oversized)

    with httpx.Client(transport=httpx.MockTransport(too_big)) as client:
        with pytest.raises(safe_fetch.FetchFailed, match="too large"):
            metadata_feed.fetch_feed("https://radio.example.org/feed.json", client=client)


def test_poller_active_only_smart_intervals_304_and_backoff():
    mono = _FakeClock(100.0)
    wall = _FakeClock(1700000000.0)
    calls: list[dict[str, str]] = []
    mode = {"step": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.headers))
        step = mode["step"]
        if step == 0:
            body = json.dumps({
                "artist": "Daft Punk",
                "title": "Voyager",
                "time": 25,
            }).encode()
            return httpx.Response(200, content=body, headers={"ETag": '"v1"'})
        if step == 1:
            assert request.headers.get("if-none-match") == '"v1"'
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(503)

    spec = metadata_feed.FeedSpec(
        kind="radio_paradise",
        url="https://api.radioparadise.com/api/now_playing?chan=0",
        source="auto",
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, wall_clock=wall, client=client)

        # Idle station: never fetched
        assert poller.poll_if_due("st-1", spec) is None
        assert len(calls) == 0

        # Active station: fetched immediately, next poll at time(25) + 2 = 27s
        poller.touch("st-1")
        track = poller.poll_if_due("st-1", spec)
        assert track is not None and track.title == "Voyager"
        assert len(calls) == 1

        # Before 27s: no new fetch
        mono.advance(20.0)
        poller.touch("st-1")
        assert poller.poll_if_due("st-1", spec) == track
        assert len(calls) == 1

        # At 27s: conditional 304 preserves cached track and schedules +20s
        mono.advance(7.0)
        mode["step"] = 1
        assert poller.poll_if_due("st-1", spec) == track
        assert len(calls) == 2

        # Errors apply exponential backoff: 30s -> 60s
        mono.advance(20.0)
        poller.touch("st-1")
        mode["step"] = 2
        assert poller.poll_if_due("st-1", spec) == track
        assert len(calls) == 3

        mono.advance(29.0)
        poller.touch("st-1")
        assert poller.poll_if_due("st-1", spec) == track
        assert len(calls) == 3

        mono.advance(1.0)
        poller.touch("st-1")
        assert poller.poll_if_due("st-1", spec) == track
        assert len(calls) == 4

        # After 30s inactivity: stops polling even when backoff expires
        mono.advance(65.0)
        assert poller.is_active("st-1") is False
        assert poller.poll_if_due("st-1", spec) == track
        assert len(calls) == 4


def test_poller_generic_icecast_fallback_and_single_probe():
    mono = _FakeClock(100.0)
    urls_hit: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls_hit.append(str(request.url))
        if str(request.url).endswith("/stats?json=1"):
            return httpx.Response(200, content=json.dumps({"songtitle": "Moby - Porcelain"}).encode())
        return httpx.Response(404)

    spec = metadata_feed.detect_from_stream_url("https://radio.example.org/live")
    assert spec is not None

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, client=client)
        poller.touch("st-ice")
        track = poller.poll_if_due("st-ice", spec)
        assert track is not None and track.artist == "Moby" and track.title == "Porcelain"
        assert urls_hit == [
            "https://radio.example.org/status-json.xsl",
            "https://radio.example.org/stats?json=1",
        ]

    # When both endpoints fail, generic Icecast/SHOUTcast is probed only once per session.
    fail_hits: list[str] = []

    def always_404(request: httpx.Request) -> httpx.Response:
        fail_hits.append(str(request.url))
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(always_404)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, client=client)
        poller.touch("st-none")
        assert poller.poll_if_due("st-none", spec) is None
        assert len(fail_hits) == 2

        mono.advance(120.0)
        poller.touch("st-none")
        assert poller.poll_if_due("st-none", spec) is None
        assert len(fail_hits) == 2


@pytest.mark.parametrize("primary", [
    b"<html>Radio server status</html>",
    b'{"icestats":{"source":{"listenurl":"https://radio.example.org/live"}}}',
    b'{"icestats":{"source":[{"listenurl":"https://radio.example.org/news","title":"News"},'
    b'{"listenurl":"https://radio.example.org/jazz","title":"Other Artist - Other Song"}]}}',
])
def test_poller_tries_alternate_when_primary_has_no_usable_track(primary):
    mono = _FakeClock()
    urls_hit: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls_hit.append(request.url.path)
        if request.url.path == "/status-json.xsl":
            return httpx.Response(200, content=primary)
        return httpx.Response(200, json={"songtitle": "Moby - Porcelain"})

    spec = metadata_feed.detect_from_stream_url("https://radio.example.org/live")
    assert spec is not None
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, client=client)
        poller.touch("st-ice")
        track = poller.poll_if_due("st-ice", spec)
        assert track is not None and track.raw_title == "Moby - Porcelain"
        mono.advance(20.0)
        poller.touch("st-ice")
        assert poller.poll_if_due("st-ice", spec) == track
    assert urls_hit == ["/status-json.xsl", "/stats", "/stats"]


def test_poller_rechecks_temporarily_empty_primary_when_no_alternate_works():
    mono = _FakeClock()
    urls_hit: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls_hit.append(request.url.path)
        if request.url.path == "/stats":
            return httpx.Response(404)
        title = "Moby - Porcelain" if mono.now > 1000.0 else ""
        return httpx.Response(200, json={"icestats": {"source": {"title": title}}})

    spec = metadata_feed.detect_from_stream_url("https://radio.example.org/live")
    assert spec is not None
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, client=client)
        poller.touch("st-ice")
        assert poller.poll_if_due("st-ice", spec) is None
        mono.advance(20.0)
        poller.touch("st-ice")
        track = poller.poll_if_due("st-ice", spec)
        assert track is not None and track.raw_title == "Moby - Porcelain"
    assert urls_hit == ["/status-json.xsl", "/stats", "/status-json.xsl"]


def test_parse_generic_json_shapes():
    wall = _FakeClock(1700000000.0)

    # Channel-keyed map (e.g. Radio Nova /api/tracks)
    channel_map = json.dumps({
        "other-channel": {
            "title": "Wrong Song",
            "artist": "Wrong Artist",
            "duration": 200,
            "played_at_epoch": 1699999900,
        },
        "nova": {
            "title": "SEXUAL HEALING",
            "artist": "MARVIN GAYE",
            "duration": 238,
            "cover_url": "https://medias.nova.fr/radio-media/marvin.jpg",
            "played_at_epoch": 1699999800,
        },
    }).encode()
    track = metadata_feed.parse_generic_json(
        channel_map,
        channel_hints=("radio-nova", "nova"),
        source="auto",
        wall_clock=wall,
    )
    assert track == metadata_feed.LiveTrack(
        artist="Marvin Gaye",
        title="Sexual Healing",
        cover_url="https://medias.nova.fr/radio-media/marvin.jpg",
        next_refresh_seconds=38.0,
        source="auto",
    )

    # AzuraCast nested now_playing.song + remaining
    azuracast = json.dumps({
        "now_playing": {
            "remaining": 45,
            "song": {
                "artist": "Portishead",
                "title": "Glory Box",
                "album": "Dummy",
                "art": "https://radio.example.org/art/1.jpg",
            },
        }
    }).encode()
    assert metadata_feed.parse_generic_json(azuracast, source="custom") == metadata_feed.LiveTrack(
        artist="Portishead",
        title="Glory Box",
        album="Dummy",
        cover_url="https://radio.example.org/art/1.jpg",
        next_refresh_seconds=45.0,
        source="custom",
    )

    # Arbitrary non-track JSON is ignored
    assert metadata_feed.parse_generic_json(json.dumps({"name": "Home"}).encode()) is None


def test_custom_html_page_discovers_same_origin_api_and_locks():
    mono = _FakeClock(100.0)
    wall = _FakeClock(1700000000.0)
    hits: list[str] = []

    html_page = b"""<!doctype html><html><head><title>What was that?</title></head><body>
    <script>
      fetch('https://evil.example.net/api/tracks');
      fetch('/api/tracks');
    </script>
    </body></html>"""
    tracks_json = json.dumps({
        "nova-lanuit": {"title": "Other", "artist": "Someone", "duration": 200, "played_at_epoch": 1699999900},
        "nova": {
            "title": "SEXUAL HEALING",
            "artist": "MARVIN GAYE",
            "duration": 238,
            "cover_url": "https://medias.nova.fr/cover.jpg",
            "played_at_epoch": 1699999800,
        },
    }).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        if request.url.path == "/cetait-quoi-ce-titre":
            return httpx.Response(200, content=html_page, headers={"Content-Type": "text/html; charset=utf-8"})
        if request.url.path == "/api/tracks":
            if request.headers.get("if-none-match") == '"t1"':
                return httpx.Response(304, headers={"ETag": '"t1"'})
            return httpx.Response(
                200,
                content=tracks_json,
                headers={"Content-Type": "application/json", "ETag": '"t1"'},
            )
        return httpx.Response(404)

    spec = metadata_feed.resolve_custom_metadata_url(
        "https://www.nova.fr/cetait-quoi-ce-titre?radio=nova&date=&time="
    )
    assert spec.kind == "auto_url"
    assert spec.channel == "nova"

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, wall_clock=wall, client=client)
        poller.touch("st-nova")
        track = poller.poll_if_due("st-nova", spec)
        assert track == metadata_feed.LiveTrack(
            artist="Marvin Gaye",
            title="Sexual Healing",
            cover_url="https://medias.nova.fr/cover.jpg",
            next_refresh_seconds=38.0,
            source="custom",
        )
        # Cross-origin URL in script was never fetched; only HTML page + same-origin /api/tracks
        assert hits == [
            "https://www.nova.fr/cetait-quoi-ce-titre?radio=nova&date=&time=",
            "https://www.nova.fr/api/tracks",
        ]

        # Subsequent poll hits /api/tracks directly with conditional ETag (never re-fetches HTML)
        mono.advance(40.0)
        poller.touch("st-nova")
        assert poller.poll_if_due("st-nova", spec) == track
        assert hits[-1] == "https://www.nova.fr/api/tracks"
        assert len(hits) == 3


def test_custom_html_discovers_alternate_rss_and_jsonld():
    mono = _FakeClock(100.0)
    html_with_rss = (
        b'<html><head><link rel="alternate" type="application/rss+xml" href="/live/now.xml"></head></html>'
    )
    rss_xml = b"<rss><channel><item><title>Khruangbin - White Gloves</title></item></channel></rss>"

    def rss_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/now-playing":
            return httpx.Response(200, content=html_with_rss, headers={"Content-Type": "text/html"})
        if request.url.path == "/live/now.xml":
            return httpx.Response(200, content=rss_xml, headers={"Content-Type": "application/rss+xml"})
        return httpx.Response(404)

    spec = metadata_feed.resolve_custom_metadata_url("https://station.example.org/now-playing")
    with httpx.Client(transport=httpx.MockTransport(rss_handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, client=client)
        poller.touch("st-rss")
        track = poller.poll_if_due("st-rss", spec)
        assert track == metadata_feed.LiveTrack(artist="Khruangbin", title="White Gloves", source="custom")

    html_with_jsonld = b"""<html><head>
    <script type="application/ld+json">
      {"@context":"https://schema.org","@type":"MusicRecording","name":"Teardrop","byArtist":{"@type":"MusicGroup","name":"Massive Attack"}}
    </script></head></html>"""

    def jsonld_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=html_with_jsonld, headers={"Content-Type": "text/html"})

    spec_ld = metadata_feed.resolve_custom_metadata_url("https://station.example.org/live")
    with httpx.Client(transport=httpx.MockTransport(jsonld_handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, client=client)
        poller.touch("st-ld")
        track = poller.poll_if_due("st-ld", spec_ld)
        assert track == metadata_feed.LiveTrack(artist="Massive Attack", title="Teardrop", source="custom")


@pytest.mark.parametrize("origin_status", [403, 200])
def test_cdn_stream_falls_back_to_homepage_discovery(origin_status):
    mono = _FakeClock(100.0)
    wall = _FakeClock(1700000000.0)
    hits: list[str] = []

    # Oversized homepage (> PAGE_MAX_BYTES) with a nav link to the now-playing subpage
    homepage_html = (
        b'<!doctype html><html><body><nav><a href="/cetait-quoi-ce-titre">Live</a></nav>'
        + b" " * (safe_fetch.PAGE_MAX_BYTES + 1024)
        + b"</body></html>"
    )
    subpage_html = b"<html><body><script>fetch('/api/tracks')</script></body></html>"
    tracks_json = json.dumps({
        "nova-reggae": {"title": "Other", "artist": "Other Artist"},
        "nova": {"title": "La Ritournelle", "artist": "Sebastien Tellier", "cover_url": "https://medias.nova.fr/c.jpg"},
    }).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        if request.url.host == "radionova.ice.infomaniak.ch":
            return httpx.Response(origin_status, json={"icestats": {"source": []}})
        if request.url.host == "www.nova.fr" and request.url.path == "/":
            return httpx.Response(200, content=homepage_html, headers={"Content-Type": "text/html"})
        if request.url.host == "www.nova.fr" and request.url.path == "/cetait-quoi-ce-titre":
            return httpx.Response(200, content=subpage_html, headers={"Content-Type": "text/html"})
        if request.url.host == "www.nova.fr" and request.url.path == "/api/tracks":
            return httpx.Response(200, content=tracks_json, headers={"Content-Type": "application/json"})
        return httpx.Response(404)

    spec = metadata_feed.detect_from_stream_url(
        "http://radionova.ice.infomaniak.ch/radionova-256.aac",
        homepage_url="https://www.nova.fr/",
        station_name="Radio Nova",
    )
    assert spec is not None
    assert spec.kind == "icecast_shoutcast"
    assert spec.discovery_url == "https://www.nova.fr/"

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(clock=mono, wall_clock=wall, client=client)
        poller.touch("st-cdn")
        track = poller.poll_if_due("st-cdn", spec)
        assert track == metadata_feed.LiveTrack(
            artist="Sebastien Tellier",
            title="La Ritournelle",
            cover_url="https://medias.nova.fr/c.jpg",
            source="auto",
        )
        assert hits == [
            "http://radionova.ice.infomaniak.ch/status-json.xsl",
            "http://radionova.ice.infomaniak.ch/stats?json=1",
            "https://www.nova.fr/",
            "https://www.nova.fr/cetait-quoi-ce-titre",
            "https://www.nova.fr/api/tracks",
        ]

        # Next poll goes straight to /api/tracks without repeating Icecast or HTML discovery
        mono.advance(25.0)
        poller.touch("st-cdn")
        assert poller.poll_if_due("st-cdn", spec) == track
        assert len(hits) == 6 and hits[-1] == "https://www.nova.fr/api/tracks"


def test_generic_json_extracts_nested_and_relative_artwork():
    nested_visuals = json.dumps({
        "now": {
            "firstLine": {"title": "If you want me to stay (Pink mustang mix)"},
            "secondLine": {"title": "Red Hot Chili Peppers"},
            "visuals": {"card": {"src": "https://cdn.example.org/card.webp"}},
        }
    }).encode()
    track = metadata_feed.parse_generic_json(nested_visuals, source="custom")
    assert track == metadata_feed.LiveTrack(
        artist="Red Hot Chili Peppers",
        title="If You Want Me To Stay (Pink Mustang Mix)",
        cover_url="https://cdn.example.org/card.webp",
        source="custom",
    )

    relative_list = json.dumps({
        "song": {
            "artist": "DAFT PUNK",
            "title": "AROUND THE WORLD",
            "images": [{"url": "/media/covers/homework.jpg"}],
        }
    }).encode()
    rel_track = metadata_feed.parse_generic_json(
        relative_list,
        source="custom",
        base_url="https://station.example.org/api/now",
    )
    assert rel_track == metadata_feed.LiveTrack(
        artist="Daft Punk",
        title="Around the World",
        cover_url="https://station.example.org/media/covers/homework.jpg",
        source="custom",
    )


def test_normalize_metadata_text_formatting():
    from integrations.radio.icy import normalize_metadata_text

    assert normalize_metadata_text("MARVIN GAYE") == "Marvin Gaye"
    assert normalize_metadata_text("SEXUAL HEALING") == "Sexual Healing"
    assert normalize_metadata_text("THE DARK SIDE OF THE MOON") == "The Dark Side Of the Moon"
    assert normalize_metadata_text("a day in the life") == "A Day In the Life"
    assert normalize_metadata_text("If you want me to stay (Pink mustang mix)") == (
        "If You Want Me To Stay (Pink Mustang Mix)"
    )
    assert normalize_metadata_text("LA FEMME D'ARGENT") == "La Femme d'Argent"
    assert normalize_metadata_text("L'HOMME À LA MOTO") == "L'Homme À la Moto"
    assert normalize_metadata_text("DON'T STOP ME NOW") == "Don't Stop Me Now"
    assert normalize_metadata_text("HIP-HOP HORRAY") == "Hip-Hop Horray"
    assert normalize_metadata_text("DJ Shadow") == "DJ Shadow"
    assert normalize_metadata_text("Paul McCartney") == "Paul McCartney"
    assert normalize_metadata_text("   ") is None
    assert normalize_metadata_text(None) is None


def test_resolve_custom_metadata_url_radio_paradise_web_player():
    rp_global = metadata_feed.resolve_custom_metadata_url("https://radioparadise.com/player/info/global")
    assert rp_global == metadata_feed.FeedSpec(
        kind="radio_paradise",
        url="https://api.radioparadise.com/api/now_playing?chan=3",
        source="custom",
        channel="3",
    )


def test_discover_embedded_radioking_widget_ignores_blog_rss():
    blog_rss = b"""<?xml version="1.0"?><rss><channel><item><title>Station News Update</title></item></channel></rss>"""
    rk_json = json.dumps({
        "artist": "Letta Mbulu",
        "title": "Down by the River",
        "album": "Sweet Juju",
        "cover": "https://image.radioking.io/radios/38120/cover.jpg",
    }).encode()
    page_html = (
        '<!doctype html><html><head>'
        '<link rel="alternate" type="application/rss+xml" href="https://station.example.org/feed/" />'
        '</head><body>'
        '<iframe src="https://player.radioking.io/supag/?f=h"></iframe>'
        '</body></html>'
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://station.example.org/":
            return httpx.Response(200, content=page_html, headers={"content-type": "text/html"})
        if str(request.url) == "https://station.example.org/feed/":
            return httpx.Response(200, content=blog_rss, headers={"content-type": "application/rss+xml"})
        if str(request.url) == "https://api.radioking.io/widget/radio/supag/track/current":
            return httpx.Response(200, content=rk_json, headers={"content-type": "application/json"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(client=client, clock=_FakeClock())
        poller.touch("s1")
        spec = metadata_feed.resolve_custom_metadata_url("https://station.example.org/")
        track = poller.poll_if_due("s1", spec)
        assert track == metadata_feed.LiveTrack(
            artist="Letta Mbulu",
            title="Down by the River",
            album="Sweet Juju",
            cover_url="https://image.radioking.io/radios/38120/cover.jpg",
            source="custom",
        )


def test_discover_spa_script_bundle_ranks_by_channel_hint():
    page_html = (
        '<!doctype html><html><head>'
        '<script type="module" src="/assets/app-abc123.js"></script>'
        '</head><body></body></html>'
    ).encode()
    bundle_js = (
        'const channels = ['
        '"https://streams.example.net/api/nowplaying/bebop",'
        '"https://streams.example.net/api/nowplaying/afro_jazz"'
        '];'
    ).encode()
    azura_json = json.dumps({
        "now_playing": {
            "song": {
                "artist": "Fela Kuti",
                "title": "Zombie",
                "art": "https://cdn.example.net/covers/zombie.jpg",
            }
        }
    }).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://radio.example.de/streams/afro-jazz":
            return httpx.Response(200, content=page_html, headers={"content-type": "text/html"})
        if url == "https://radio.example.de/assets/app-abc123.js":
            return httpx.Response(200, content=bundle_js, headers={"content-type": "application/javascript"})
        if url == "https://streams.example.net/api/nowplaying/afro_jazz":
            return httpx.Response(200, content=azura_json, headers={"content-type": "application/json"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(client=client, clock=_FakeClock())
        poller.touch("s2")
        spec = metadata_feed.resolve_custom_metadata_url("https://radio.example.de/streams/afro-jazz")
        track = poller.poll_if_due("s2", spec)
        assert track == metadata_feed.LiveTrack(
            artist="Fela Kuti",
            title="Zombie",
            cover_url="https://cdn.example.net/covers/zombie.jpg",
            source="custom",
        )


def test_discover_html_now_playing_cover_img_fallback():
    page_html = (
        '<!doctype html><html><body>'
        '<img src="https://cdn.example.ch/covers/50/100708.jpg" '
        'alt="Dee Dee Bridgewater - Permit Me To Introduce You To...">'
        '</body></html>'
    ).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://jazz.example.ch/en":
            return httpx.Response(200, content=page_html, headers={"content-type": "text/html"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(client=client, clock=_FakeClock())
        poller.touch("s3")
        spec = metadata_feed.resolve_custom_metadata_url("https://jazz.example.ch/en")
        track = poller.poll_if_due("s3", spec)
        assert track == metadata_feed.LiveTrack(
            artist="Dee Dee Bridgewater",
            title="Permit Me To Introduce You To...",
            cover_url="https://cdn.example.ch/covers/50/100708.jpg",
            source="custom",
        )


def test_relay_preserves_external_artwork_when_icy_arrives():
    import asyncio
    from integrations.radio import relay

    meta_text = b"StreamTitle='Massive Attack - Teardrop';"
    pad = (16 - (len(meta_text) % 16)) % 16
    meta_block = bytes([(len(meta_text) + pad) // 16]) + meta_text + (b"\x00" * pad)

    class _FakeUpstream:
        async def aiter_raw(self):
            yield b"aaaa"  # before first metaint (8 bytes)
            yield b"bbbb" + meta_block + b"cccc"

    class _FakeTracker:
        def __init__(self):
            self.calls = []

        def set_title(self, raw, *, source=None, cover_url=None, album=None):
            self.calls.append((raw, source, cover_url, album))

        def tick(self):
            pass

        def close(self):
            pass

    ext_track = metadata_feed.LiveTrack(
        artist="Massive Attack",
        title="Teardrop",
        album="Mezzanine",
        cover_url="https://cdn.example.org/teardrop.jpg",
        source="auto",
    )

    async def external_poll():
        return ext_track

    tracker = _FakeTracker()

    async def run():
        chunks = []
        async for c in relay.relay_body(_FakeUpstream(), 8, False, tracker, external_poll=external_poll):
            chunks.append(c)
        return chunks

    asyncio.run(run())
    assert tracker.calls
    assert all(cover == "https://cdn.example.org/teardrop.jpg" for _, _, cover, _ in tracker.calls)
    assert all(album == "Mezzanine" for _, _, _, album in tracker.calls)


def test_poller_deduplicates_in_flight_polls():
    import threading

    clock = _FakeClock(1000.0)
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5.0)
        return httpx.Response(
            200,
            json={"artist": "Boards of Canada", "title": "Roygbiv"},
            headers={"content-type": "application/json"},
        )

    poller = metadata_feed.MetadataFeedPoller(
        clock=clock,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    spec = metadata_feed.FeedSpec(kind="generic_json", url="https://radio.example.org/now.json", source="auto")
    poller.touch("s1")

    t1 = threading.Thread(target=poller.poll_if_due, args=("s1", spec))
    t1.start()
    assert started.wait(timeout=2.0)
    assert poller.is_due("s1", spec) is False
    # Concurrent call returns immediately without firing a second HTTP request.
    assert poller.poll_if_due("s1", spec) is None
    release.set()
    t1.join(timeout=5.0)

    assert calls == 1
    assert poller.cached("s1") is not None
    assert poller.cached("s1").raw_title == "Boards Of Canada - Roygbiv"


def test_store_discovered_feed_crud(tmp_path):
    from integrations.radio.store import RadioStore

    store = RadioStore(tmp_path / "radio.sqlite3")
    assert store.get_discovered_feed("s1") is None

    store.save_discovered_feed("s1", "https://station.example.org/api/now.json", "generic_json", 1234.0)
    saved = store.get_discovered_feed("s1")
    assert saved == {
        "active_url": "https://station.example.org/api/now.json",
        "resolved_kind": "generic_json",
        "discovered_at": 1234.0,
    }

    store.save_discovered_feed("s1", "https://station.example.org/api/v2/now.json", "generic_json", 2000.0)
    assert store.get_discovered_feed("s1")["active_url"] == "https://station.example.org/api/v2/now.json"

    store.delete_discovered_feed("s1")
    assert store.get_discovered_feed("s1") is None


def test_poller_persists_discovered_feed_across_restart(tmp_path):
    from integrations.radio.store import RadioStore

    store = RadioStore(tmp_path / "radio.sqlite3")
    requested_urls: list[str] = []
    current_track = {"artist": "Artist B", "title": "Track B", "cover_url": "https://cdn.example.org/b.jpg"}

    def handler(request):
        url = str(request.url)
        requested_urls.append(url)
        if url == "https://station.example.org/":
            return httpx.Response(
                200,
                text='<html><head><link rel="alternate" type="application/json" href="/api/now.json"></head></html>',
                headers={"content-type": "text/html"},
            )
        if url == "https://station.example.org/api/now.json":
            return httpx.Response(200, json=current_track, headers={"content-type": "application/json"})
        return httpx.Response(404)

    spec = metadata_feed.FeedSpec(kind="auto_url", url="https://station.example.org/", source="auto")

    # First run: discovers /api/now.json from homepage and persists it.
    poller1 = metadata_feed.MetadataFeedPoller(
        clock=_FakeClock(1000.0),
        wall_clock=lambda: 5000.0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    poller1.touch("s1")
    track1 = poller1.poll_if_due("s1", spec, store=store)
    assert track1 is not None
    assert track1.raw_title == "Artist B - Track B"
    assert track1.cover_url == "https://cdn.example.org/b.jpg"
    assert requested_urls == [
        "https://station.example.org/",
        "https://station.example.org/api/now.json",
    ]
    assert store.get_discovered_feed("s1") == {
        "active_url": "https://station.example.org/api/now.json",
        "resolved_kind": "generic_json",
        "discovered_at": 5000.0,
    }

    # Simulate server restart with a brand-new poller and a new track C.
    requested_urls.clear()
    current_track.update({"artist": "Artist C", "title": "Track C", "cover_url": "https://cdn.example.org/c.jpg"})
    poller2 = metadata_feed.MetadataFeedPoller(
        clock=_FakeClock(2000.0),
        wall_clock=lambda: 6000.0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    poller2.touch("s1")
    track2 = poller2.poll_if_due("s1", spec, store=store)
    assert track2 is not None
    assert track2.raw_title == "Artist C - Track C"
    assert track2.cover_url == "https://cdn.example.org/c.jpg"
    # Went straight to the persisted API URL without re-fetching the homepage.
    assert requested_urls == ["https://station.example.org/api/now.json"]


def test_poller_invalidates_stale_persisted_feed_and_rediscovers(tmp_path):
    from integrations.radio.store import RadioStore

    store = RadioStore(tmp_path / "radio.sqlite3")
    store.save_discovered_feed("s1", "https://station.example.org/api/old.json", "generic_json", 1000.0)
    clock = _FakeClock(1000.0)
    requested_urls: list[str] = []

    def handler(request):
        url = str(request.url)
        requested_urls.append(url)
        if url == "https://station.example.org/api/old.json":
            return httpx.Response(404)
        if url == "https://station.example.org/":
            return httpx.Response(
                200,
                text='<html><head><link rel="alternate" type="application/json" href="/api/new.json"></head></html>',
                headers={"content-type": "text/html"},
            )
        if url == "https://station.example.org/api/new.json":
            return httpx.Response(
                200,
                json={"artist": "Artist D", "title": "Track D", "cover_url": "https://cdn.example.org/d.jpg"},
                headers={"content-type": "application/json"},
            )
        return httpx.Response(404)

    poller = metadata_feed.MetadataFeedPoller(
        clock=clock,
        wall_clock=lambda: 7000.0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    spec = metadata_feed.FeedSpec(kind="auto_url", url="https://station.example.org/", source="auto")
    poller.touch("s1")

    # First poll hits the stale persisted URL, fails, and invalidates it in the store.
    assert poller.poll_if_due("s1", spec, store=store) is None
    assert store.get_discovered_feed("s1") is None
    assert requested_urls == ["https://station.example.org/api/old.json"]

    # After backoff, the next poll rediscovers /api/new.json and persists it.
    clock.advance(60.0)
    poller.touch("s1")
    track = poller.poll_if_due("s1", spec, store=store)
    assert track is not None
    assert track.raw_title == "Artist D - Track D"
    assert store.get_discovered_feed("s1")["active_url"] == "https://station.example.org/api/new.json"


def test_ella_player_and_mount_use_same_live_song():
    page = metadata_feed.resolve_custom_metadata_url("https://www.ella-radio.de/streams/afro-jazz")
    for url in (
        "https://stream.ella-radio.de/ella-afro-jazz/mp3-192/?ref=ffa0",
        "https://ella.stream44.radiohost.de/ella-afro-jazz_mp3-192",
    ):
        spec = metadata_feed.detect_from_stream_url(url)
        assert spec.url == page.url == "https://jazz.streams.radio-app.eu/api/nowplaying/afro_jazz"
        assert spec.source == "auto"
    payload = {"now_playing": {"remaining": 17, "song": {
        "artist": "The Sorcerers", "title": "Arid Plain", "art": "https://example.org/art.jpg",
    }}}
    assert metadata_feed.parse_feed_payload(page, json.dumps(payload).encode()) == metadata_feed.LiveTrack(
        "The Sorcerers", "Arid Plain", cover_url="https://example.org/art.jpg",
        next_refresh_seconds=17, source="custom",
    )


def test_global_replaces_old_saved_channel(tmp_path):
    from integrations.radio.store import RadioStore

    store = RadioStore(tmp_path / "radio.sqlite3")
    spec = metadata_feed.detect_from_stream_url("https://stream.radioparadise.com/global-128")
    store.save_discovered_feed("rp", "https://api.radioparadise.com/api/now_playing?chan=5", spec.kind, 1)

    def handler(request):
        assert request.url.params["chan"] == "3"
        return httpx.Response(200, json={"artist": "Guinga", "title": "Cheio de Dedos"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        poller = metadata_feed.MetadataFeedPoller(client=client)
        poller.touch("rp")
        assert poller.poll_if_due("rp", spec, store=store).artist == "Guinga"
        assert store.get_discovered_feed("rp")["active_url"] == spec.url


def test_relay_does_not_roll_back_new_stream_title_to_cached_feed():
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from integrations.radio import relay

    class Stream:
        async def aiter_raw(self):
            yield b"aaaa"
            yield b"bbbb\x02" + b"StreamTitle='New - Song';".ljust(32, b"\0")
            yield b"cccc"

    tracker = Mock()
    cached = metadata_feed.LiveTrack("Old", "Song", album="Old Album", source="custom")

    async def run():
        return [chunk async for chunk in relay.relay_body(
            Stream(), 8, False, tracker, external_poll=AsyncMock(return_value=cached),
        )]

    assert b"".join(asyncio.run(run())) == b"aaaabbbbcccc"
    assert tracker.set_title.call_count == 2
    tracker.set_title.assert_called_with("New - Song", source="icy", cover_url=None, album=None)


def test_custom_icecast_uses_stream_mount_and_avoids_unrelated_channels():
    spec = metadata_feed.resolve_custom_metadata_url(
        "https://example.org/status-json.xsl", stream_url="https://example.org/jazz/?ref=player",
    )
    data = json.dumps({"icestats": {"source": [
        {"listenurl": "https://example.org/pop", "title": "Other - Song"},
        {"listenurl": "https://example.org/jazz", "title": "Jazz - Live"},
    ]}}).encode()
    assert metadata_feed.parse_feed_payload(spec, data).raw_title == "Jazz - Live"
    assert metadata_feed.parse_icecast_shoutcast(data, mount="/rock") is None
