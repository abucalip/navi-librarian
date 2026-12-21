"""D4 provider contracts and shared quota boundaries."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from app.services.layered_cache import LayeredCache
from app.services.prefetch_state import Spend, parse_budgets
from discovery.popularity import build_discovery_lookups
from discovery.search.artist_sections import ArtistNetwork, similar_items
from discovery.search.merge import OwnedKeys
from discovery.search.top_songs import top_songs
from integrations import keyed_artists as keyed
from integrations.provider_gate import ProviderGate

BUDGET = {"remaining": lambda: 8, "cancelled": threading.Event()}
NAME = "Cheb Mami"


def response(**body):
    return httpx.Response(200, json=body)


@pytest.fixture
def client(monkeypatch, tmp_path):
    for key in ("TIDAL_CLIENT_ID", "TIDAL_CLIENT_SECRET", "MUSICATLAS_API_KEY", "TASTEDIVE_API_KEY"):
        monkeypatch.setenv(key, "fixture")
    return keyed.KeyedArtists(gate=ProviderGate(tmp_path / "gate", intervals={}), cache=LayeredCache("test"),
                              get=Mock(), post=Mock())


def artist(key, name, followers=0):
    return {"id": key, "type": "artists", "attributes": {"name": name, "numberOfFollowers": followers}}


def test_tidal_page_rank_aliases_and_top_tracks(client):
    client.post.return_value = response(access_token="token", expires_in=3600)
    client.get.side_effect = [
        response(data=[{}], included=[artist("4", NAME, 10), artist("7", NAME, 20)]),
        response(data=[{"type": "artists", "id": i} for i in "1237"],
                 included=[artist("2", "Other"), artist("1", "First"), artist("3", "Alias"), artist("7", NAME)]),
        response(data=[{"type": "tracks", "id": i} for i in "123"],
                 included=[{"type": "tracks", "id": i, "attributes": {"title": title, "popularity": score}}
                           for i, title, score in [("1", "B", .2), ("2", "A (Live)", .4), ("3", "A", .9)]]),
    ]
    owned = OwnedKeys(None)
    owned.artist_lookup = SimpleNamespace(aliases={"first": {"a"}, "alias": {"a"}})
    network = ArtistNetwork(Mock(), Mock(), Mock(), lambda _: None, Mock(), keyed=client, ytmusic=Mock())
    network.ytmusic.fetch.return_value = []
    rows = similar_items(network, NAME, None, owned, known_mbid="m",
                         seed_tags_lookup=lambda _: (set(), False), **BUDGET)["items"]
    assert [row["name"] for row in rows] == ["First", "Other"]
    assert rows[0]["reasons"] == ["TIDAL similar artist"]
    assert client.get.call_args.args[0].endswith("/7/relationships/similarArtists")
    for _ in range(2):
        songs = top_songs(network, NAME, None, None, mbid=None, **BUDGET)["items"]
        assert [row["name"] for row in songs] == ["A", "B"]
        assert songs[0]["source"] == "tidal" and songs[0]["listen_count"] is None
    assert client.get.call_count == 3 and client.post.call_count == 1


def test_ambiguous_seed_and_unconfigured_providers(client, monkeypatch):
    client.post.return_value = response(access_token="token", expires_in=3600)
    client.get.return_value = response(data=[{}], included=[artist("1", "Khaled"), artist("2", "Khaled"),
                                                          artist("3", "DJ Khaled", 1000)])
    assert client.fetch("Khaled", "related") == (None, [])
    assert client.get.call_count == 1
    lookup = SimpleNamespace(aliases={"seed": {"1", "2"}})
    assert client.fetch("Seed", "related", lookup=lookup) == (None, [])
    assert client.fetch(NAME, "related", remaining=lambda: 0) is None
    monkeypatch.delenv("TIDAL_CLIENT_SECRET")
    assert keyed.KeyedArtists(spend=Spend({"tidal": 1})).enabled == ()


def test_sequential_fallback_and_retry(client, monkeypatch):
    taste = Mock(return_value=response(similar={"info": [{"type": "music", "name": NAME}],
                                               "results": [{"name": "Last"}, {"type": "movie", "name": "No"}]}))
    monkeypatch.setattr(keyed, "_taste_request", taste)
    client.post.side_effect = [httpx.ReadTimeout("timeout"), response(artists=[{"name": "Next"}]),
                               httpx.Response(500), response(artists=[])]
    assert client.fetch(NAME, "related") == ("musicatlas", [{"name": "Next"}])
    taste.assert_not_called()
    assert client.fetch(NAME, "related") == ("tastedive", [{"name": "Last"}])
    assert client.post.call_count == 4


def test_prefetch_budget_and_identity(client, monkeypatch):
    spend = Spend(parse_budgets("musicatlas=1,tastedive=1"))
    client = keyed.KeyedArtists(spend=spend, gate=client.gate, post=Mock(return_value=response(artists=[])),
                                cache=client.cache)
    taste = Mock(return_value=response(similar={"info": [{"type": "music", "name": "Wrong"}],
                                               "results": [{"name": "Ignored"}]}))
    monkeypatch.setattr(keyed, "_taste_request", taste)
    assert client.fetch(NAME, "related") == (None, [])
    assert client.fetch("Other Seed", "related") is None
    assert spend.cap_reached == {"musicatlas", "tastedive"}
    assert not spend.not_named
    assert taste.call_count == client.post.call_count == 1


def test_deep_dive_after_youtube_miss(client, monkeypatch):
    monkeypatch.setenv("DEEZER_ENABLED", "false")
    monkeypatch.setattr(keyed, "shared_gate", lambda: client.gate)
    monkeypatch.setattr("integrations.ytmusic.client.ArtistClient.artist", lambda *_: {})
    post = Mock(side_effect=[httpx.Response(401), response(artists=[{"name": "One"}, {"name": "Two"}])])
    lookups = build_discovery_lookups(cache_get=lambda *a, **kw: None, cache_set=Mock(), is_album_candidate=bool,
                                      http_get=Mock(return_value=response(artists=[])), http_post=post, lane=Mock())
    assert lookups.similar_artists(NAME, 1) == [{"artist": "One", "similarity": 1.0}]


@pytest.mark.parametrize("provider,limit,window", [("musicatlas", 100, 86400), ("tastedive", 300, 3600)])
def test_rolling_quota_shared_across_connections(tmp_path, provider, limit, window):
    now = 86399
    web, worker = [ProviderGate(tmp_path / "gate", clock=lambda: now, intervals={}) for _ in range(2)]
    for i in range(limit):
        assert (web if i % 2 else worker).reserve(provider, 0)
    now += window - 1
    assert not worker.reserve(provider, 0)
    now += 1
    assert web.reserve(provider, 0)
    assert not ProviderGate(tmp_path).reserve(provider, 0)


def test_precompute_does_not_discard_atlas_quota_or_mask_interactive_lookup(client, monkeypatch):
    monkeypatch.delenv("TIDAL_CLIENT_ID")
    monkeypatch.delenv("TASTEDIVE_API_KEY")
    post = Mock(return_value=response(artists=[{"name": "Neighbor"}]))
    provider = keyed.KeyedArtists(gate=client.gate, post=post)
    network = ArtistNetwork(Mock(), Mock(), Mock(), lambda _: None, Mock(), keyed=provider)
    options = dict(known_mbid="m", seed_tags_lookup=lambda _: (set(), False), **BUDGET)
    assert not similar_items(network, NAME, None, OwnedKeys(None), refresh=True, **options)["items"]
    post.assert_not_called()
    rows = similar_items(network, NAME, None, OwnedKeys(None), **options)["items"]
    assert rows[0]["reasons"] == ["MusicAtlas similar artist"]
    network.cache_write.assert_not_called()
