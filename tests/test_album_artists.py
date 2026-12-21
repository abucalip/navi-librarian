"""Tests for multi-artist resolution on album pages (album_artists section)."""

from __future__ import annotations

import threading
from types import SimpleNamespace

from discovery.search.album_artists import local_album_artists, network_album_artists
from discovery.search.album_page import album_sections
from discovery.search.artist_identity import ArtistIdentities
from discovery.search.index import OwnedData, song_entry
from discovery.search.normalize import normalize_key


def _artist(aid: str, name: str, *, mbid: str | None = None) -> dict:
    return {"id": aid, "name": name, "key": normalize_key(name), "album_count": 1, "mbid": mbid}


def _owned_data(
    artists: list[dict], albums: list[dict] | None = None, *, songs: tuple[dict, ...] = (),
) -> OwnedData:
    by_id = {a["id"]: a for a in artists}
    return OwnedData(
        generation=1,
        built_at=0.0,
        artists=tuple(artists),
        albums=tuple(albums or ()),
        songs=songs,
        artists_by_id=by_id,
        original_artists=by_id,
        artist_identities=ArtistIdentities(),
    )


def _fake_network(mb_credits=None, mb_groups=None):
    cache: dict[str, object] = {}

    class FakeMB:
        def release_group_credits(self, rg_mbid, *, remaining, cancelled):
            return list(mb_credits or [])

        def release_groups_named(self, artist, album, *, remaining, cancelled):
            return list(mb_groups or [])

    return SimpleNamespace(
        musicbrainz=FakeMB(),
        cache_read=cache.get,
        cache_write=lambda key, value: cache.__setitem__(key, value),
        refresh_submit=None,
        clock=lambda: 0.0,
        deadline_seconds=5.0,
        sources={},
        album_year=None,
        album_description=None,
        deezer_tracks=None,
    )


def test_local_album_artists_uses_structured_navidrome_artist_ids():
    a1 = _artist("a1", "Ali Farka Touré", mbid="11111111-1111-1111-1111-111111111111")
    a2 = _artist("a2", "Toumani Diabaté", mbid="22222222-2222-2222-2222-222222222222")
    album = {
        "id": "al1", "name": "In the Heart of the Moon",
        "artist": "Ali Farka Touré & Toumani Diabaté",
        "artist_id": "a1", "artist_ids": ("a1", "a2"),
    }
    data = _owned_data([a1, a2], [album])

    items = local_album_artists(data, album, album["artist"])
    assert [(i["name"], i["id"], i["owned"]) for i in items] == [
        ("Ali Farka Touré", "a1", True),
        ("Toumani Diabaté", "a2", True),
    ]
    assert items[0]["artwork_url"] == "/api/owned/artwork/a1"


def test_local_album_artists_does_not_split_verified_duo_or_band():
    band = _artist("b1", "Amadou & Mariam", mbid="33333333-3333-3333-3333-333333333333")
    album = {
        "id": "al2", "name": "Dimanche à Bamako",
        "artist": "Amadou & Mariam", "artist_id": "b1", "artist_ids": ("b1",),
    }
    data = _owned_data([band], [album])

    assert local_album_artists(data, album, album["artist"]) == []


def test_local_album_artists_splits_compound_when_collaborator_is_owned():
    a1 = _artist("a1", "Ali Farka Touré")
    album = {
        "id": "al1", "name": "In the Heart of the Moon",
        "artist": "Ali Farka Touré & Toumani Diabaté",
        "artist_id": "a_joined", "artist_ids": ("a_joined",),
    }
    data = _owned_data([a1], [album])

    items = local_album_artists(data, album, album["artist"])
    assert [(i["name"], i["owned"], i["id"]) for i in items] == [
        ("Ali Farka Touré", True, "a1"),
        ("Toumani Diabaté", False, None),
    ]


def test_network_album_artists_resolves_unowned_collaboration_via_mb():
    owned_a = _artist("a1", "Ali Farka Touré", mbid="11111111-1111-1111-1111-111111111111")
    data = _owned_data([owned_a])
    network = _fake_network(mb_credits=[
        {"name": "Ali Farka Touré", "joinphrase": " & ", "artist": {"id": "11111111-1111-1111-1111-111111111111", "name": "Ali Farka Touré"}},
        {"name": "Toumani Diabaté", "joinphrase": "", "artist": {"id": "22222222-2222-2222-2222-222222222222", "name": "Toumani Diabaté"}},
    ])

    items = network_album_artists(
        network, data, "Ali Farka Touré & Toumani Diabaté", "In the Heart of the Moon",
        "rg-1", remaining=lambda: 5.0, cancelled=threading.Event(),
    )
    assert [(i["name"], i["owned"], i["id"], i["mbid"]) for i in items] == [
        ("Ali Farka Touré", True, "a1", "11111111-1111-1111-1111-111111111111"),
        ("Toumani Diabaté", False, None, "22222222-2222-2222-2222-222222222222"),
    ]


def test_named_credits_ignore_unrelated_groups_and_reuse_cache():
    network = _fake_network(mb_groups=[
        {"title": "Record", "id": "wrong", "artist-credit": [{"name": "One"}, {"name": "Other"}]},
        {"title": "Record", "id": "right", "artist-credit": [{"name": "One", "joinphrase": " & "}, {"name": "Two"}]},
    ])
    for _ in range(2):
        items = network_album_artists(network, None, "One & Two", "Record", None,
                                      remaining=lambda: 5.0, cancelled=threading.Event())
        assert [item["name"] for item in items] == ["One", "Two"]
        network.musicbrainz = SimpleNamespace()


def test_network_album_artists_does_not_split_single_mb_band_credit():
    network = _fake_network(mb_credits=[
        {"name": "Earth, Wind & Fire", "joinphrase": "", "artist": {"id": "44444444-4444-4444-4444-444444444444", "name": "Earth, Wind & Fire"}},
    ])

    items = network_album_artists(
        network, None, "Earth, Wind & Fire", "That's the Way of the World",
        "rg-ewf", remaining=lambda: 5.0, cancelled=threading.Event(),
    )
    assert items == []


def test_various_artists_never_splits():
    assert local_album_artists(None, None, "Various Artists") == []


def test_various_artists_resolves_owned_track_artists_in_disc_and_track_order():
    album = {"id": "al1", "artist": "Various Artists"}
    artists = [_artist("a1", "Bill Evans"), _artist("a2", "Jim Hall"), _artist("va", "Various Artists")]
    rows = [
        ("al1", 2, 1, "Bill Evans"),
        ("al1", 1, 3, "bill evans"),
        ("al1", 1, 2, "Jim Hall"),
        ("al1", 1, 1, "Various Artists"),
        ("al1", 1, 4, ""),
        ("al1", 1, 5, "Unknown artist"),
        ("other", 1, 1, "Another Artist"),
    ]
    songs = tuple(
        song_entry({"id": str(i), "title": f"Song {i}", "albumId": aid, "discNumber": disc,
                    "track": track, "artist": name})
        for i, (aid, disc, track, name) in enumerate(rows)
    )
    data = _owned_data([*artists, _artist("a3", "Another Artist")], [album], songs=songs)

    items = local_album_artists(data, album, album["artist"])
    assert [(item["id"], item["name"], item["owned"]) for item in items] == [
        ("a2", "Jim Hall", True), ("a1", "Bill Evans", True),
    ]
    one_artist = _owned_data(artists[:1], [album], songs=songs)
    assert local_album_artists(one_artist, album, album["artist"]) == []


def test_album_sections_emits_album_artists_for_owned_without_network():
    a1 = _artist("a1", "Bill Evans")
    a2 = _artist("a2", "Jim Hall")
    album = {
        "id": "al3", "name": "Undercurrent", "name_key": "undercurrent",
        "artist": "Bill Evans & Jim Hall", "artist_key": "bill evans & jim hall",
        "artist_id": "a1", "artist_ids": ("a1", "a2"), "key": "bill evans & jim hall/undercurrent",
        "year": 1962, "genre": "Jazz", "song_count": 6,
    }
    data = _owned_data([a1, a2], [album])

    sections = {
        s["section"]: s
        for s in album_sections(
            None, data, album=album, artist=album["artist"],
            artist_key="bill evans & jim hall", name=album["name"],
            year=1962, release_group_mbid=None,
        )
    }
    assert [i["name"] for i in sections["album_artists"]["items"]] == ["Bill Evans", "Jim Hall"]
