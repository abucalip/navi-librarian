"""D1 album providers, with no live traffic or sleeps for gate spacing."""
from datetime import date
from threading import Event
from unittest.mock import Mock

import httpx
import pytest

from app.services import album_catalog as catalog, album_links, album_page_sources as pages, prefetch_state
from discovery.search.artist_lookup import ArtistLookup
from discovery.search.multilingual_norm import index_keys, lookup_keys

APPLE = {"wrapperType": "collection", "collectionId": 7, "artistName": "Idir",
         "collectionName": "A Vava (Remastered)", "collectionViewUrl": "https://music.apple.com/album/a/7?x=1",
         "releaseDate": "2001-01-01", "artworkUrl100": "https://example.com/100x100bb.jpg", "trackCount": 2}


def song(number):
    return {"kind": "song", "collectionId": 7, "discNumber": number, "trackNumber": 1,
            "trackName": f"Song {number}", "trackTimeMillis": 95000}


def response(payload, status=200):
    return httpx.Response(status, json=payload, request=httpx.Request("GET", "https://example.com"))


@pytest.fixture
def album(monkeypatch):
    monkeypatch.setenv("DEEZER_ENABLED", "false")
    monkeypatch.setattr(catalog.provider_gate, "shared_gate", lambda: Mock(reserve=Mock(return_value=True)))
    rows = {}
    return catalog.Catalog(lambda key, ttl: rows.get(key), rows.__setitem__, Mock(), "Idir", "A Vava")


def test_disabled_deezer_uses_one_lookup_for_tracks_year_cover_and_link(album):
    album.get.side_effect = [response({"results": [APPLE]}), response({"results": [APPLE, song(2), song(1)]})]
    result, miss = pages.catalog_details(album)
    assert not miss and result["tracks"] == [
        {"track_number": i, "title": f"Song {i}", "duration_seconds": 95} for i in (1, 2)]
    assert result["artwork_url"] == "https://example.com/600x600bb.jpg"
    assert pages.fallback_year(album) == (2001, "iTunes")
    assert pages.apple_page_url(album.read, album.write, album.get, "Idir", "A Vava")[0].endswith("/7")
    assert [call.args[0] for call in album.get.call_args_list] == [catalog.ITUNES + p for p in ("search", "lookup")]
    assert album.get.call_args.kwargs["params"]["entity"] == "song"


def test_discogs_release_link_and_master_year_only(album):
    album.token = "fixture"
    album.get.side_effect = [
        response({"results": []}),
        response({"results": [{"title": "Idir - A Vava", "id": 23, "master_id": 9}]}),
        response({"id": 23, "artists": [{"name": "Idir"}], "title": "A Vava", "year": 2021, "master_id": 9,
                  "tracklist": [{"type_": "heading"}, {"position": "A1", "title": "First", "duration": "3:01"}]}),
        response({"id": 9, "artists": [{"name": "Idir"}], "title": "A Vava", "year": 1976})]
    result, _ = pages.catalog_details(album)
    assert result["year"] == 1976 and result["tracks"][0]["duration_seconds"] == 181
    assert pages.fallback_year(album) == (1976, "Discogs")
    links = pages.load_album_links("Idir", "A Vava", "rg", apple=lambda: (None, False),
                                   json_get=None, mb_get=None, read=album.read, write=album.write, catalog=album)
    assert links.value["discogs"] == "https://www.discogs.com/release/23"
    assert album.get.call_count == 4
    assert all("Authorization" in call.kwargs["headers"] for call in album.get.call_args_list[1:])


@pytest.mark.parametrize("status", [429, 503, 500])
def test_transient_error_is_retryable(album, status):
    album.get.side_effect = [response({}, status), response({"results": []})]
    assert pages.catalog_details(album)[1] is False
    assert not pages.no_match_is_live(album.read, "apple", album.artist, album.album)
    assert album.load("apple") == {}
    assert album.load("apple") == {}
    assert album.get.call_count == 2


def test_ambiguous_compilations_and_wrong_lookup_are_rejected(album):
    rows = [dict(APPLE, artistId=i) for i in (1, 2)]
    album.get.side_effect = [response({"results": rows}), response({"results": [APPLE]}),
                             response({"results": [dict(APPLE, artistName="Various Artists"), song(1), song(2)]})]
    assert album.load("apple") is None
    assert album.load("apple") is None
    assert not album.cached("apple")
    assert not album_links.matches("Khaled", "A", "DJ Khaled", "A")
    assert not album_links.matches("Idir", "A", "Idir", "A (Live)")
    assert not catalog.discogs_tracks([{"position": i, "title": "T"} for i in ("2", "1")])
    assert not catalog.apple_tracks([song(1)], "7", 2)


def test_crosswalk_only_accepts_unique_alias():
    lookup = ArtistLookup.build({"1": "Oum Kalthoum"}, index_keys(["Oum Kalthoum"]),
                                [("1", lookup_keys("أم كلثوم"))])
    assert album_links.matches("Oum Kalthoum", "A", "ام كلثوم", "A - EP", lookup)
    assert not album_links.matches("Oum Kalthoum", "A", "ام كلثوم", "A - EP")


def test_known_ids_batch_is_counted_and_does_not_replace_tracks(album):
    for name, ident in (("A Vava", 7), ("B", 8)):
        album.write(pages.apple_url_store_key("Idir", name), f"https://music.apple.com/album/{ident}")
    album.get.return_value = response({"results": [APPLE, dict(APPLE, collectionId=8, collectionName="B")]})
    spend = prefetch_state.Spend({"apple": 1}, get=album.get)
    catalog.batch_apple(album.read, album.write, spend.get, [{"artist": "Idir", "name": n} for n in ("A Vava", "B")])
    assert album.get.call_args.kwargs["params"] == {"id": "7,8", "entity": "album", "limit": 200}
    assert spend.spent["apple"] == 1
    assert pages.fallback_year(album) == (2001, "iTunes")
    album.get.return_value = response({"results": [APPLE, song(1), song(2)]})
    assert len(album.load("apple")["tracks"]) == 2
    assert album.get.call_count == 2


def test_hedge_returns_without_waiting_for_slow_deezer(album, monkeypatch):
    monkeypatch.setenv("DEEZER_ENABLED", "true")
    released = Event()
    started = Event()
    finished = Event()

    def slow(*args):
        started.set()
        released.wait(3)
        finished.set()
        return {}, True

    monkeypatch.setattr(pages, "fetch_album_details_remembered", slow)
    album.get.side_effect = [response({"results": [APPLE]}), response({"results": [APPLE, song(2), song(1)]})]
    try:
        assert pages.catalog_details(album)[0]["tracks"]
        assert started.is_set() and not finished.is_set()
    finally:
        released.set()


def test_conflicts_prefer_count_then_completeness_and_earlier_year(album, monkeypatch):
    album.count = 2
    track = {"title": "x", "track_number": 1, "duration_seconds": 10}
    answers = {"Deezer": {"tracks": [track], "year": 2020},
               "Discogs": {"tracks": [track, dict(track, duration_seconds=0)], "year": 1976},
               "iTunes": {"tracks": [track, dict(track, title="end")], "year": 2001}}
    monkeypatch.setattr(pages, "_hedge", lambda *args: answers)
    result, _ = pages.catalog_details(album)
    assert result["tracks"] == answers["iTunes"]["tracks"]
    assert result["year"] == 1976
    assert catalog.best_year([("Discogs", 2020), ("iTunes", 1990)]) == (1990, "iTunes")
    assert catalog.year_of(date.today().year + 2) is None and catalog.year_of(1899) is None

def test_unkeyed_worker_does_not_spend_on_discogs_or_uncapped_deezer(album, monkeypatch):
    monkeypatch.setenv("DEEZER_ENABLED", "true")
    album.caps = {"apple": 1, "discogs": 1}
    album.get.return_value = response({"results": []})
    assert pages.catalog_details(album)[1]
    album.get.assert_called_once()
    assert album.get.call_args.args[0] == catalog.ITUNES + "search"


def test_discogs_pressing_without_master_is_never_a_year(album):
    album.token = "fixture"
    album.get.side_effect = [
        response({"results": [{"title": "Idir - A Vava", "id": 23}]}),
        response({"id": 23, "artists": [{"name": "Idir"}], "title": "A Vava", "year": 2021})]
    result = album.load("discogs")
    assert result["year"] is None and result["url"].endswith("/release/23")
