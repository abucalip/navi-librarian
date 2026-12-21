"""D3 provider boundaries, cache policy and interactive photo selection."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from gate_fakes import FreeLane

from app.api import metadata
from app.services import artist_photo_sources as photos, owned_prefetch, prefetch_state
from app.services.layered_cache import LayeredCache
from integrations import artist_metadata as artists

MBID = "634ef2ec-ffe2-4846-ba68-156f852bf5cb"
PHOTO = "https://images.example.org/artist.jpg"
PROFILE = "An Algerian singer who is known for his collaborations with [a=Sting]."


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    store = {}
    monkeypatch.setattr(artists, "_CACHE", LayeredCache("test"))
    monkeypatch.setattr(artists.persistent_metadata, "read", lambda key, ttl: store.get(key))
    monkeypatch.setattr(artists.persistent_metadata, "write", store.__setitem__)
    monkeypatch.setattr(artists.provider_gate, "Lane", lambda *_: FreeLane())
    monkeypatch.setenv("FANART_API_KEY", "test-key")
    return store


def response(body, status=200):
    return httpx.Response(status, json=body, request=httpx.Request("GET", "https://example.org"))


def test_fanart_only_trusts_matching_mbid_and_uses_header(monkeypatch):
    get = Mock(return_value=response({"mbid_id": MBID, "artistthumb": [{"url": PHOTO}]}))
    assert artists.fanart(get, "Cheb Mami", mbid="../unsafe") == (None, True)
    monkeypatch.delenv("FANART_API_KEY")
    assert artists.fanart(get, "Cheb Mami", mbid=MBID) == (None, True)
    get.assert_not_called()
    monkeypatch.setenv("FANART_API_KEY", "test-key")
    other = MBID.replace("63", "73")
    assert artists.fanart(get, "Cheb Mami", mbid=other) == (None, True)
    assert artists.fanart(get, "Cheb Mami", mbid=MBID)[0]["artwork_url"] == PHOTO
    assert get.call_args.args[0].endswith("/music/" + MBID)
    assert get.call_args.kwargs["headers"] == {"api-key": "test-key"}
    artists._CACHE.clear()
    assert artists.fanart(get, "Cheb Mami", mbid=MBID)[0]["source"] == "Fanart.tv"
    assert get.call_count == 2


def test_ambiguous_crosswalk_never_selects_a_provider_id():
    graph = SimpleNamespace(groups={"a": ["a", "b"]}, evidence={
        "a": {"ids": {"mbid": [MBID], "discogs": ["1"]}},
        "b": {"ids": {"discogs": ["2"]}}})
    data = SimpleNamespace(artist_identities=graph, artist_lookup=Mock())
    data.artist_lookup.match.return_value = (set(), {"a"}, set())
    assert artists.provider_id(data, "Alias", "mbid") == MBID
    assert artists.provider_id(data, "Alias", "discogs") is None
    data.artist_lookup.match.return_value = ({"a", "b"}, set(), set())
    assert artists.provider_id(data, "Alias", "mbid") is None


@pytest.mark.parametrize("name,url,count", [
    ("DJ Khaled", PHOTO, 1), ("Cheb Mami", "http://unsafe.example.org/image", 1),
    ("Cheb Mami", "https:///missing.host", 1), ("Cheb Mami", PHOTO, 2)])
def test_audiodb_rejects_mismatches_broken_urls_and_collisions(name, url, count):
    get = Mock(return_value=response({"artists": [{"strArtist": name, "strArtistThumb": url}] * count}))
    assert artists.audiodb(get, "Cheb Mami") == (None, True)
    assert artists.audiodb(get, "Khaled") == (None, True)
    assert get.call_count == 1


def test_audio_search_alias_and_exact_mbid():
    lookup = SimpleNamespace(aliases={"cheb mami": {"1"}, "mami": {"1"}})
    get = Mock(return_value=response({"artists": [
        {"strArtist": "Mami", "strArtistThumb": PHOTO, "strMusicBrainzID": MBID}]}))
    photo, ok = artists.audiodb(get, "Cheb Mami", lookup=lookup, mbid=MBID)
    assert ok and photo["source"] == "TheAudioDB"
    assert get.call_args.args[0].endswith("/123/search.php")
    assert get.call_args.kwargs["params"] == {"s": "Cheb Mami"}


def test_only_definitive_miss_cached_for_one_hour(isolated):
    get = Mock(side_effect=[httpx.ReadTimeout("slow"), response({}, 429), response({}, 500),
                            response({}), response({"artists": None})])
    for _ in range(4):
        assert artists.audiodb(get, "Cheb Mami") == (None, False)
        assert not isolated
    assert artists.audiodb(get, "Cheb Mami") == (None, True)
    assert next(iter(isolated.values()))["expires"] - artists.time.time() == pytest.approx(3600, abs=1)
    assert artists.audiodb(get, "Cheb Mami") == (None, True)
    assert get.call_count == 5


def test_hedge_returns_before_slow_primary_finishes(monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def slow(*_args):
        started.set()
        assert release.wait(3)
        return None, False

    def fast(*_args):
        assert started.wait(1)
        return {"artwork_url": PHOTO}, True

    monkeypatch.setattr(photos, "_photo_sources", lambda **_: {"first": slow, "second": fast})
    monkeypatch.setattr(photos, "_HEDGE", .02)
    try:
        result = photos.load_artist_image(None, "Cheb Mami")
        assert result.value["artwork_url"] == PHOTO
        assert not release.is_set()
    finally:
        release.set()


def test_prefetch_respects_opt_in_cap(monkeypatch):
    monkeypatch.setattr(artists, "provider_id", lambda *_: MBID)
    get = Mock(return_value=response({"mbid_id": MBID, "artistthumb": [{"url": PHOTO}]}))
    spend = prefetch_state.Spend(prefetch_state.parse_budgets("fanart=1,theaudiodb=2"), get=get)
    librarian = SimpleNamespace(_metadata_cache_get=lambda *_: None, _metadata_cache_set=Mock())
    warm, = owned_prefetch.entity_extras(librarian, spend)["artists"]
    assert warm({"name": "Cheb Mami", "mbid": MBID})["source"] == "Fanart.tv"
    assert MBID in librarian._metadata_cache_set.call_args.args[0]
    assert spend.spent["fanart"] == 1 and spend.spent["theaudiodb"] == 0
    assert prefetch_state.provider_of(artists._AUDIO) == "theaudiodb"


@pytest.mark.parametrize("profile", ["Short.", "Chanteur algérien de raï très connu dans le monde entier."])
def test_profile_rejects_stubs_and_non_english(profile):
    assert artists.english_profile(profile) is None


def test_discogs_search_refuses_namesakes_and_verifies_detail():
    row = {"title": "Cheb Mami", "id": 1}
    get = Mock(side_effect=[response({"results": [row, {"title": "Cheb Mami (2)", "id": 2}]})])
    assert artists.discogs_bio(get, "Cheb Mami", "token") == (None, True)
    get.assert_called_once()
    get = Mock(side_effect=[response({"results": [{"title": "Other Name", "id": 1}]}),
                            response({"id": 1, "name": "Other Artist", "profile": PROFILE})])
    assert artists.discogs_bio(get, "Other Name", "token") == (None, True)
    assert get.call_count == 2


def test_discogs_after_wikipedia_before_library(monkeypatch):
    monkeypatch.setattr(metadata.apple_artist_bio, "lookup_artist_biography", lambda *_: (None, True))
    monkeypatch.setattr(metadata.deezer_artist_bio, "lookup_artist_biography", lambda *_: (None, True))
    monkeypatch.setattr(metadata, "_load_wikipedia_artist_bio", lambda _: ("", True))
    monkeypatch.setattr(metadata.album_catalog, "token_for", lambda _: "token")
    monkeypatch.setattr(artists, "provider_id", lambda *_: "12")
    get = Mock(return_value=response({"id": 12, "name": "Mami", "profile": PROFILE}))
    monkeypatch.setattr(metadata._EXTERNAL_HTTP, "get", get)
    local = Mock()
    monkeypatch.setattr(metadata, "_navidrome_artist_bio", local)
    result = metadata._load_artist_bio("Cheb Mami", object())
    assert result.value == {"bio": PROFILE.replace("[a=Sting]", "Sting"), "source": "discogs"}
    assert get.call_args.args[0].endswith("/artists/12")
    local.assert_not_called()
