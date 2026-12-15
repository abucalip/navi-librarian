"""Focused tests for multi-disc metadata and box-set sub-disc ownership."""

from __future__ import annotations

from discovery.search.album_page import album_sections
from discovery.search.artist_sections import ArtistNetwork, album_catalog
from discovery.search.box_sets import (
    box_set_disc_songs,
    box_set_ownership_index,
    find_box_set_ownership,
    normalize_disc_titles,
    split_disc_title,
)
from discovery.search.index import OwnedData, _album_entry, song_entry
from discovery.search.merge import OwnedKeys
from discovery.search.query import owned_albums


def _fela_owned_data() -> OwnedData:
    fela_artist = {"id": "ar-fela", "name": "Fela Anikulapo Kuti", "key": "fela anikulapo kuti", "mbid": "mb-fela"}
    va_artist = {"id": "ar-va", "name": "Various Artists", "key": "various artists", "mbid": None}
    raw_box = {
        "id": "al-box",
        "artist": "Various Artists",
        "artist_id": "ar-va",
        "artist_ids": ["ar-va"],
        "album": "The Complete Works of Fela Anikulapo Kuti",
        "year": 2010,
        "genre": "Afrobeat",
        "song_count": 4,
        "discTitles": [
            {"disc": 16, "title": "Shakara / Fela’s London Scene", "coverArt": "dc-al-box:16"},
            {"disc": 4, "title": "Underground System", "coverArt": "dc-al-box:4"},
        ],
    }
    box_album = _album_entry(raw_box, {"ar-va": "various artists"})
    songs = (
        song_entry({
            "id": "s-1", "artistId": "ar-fela", "artist": "Fela Anikulapo Kuti",
            "title": "Underground System", "album": box_album["name"], "albumId": "al-box",
            "discNumber": 4, "track": 1, "duration": 883,
        }),
        song_entry({
            "id": "s-2", "artistId": "ar-fela", "artist": "Fela Anikulapo Kuti",
            "title": "Pansa Pansa", "album": box_album["name"], "albumId": "al-box",
            "discNumber": 4, "track": 2, "duration": 1042,
        }),
        song_entry({
            "id": "s-3", "artistId": "ar-fela", "artist": "Fela Anikulapo Kuti",
            "title": "Lady", "album": box_album["name"], "albumId": "al-box",
            "discNumber": 16, "track": 1, "duration": 830,
        }),
    )
    return OwnedData(
        generation=1,
        built_at=1.0,
        artists=(fela_artist, va_artist),
        albums=(box_album,),
        songs=songs,
        artists_by_id={"ar-fela": fela_artist, "ar-va": va_artist},
    )


def test_normalize_disc_titles_sorts_and_normalizes_cover_art():
    result = normalize_disc_titles([
        {"disc": 16, "title": "Shakara / Fela’s London Scene", "coverArt": "dc-1:16"},
        {"disc": 4, "title": "Underground System", "coverArt": "dc-1:4"},
        {"disc": 0, "title": "invalid"},
        {"disc": True, "title": "bool-invalid"},
    ])
    assert result == [
        {"disc": 4, "title": "Underground System", "cover_art": "dc-1:4"},
        {"disc": 16, "title": "Shakara / Fela’s London Scene", "cover_art": "dc-1:16"},
    ]


def test_split_disc_title_handles_paired_albums():
    assert split_disc_title("Shakara / Fela’s London Scene") == [
        "Shakara / Fela’s London Scene",
        "Shakara",
        "Fela’s London Scene",
    ]
    assert split_disc_title("Underground System") == ["Underground System"]


def test_box_set_ownership_matches_artist_sub_discs_only():
    data = _fela_owned_data()
    idx = box_set_ownership_index(data, "ar-fela", "Fela Anikulapo Kuti")
    assert "underground system" in idx
    assert "shakara" in idx
    assert idx["underground system"]["album_id"] == "al-box"
    assert idx["underground system"]["disc_number"] == 4
    assert idx["shakara"]["disc_number"] == 16

    # Unrelated artist should not match Fela's box set
    assert box_set_ownership_index(data, "ar-other", "Miles Davis") == {}

    via = find_box_set_ownership(data, "ar-fela", "Fela Anikulapo Kuti", "Underground System")
    assert via is not None
    songs = box_set_disc_songs(data, via)
    assert [s["name"] for s in songs] == ["Underground System", "Pansa Pansa"]


def test_album_page_emits_discs_and_owned_via():
    data = _fela_owned_data()
    box_sections = list(album_sections(
        None, data,
        album=data.albums[0],
        artist="Various Artists",
        artist_key="various artists",
        name="The Complete Works of Fela Anikulapo Kuti",
        year=2010,
        release_group_mbid=None,
    ))
    box_album_payload = next(s["album"] for s in box_sections if s["section"] == "album")
    assert [d["disc"] for d in box_album_payload["discs"]] == [4, 16]

    sub_sections = list(album_sections(
        None, data,
        album=None,
        artist="Fela Anikulapo Kuti",
        artist_key="fela anikulapo kuti",
        name="Underground System",
        year=1992,
        release_group_mbid=None,
    ))
    sub_album_payload = next(s["album"] for s in sub_sections if s["section"] == "album")
    assert sub_album_payload["owned"] is True
    assert sub_album_payload["id"] is None
    assert sub_album_payload["owned_via"]["album_id"] == "al-box"
    assert sub_album_payload["owned_via"]["disc_number"] == 4
    sub_tracks = next(s["items"] for s in sub_sections if s["section"] == "tracks")
    assert [t["title"] for t in sub_tracks] == ["Underground System", "Pansa Pansa"]
    assert all(t["owned"] for t in sub_tracks)


def test_owned_albums_includes_titled_box_set_sub_albums():
    data = _fela_owned_data()
    items = owned_albums(data, "ar-fela")
    by_name = {i["name"]: i for i in items}
    assert "Underground System" in by_name
    assert "Shakara / Fela’s London Scene" in by_name
    ug = by_name["Underground System"]
    assert ug["id"] is None
    assert ug["song_count"] == 2
    assert ug["owned_via"]["album_id"] == "al-box"
    assert ug["owned_via"]["disc_number"] == 4
    assert "dc-al-box:4" in (ug["artwork_url"] or "")


def test_album_catalog_marks_box_set_sub_discs_as_owned_keeping_own_key():
    data = _fela_owned_data()
    box_owned = box_set_ownership_index(data, "ar-fela", "Fela Anikulapo Kuti")

    class _FakeMB:
        def albums_by_artist(self, _mbid, **_kw):
            return [
                {"type": "album", "mbid": None, "artist_key": "fela anikulapo kuti", "key": "fela anikulapo kuti/underground system", "name": "Underground System", "year": 1992, "release_group_mbid": "rg-ug", "source": "musicbrainz"},
                {"type": "album", "mbid": None, "artist_key": "fela anikulapo kuti", "key": "fela anikulapo kuti/shakara", "name": "Shakara", "year": 1972, "release_group_mbid": "rg-sh", "source": "musicbrainz"},
                {"type": "album", "mbid": None, "artist_key": "fela anikulapo kuti", "key": "fela anikulapo kuti/zombie", "name": "Zombie", "year": 1976, "release_group_mbid": "rg-zb", "source": "musicbrainz"},
            ]

    network = ArtistNetwork(
        musicbrainz=_FakeMB(),
        bio=lambda *_a, **_kw: None,
        cache_read=lambda *_a, **_kw: None,
        cache_write=lambda *_a, **_kw: None,
        popularity=lambda _ids, **_kw: {},
    )
    items = album_catalog(
        network, "Fela Anikulapo Kuti", "ar-fela", OwnedKeys(data), [],
        remaining=lambda: 10.0, cancelled=type("E", (), {"is_set": lambda self: False})(),
        known_mbid="mb-fela", box_set_owned=box_owned,
    )
    by_name = {i["name"]: i for i in items}
    assert by_name["Underground System"]["owned"] is True
    assert by_name["Underground System"]["id"] is None
    assert by_name["Underground System"]["key"] == "fela anikulapo kuti/underground system"
    assert by_name["Underground System"]["owned_via"]["disc_number"] == 4
    assert by_name["Shakara"]["owned"] is True
    assert by_name["Shakara"]["owned_via"]["disc_number"] == 16
    assert by_name["Zombie"]["owned"] is False
    assert "owned_via" not in by_name["Zombie"]
