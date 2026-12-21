"""Public artist-only Innertube fixtures and fallback ordering."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from gate_fakes import FreeLane

from app.services import artist_photo_sources as photos
from app.services.layered_cache import LayeredCache
from discovery.popularity import build_discovery_lookups
from discovery.search.artist_sections import ArtistNetwork, similar_items
from discovery.search.merge import OwnedKeys
from discovery.search.providers import YouTubeMusicSearch
from discovery.search.top_songs import top_songs
from integrations.ytmusic.client import ArtistClient

SEED = "UC" + "a" * 22
OTHER = "UC" + "b" * 22
PHOTO = "https://yt3.googleusercontent.com/photo"


def text(value, **kwargs):
    return {"runs": [{"text": value, **kwargs}]}


def endpoint(channel, kind="ARTIST"):
    return {"browseEndpoint": {"browseId": channel, "browseEndpointContextSupportedConfigs": {
        "browseEndpointContextMusicConfig": {"pageType": "MUSIC_PAGE_TYPE_" + kind}}}}


def columns(*fields):
    return [{"musicResponsiveListItemFlexColumnRenderer": {"text": value}} for value in fields]


def candidate(name="Seed", channel=SEED, count="3M", kind="ARTIST"):
    return {"musicResponsiveListItemRenderer": {"navigationEndpoint": endpoint(channel, kind),
            "flexColumns": columns(text(name), text("Artist • " + count + " monthly audience"))}}


def page(renderer, sections):
    content = {"sectionListRenderer": {"contents": sections}}
    return {"contents": {renderer: {"tabs": [{"tabRenderer": {"content": content}}]}}}


def search(*items):
    return page("tabbedSearchResultsRenderer", [
        {"musicShelfRenderer": {"title": text("Artists"), "contents": items}}])


def song(name, length="", kind="ATV"):
    watch = {"watchEndpoint": {"videoId": name, "watchEndpointMusicSupportedConfigs": {
        "watchEndpointMusicConfig": {"musicVideoType": "MUSIC_VIDEO_TYPE_" + kind}}}}
    return {"musicResponsiveListItemRenderer": {"flexColumns": columns(
        text(name, navigationEndpoint=watch), text("Seed", navigationEndpoint=endpoint(SEED)), text(length))}}


def browse(name="Seed - Topic"):
    items = [{"musicTwoRowItemRenderer": {"title": text(label), "navigationEndpoint": endpoint(OTHER)}}
             for label in ("Seed", "Amel - Topic", "أمل", "Amel", "Various Artists", "Karaoke", "Next")]
    shelf = {"header": {"musicCarouselShelfBasicHeaderRenderer": {"title": text("Fans might also like")}},
             "contents": items}
    songs = [song("One"), song("One (Live)", "3:23"), song("Two", "3:02"), song("Long", "15:01"),
             song("Video", "2:45", "UGC"), song("Unknown"), song("Concerto", "29:12")]
    body = page("singleColumnBrowseResultsRenderer", [
        {"musicCarouselShelfRenderer": shelf},
        {"musicShelfRenderer": {"title": text("Top songs"), "contents": songs}}])
    body["header"] = {"musicImmersiveHeaderRenderer": {"title": text(name), "description": text("Bio")}}
    body["microformat"] = {"microformatDataRenderer": {"thumbnail": {"thumbnails": [{"url": PHOTO}]}}}
    return body


def response(data):
    return httpx.Response(200, json=data)


def client_for(*responses):
    store = {}
    client = ArtistClient(Mock(side_effect=responses), lane=FreeLane(), cache=LayeredCache("test"),
                          read=lambda key, ttl: store.get(key), write=store.__setitem__)
    return client, store


def test_shared_browse_and_batch_preserve_rank_and_attribution(monkeypatch):
    queue = {"queueDatas": [{"content": {"playlistPanelVideoRenderer": {"videoId": "One", "lengthText": text("3:45")}}}]}
    client, store = client_for(response(search(candidate(), candidate(channel=OTHER, count="9K"))),
                               response(browse()), response(queue))
    aliases = SimpleNamespace(aliases={"amel": {"1"}, "امل": {"1"}, "seed": {"2"}, "بذره": {"2"}})
    owned = OwnedKeys(None)
    owned.artist_lookup = aliases
    network = ArtistNetwork(Mock(), Mock(), Mock(), lambda key: None, Mock(), ytmusic=YouTubeMusicSearch(client))
    budget = {"remaining": lambda: 6, "cancelled": threading.Event()}
    related = similar_items(network, "بذرة", None, owned, known_mbid="m",
                            seed_tags_lookup=lambda _: (set(), False), **budget)["items"]
    assert [r["name"] for r in related] == ["Amel", "Next"]
    assert related[0]["reasons"] == ["YouTube Music similar artist"]
    assert client.post.call_args.kwargs["json"]["browseId"] == SEED
    assert len(store) == 1
    client.cache.clear()
    assert client.artist("Seed", lookup=aliases)["bio"] == "Bio"
    for provider in ("lookup_deezer_artist_photo", "lookup_apple_artist_photo"):
        monkeypatch.setattr(photos, provider, lambda *_: (None, True))
    image = photos.load_artist_image(None, "Seed", ytmusic=client, lookup=aliases)
    assert image.value["artwork_url"] == PHOTO and image.value["source"] == "YouTube Music"
    assert client.post.call_count == 2
    data = SimpleNamespace(artist_lookup=aliases, songs=[])
    items = top_songs(network, "Seed", None, data, mbid=None, **budget)["items"]
    assert [i["name"] for i in items] == ["One", "Two", "Concerto"]
    assert all(i["source"] == "ytmusic" and i["listen_count"] is None for i in items)
    assert client.post.call_args.kwargs["json"]["videoIds"] == ["One", "Unknown"]
    assert client.lane.acquired == 3


@pytest.mark.parametrize("rows", [
    [], [candidate("DJ Seed")], [candidate(kind="USER_CHANNEL")],
    [candidate(), candidate(channel=OTHER)], [candidate(count="")],
])
def test_no_confident_match_is_short_lived(rows):
    client, store = client_for(response(search(*rows)), response(search(candidate("Other"))))
    assert client.artist("Seed") == client.artist("Seed") == {}
    assert client.post.call_count == 1
    client.cache.clear()
    next(iter(store.values()))["expires"] = 0
    assert client.artist("Seed") == {}
    assert client.post.call_count == 2


@pytest.mark.parametrize("failure", [httpx.Response(429), httpx.Response(503), httpx.ReadTimeout("late"), response({})])
def test_transient_failure_does_not_poison_cache(failure):
    client, store = client_for(failure, response(search(candidate())), response(browse("Someone else")))
    assert client.artist("Seed") is None
    assert not store
    assert client.artist("Seed") == {}
    assert client.post.call_count == 3


def test_deep_dive_falls_back_when_deezer_disabled(monkeypatch):
    monkeypatch.setenv("DEEZER_ENABLED", "false")
    monkeypatch.setattr("integrations.ytmusic.client.Lane", lambda *_: FreeLane())
    monkeypatch.setattr("integrations.ytmusic.client.shared_gate", lambda: None)
    monkeypatch.setattr("integrations.ytmusic.client._CACHE", LayeredCache("test"))
    get = Mock(return_value=response({"artists": []}))
    post = Mock(side_effect=[response(search(candidate())), response(browse())])
    lookups = build_discovery_lookups(cache_get=lambda *a, **kw: None, cache_set=Mock(), is_album_candidate=bool,
                                      http_get=get, http_post=post, lane=FreeLane())
    assert lookups.similar_artists("Seed", 1) == [{"artist": "Amel", "similarity": 1.0}]
    assert post.call_count == 2 and get.call_count == 1


def test_primaries_short_circuit_youtube():
    network = ArtistNetwork(Mock(), Mock(), Mock(), lambda key: None, Mock(), listenbrainz=Mock(),
                            deezer=Mock(), ytmusic=Mock())
    network.listenbrainz.similar.return_value = [{"name": "First"}]
    network.listenbrainz.top_recordings.return_value = []
    network.deezer.top_tracks.return_value = [{"name": "One", "listen_count": None,
                                               "album": None, "recording_mbid": None}]
    budget = {"remaining": lambda: 6, "cancelled": threading.Event()}
    rows = similar_items(network, "Seed", None, OwnedKeys(None), known_mbid="m",
                         seed_tags_lookup=lambda _: (set(), False), **budget)["items"]
    assert rows[0]["name"] == "First"
    assert top_songs(network, "Seed", None, None, mbid="m", **budget)["items"][0]["source"] == "deezer"
    network.deezer.similar.assert_not_called()
    network.ytmusic.fetch.assert_not_called()


def test_deadline_and_gate_refusal_leave_no_marks():
    client, store = client_for()
    assert client.artist("Seed", remaining=lambda: 0) is None
    client.lane = FreeLane(grant=False)
    assert client.artist("Seed") is None
    client.post.assert_not_called()
    assert not store


def test_prefetch_spends_one_slot_per_request_and_stops_before_browse():
    from app.services.owned_prefetch import prefetch_network
    from app.services.prefetch_state import Spend

    post = Mock(return_value=response(search(candidate())))
    lib = Mock(_discovery_settings_read=lambda: {}, _metadata_cache_get=lambda *_: None)
    spend = Spend({"ytmusic": 1}, post=post)
    net = prefetch_network(lib, spend)
    net.ytmusic.client.lane = FreeLane()
    net.ytmusic.client.cache = LayeredCache("test")
    assert net.ytmusic.client.artist("Seed") is None
    assert spend.cap_reached == {"ytmusic"}
    assert post.call_count == 1
    lib._metadata_cache_set.assert_not_called()
    assert prefetch_network(lib, Spend({"apple": 1})).ytmusic is None


def test_concurrent_artist_sections_share_one_search_and_browse():
    from concurrent.futures import ThreadPoolExecutor

    started, release = threading.Event(), threading.Event()
    client, _ = client_for()

    def post(url, **kwargs):
        if url.endswith("/search"):
            started.set()
            assert release.wait(2)
            return response(search(candidate()))
        return response(browse())

    client.post.side_effect = post
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.artist, "Seed")
        assert started.wait(2)
        second = pool.submit(client.artist, "Seed")
        release.set()
        assert first.result()["photo"] == second.result()["photo"] == PHOTO
    assert client.post.call_count == 2


def test_photo_miss_never_outlives_provider_miss_or_masks_a_timeout(monkeypatch):
    for provider in ("lookup_deezer_artist_photo", "lookup_apple_artist_photo", "lookup_wikipedia_artist_photo"):
        monkeypatch.setattr(photos, provider, lambda *_: (None, True))
    client = Mock()
    client.artist.return_value = {}
    assert photos.load_artist_image(None, "Seed", ytmusic=client).memory_ttl == 3600
    client.artist.return_value = None
    failure = photos.load_artist_image(None, "Seed", ytmusic=client)
    assert failure.memory_ttl is None and failure.value["retryable"]
