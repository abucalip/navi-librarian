"""D0 network and cache boundaries across interactive and worker paths."""

from unittest.mock import Mock

import httpx
import pytest

from app.api import metadata
from app.services import album_page_sources as albums
from app.services import artist_photo_sources, deezer_artist_bio, owned_prefetch
from integrations.deezer import artist, gate


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv("DEEZER_ENABLED", raising=False)
    monkeypatch.setattr(gate, "_circuit", gate.Circuit())


def links(get, write):
    return albums.load_album_links(
        "A", "B", "rg", apple=lambda: ("https://music.apple.com/album/1", False),
        json_get=albums.json_or_none(get), mb_get=get, read=lambda *_: None, write=write)


def test_disabled_keeps_cache_and_skips_all_network_and_negative_marks(monkeypatch):
    monkeypatch.setenv("DEEZER_ENABLED", "False")
    client, write, pacer = Mock(), Mock(), Mock()
    monkeypatch.setattr(metadata, "_EXTERNAL_HTTP", client)
    miss = Mock(return_value=None)
    assert artist.search_artist_id(client.get, Mock(return_value={"id": 7}), write, "A") == 7
    assert artist.related_artists(client.get, miss, write, 7, pacer=pacer) == []
    assert artist.top_tracks(client.get, miss, write, 7, pacer=pacer) == []
    assert deezer_artist_bio.lookup_artist_biography(client, "A") == (None, False)
    assert artist_photo_sources.lookup_deezer_artist_photo(client.get, "A") == (None, False)
    assert albums.deezer_year_remembered(miss, write, client.get, "A", "B") is None
    assert not albums.fetch_album_details(client.get, "A", "B")[1]
    with pytest.raises(ValueError):
        metadata._search_deezer_artwork("A B")
    loaded = links(client.get, write)
    assert loaded.persist and "deezer" not in loaded.value
    assert owned_prefetch.run_once(None, None, environ={
        "DEEZER_ENABLED": "false", "OWNED_PREFETCH_BUDGETS": "deezer=10"}) is None
    assert not client.mock_calls
    pacer.wait.assert_not_called()
    write.assert_not_called()


def test_denials_shared_across_services_and_cooldown_escalates(monkeypatch):
    clock = Mock(return_value=0)
    monkeypatch.setattr(gate, "time", Mock(monotonic=clock))
    get = Mock(side_effect=[httpx.Response(code) for code in (401, 403, 410, 403, 200)])
    write = Mock()
    assert gate.available()
    assert albums.deezer_year_answer(get, "A", "B") == (None, False)
    assert artist_photo_sources.lookup_deezer_artist_photo(get, "A") == (None, False)
    assert gate.available()
    assert links(get, write).persist
    assert not gate.available()
    assert links(get, write).persist
    assert get.call_count == 3
    write.assert_not_called()
    clock.return_value = 1800
    assert gate.available()
    albums.deezer_year_answer(get, "A", "B")
    clock.return_value = 5399
    assert not gate.available()
    clock.return_value = 5400
    assert gate.available()
    get.side_effect = None
    get.return_value = httpx.Response(200, json={"data": []})
    assert albums.deezer_year_answer(get, "A", "B") == (None, True)
    get.return_value = httpx.Response(403)
    albums.deezer_year_answer(get, "A", "B")
    assert gate.available()


@pytest.mark.parametrize("code", [4, 100, "200", 300])
def test_json_denials_trip_without_writing_misses(code):
    get = Mock(return_value=httpx.Response(200, json={"error": {"code": code}}))
    write = Mock()
    for _ in range(4):
        assert artist.search_artist_id(get, Mock(return_value=None), write, "A", pacer=Mock()) is None
    assert get.call_count == 3
    write.assert_not_called()


def test_transient_responses_do_not_trip_or_cache():
    get = Mock(side_effect=[httpx.Response(code) for code in (403, 401, 429, 403, 410, 503)])
    write = Mock()
    for _ in range(6):
        albums.deezer_year_remembered(Mock(return_value=None), write, get, "A", "B")
    assert get.call_count == 6
    assert gate.available()
    write.assert_not_called()
