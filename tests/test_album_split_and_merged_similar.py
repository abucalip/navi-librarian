"""Regression tests for split-album merging and merged-artist album-page similar sections."""

from __future__ import annotations

from dataclasses import replace

from discovery.search.album_artists import local_album_artists
from discovery.search.album_page import album_sections, find_album, owned_tracks
from discovery.search.artist_identity import ArtistIdentities
from discovery.search.artist_sections import ArtistNetwork
from discovery.search.index import build_owned_data
from discovery.search.query import owned_albums


class _StubListenBrainz:
    def __init__(self, similar_by_mbid):
        self.similar_by_mbid = similar_by_mbid
        self.calls = []

    def similar(self, mbid, *, remaining, cancelled):
        self.calls.append(mbid)
        return list(self.similar_by_mbid.get(mbid, ()))


class _StubMusicBrainz:
    def __init__(self, albums_by_mbid=None):
        self.albums_by_mbid = albums_by_mbid or {}

    def artists(self, name, *, remaining, cancelled):
        return []

    def tags(self, mbid, *, remaining, cancelled):
        return []

    def albums_by_artist(self, mbid, *, remaining, cancelled):
        return list(self.albums_by_mbid.get(mbid, ()))

    def release_group_tracks(self, mbid, *, remaining, cancelled):
        return []

    def release_groups_named(self, artist, album, *, remaining, cancelled):
        return []


def test_split_album_merges_disjoint_tracks_and_resolves_secondary_id():
    data = build_owned_data(
        generation=1,
        built_at=100.0,
        artists=[{"id": "ar1", "name": "Nomade Orquestra", "album_count": 2}],
        albums=[
            {"id": "al-main", "artist_id": "ar1", "artist": "Nomade Orquestra", "album": "Nomade Orquestra",
             "year": 2016, "song_count": 2, "created": "2026-12-06T17:57:45Z"},
            {"id": "al-split", "artist_id": "ar1", "artist": "Nomade Orquestra", "album": "Nomade Orquestra",
             "year": 2016, "song_count": 1, "created": "2026-12-06T22:04:49Z", "genre": "Brazilian Music"},
        ],
        songs=[
            {"id": "s1", "artistId": "ar1", "artist": "Nomade Orquestra", "albumId": "al-main",
             "album": "Nomade Orquestra", "title": "Samurai", "track": 1, "discNumber": 1, "duration": 358,
             "playCount": 2},
            {"id": "s2", "artistId": "ar1", "artist": "Nomade Orquestra", "albumId": "al-main",
             "album": "Nomade Orquestra", "title": "Bedum", "track": 3, "discNumber": 1, "duration": 309,
             "playCount": 1},
            {"id": "s11", "artistId": "ar1", "artist": "Nomade Orquestra", "albumId": "al-split",
             "album": "Nomade Orquestra", "title": "Rádio ABC", "track": 11, "discNumber": 1, "duration": 54,
             "playCount": 0},
        ],
    )

    assert len(data.albums) == 1
    album = data.albums[0]
    assert album["id"] == "al-main"
    assert album["song_count"] == 3
    assert album["plays"] == 3
    assert album["genre"] == "Brazilian Music"
    assert data.artists[0]["album_count"] == 1
    assert len(owned_albums(data, "ar1")) == 1
    assert [t["title"] for t in owned_tracks(data, "al-main")] == ["Samurai", "Bedum", "Rádio ABC"]
    assert find_album(data, "nomade orquestra", "nomade orquestra", "al-split")["id"] == "al-main"


def test_duplicate_editions_with_overlapping_tracks_stay_separate():
    data = build_owned_data(
        generation=1,
        built_at=100.0,
        artists=[{"id": "ar1", "name": "Miles Davis", "album_count": 2}],
        albums=[
            {"id": "al-1", "artist_id": "ar1", "artist": "Miles Davis", "album": "Kind of Blue",
             "year": 1959, "song_count": 1},
            {"id": "al-2", "artist_id": "ar1", "artist": "Miles Davis", "album": "Kind of Blue",
             "year": 1959, "song_count": 1},
        ],
        songs=[
            {"id": "s1", "artistId": "ar1", "artist": "Miles Davis", "albumId": "al-1",
             "album": "Kind of Blue", "title": "So What", "track": 1, "discNumber": 1, "duration": 562},
            {"id": "s2", "artistId": "ar1", "artist": "Miles Davis", "albumId": "al-2",
             "album": "Kind of Blue", "title": "So What", "track": 1, "discNumber": 1, "duration": 562},
        ],
    )

    assert len(data.albums) == 2


def test_album_page_resolves_merged_artist_for_similar_sections():
    base = build_owned_data(
        generation=1,
        built_at=100.0,
        artists=[
            {"id": "ar-canon", "name": "Mulatu Astatke", "album_count": 1,
             "mbid": "67f0c7ca-14e8-47a3-be0e-bd2f2ffe25bb"},
            {"id": "ar-alias", "name": "Mulatu Astatqé", "album_count": 1},
        ],
        albums=[
            {"id": "al-ethio", "artist_id": "ar-alias", "artist": "Mulatu Astatqé • ሙላቱ አስታጥቄ",
             "album": "Éthiopiques 4: éthio jazz & musique instrumentale, 1969-1974",
             "year": 1998, "song_count": 1, "genre": "Ethiopian Jazz"},
        ],
        songs=[
            {"id": "s1", "artistId": "ar-alias", "artist": "Mulatu Astatqé", "albumId": "al-ethio",
             "album": "Éthiopiques 4: éthio jazz & musique instrumentale, 1969-1974",
             "title": "Tezeta", "track": 4, "duration": 376},
        ],
    )
    identities = ArtistIdentities(
        canonical={"ar-canon": "ar-canon", "ar-alias": "ar-canon"},
        groups={"ar-canon": ("ar-canon", "ar-alias")},
    )
    canon_artist = base.artists_by_id["ar-canon"]
    data = replace(
        base,
        artists=(canon_artist,),
        artists_by_id={"ar-canon": canon_artist},
        artist_identities=identities,
    )
    album = data.albums[0]
    lb = _StubListenBrainz({
        "67f0c7ca-14e8-47a3-be0e-bd2f2ffe25bb": [
            {"name": "Hailu Mergia", "mbid": "mbid-hailu", "score": 0.9},
        ],
    })
    mb = _StubMusicBrainz({
        "mbid-hailu": [
            {
                "type": "album", "name": "Wede Harer Guzo", "year": 1978,
                "key": "hailu mergia/wede harer guzo", "artist_key": "hailu mergia",
                "release_group_mbid": "rg-wede", "source": "musicbrainz",
            },
        ],
    })
    network = ArtistNetwork(
        musicbrainz=mb,
        discogs=None,
        listenbrainz=lb,
        deezer=None,
        popularity=None,
        bio=None,
        cache_read=lambda _k: None,
        cache_write=lambda _k, _v: None,
        sources={"listenbrainz": "ok", "musicbrainz": "ok"},
        deadline_seconds=5.0,
    )

    sections = {
        s["section"]: s
        for s in album_sections(
            network, data, album=album, artist=album["artist"], artist_key="mulatu astatqe",
            name=album["name"], year=album["year"], release_group_mbid=None,
        )
    }

    assert lb.calls == ["67f0c7ca-14e8-47a3-be0e-bd2f2ffe25bb"]
    assert [a["name"] for a in sections["similar_artists"]["items"]] == ["Hailu Mergia"]
    assert [a["name"] for a in sections["similar_albums"]["items"]] == ["Wede Harer Guzo"]


def test_split_album_merges_across_artist_id_spelling_variants():
    """Chalaba-style split: two Navidrome artist IDs with same normalized artist_key and disjoint tracks."""
    data = build_owned_data(
        generation=1,
        built_at=100.0,
        artists=[
            {"id": "ar-amp", "name": "Joachim Kühn, Majid Bekkas & Ramon Lopez", "album_count": 1},
            {"id": "ar-dash", "name": "Joachim Kühn - Majid Bekkas - Ramon Lopez", "album_count": 1},
            {"id": "ar-jk", "name": "Joachim Kühn", "album_count": 1},
        ],
        albums=[
            {
                "id": "al-mp3", "artist_id": "ar-amp",
                "artist": "Joachim Kühn, Majid Bekkas & Ramon Lopez", "album": "Chalaba",
                "year": 2011, "song_count": 2, "created": "2026-12-25T00:30:10Z",
                "genre": "contemporary jazz",
            },
            {
                "id": "al-flac", "artist_id": "ar-dash",
                "artist": "Joachim Kühn - Majid Bekkas - Ramon Lopez", "album": "Chalaba",
                "year": 2011, "song_count": 1, "created": "2026-12-25T12:43:27Z",
                "genre": "Jazz",
            },
        ],
        songs=[
            {
                "id": "s1", "artistId": "ar-amp", "artist": "Joachim Kühn & Majid Bekkas",
                "albumId": "al-mp3", "album": "Chalaba", "title": "Enjoy", "track": 1,
                "discNumber": 1, "duration": 313, "suffix": "mp3", "bitRate": 320,
            },
            {
                "id": "s2", "artistId": "ar-amp", "artist": "Majid Bekkas",
                "albumId": "al-mp3", "album": "Chalaba", "title": "Asmaa", "track": 2,
                "discNumber": 1, "duration": 424, "suffix": "mp3", "bitRate": 320,
            },
            {
                "id": "s3", "artistId": "ar-dash",
                "artist": "Joachim Kühn - Majid Bekkas - Ramon Lopez",
                "albumId": "al-flac", "album": "Chalaba", "title": "Back To Normal", "track": 3,
                "discNumber": 1, "duration": 277, "suffix": "flac", "bitDepth": 16,
                "samplingRate": 44100,
            },
        ],
        identities={
            "album:al-mp3": {"release_group_mbid": "2ef92898-6eb4-4bd8-973f-c50f3f2d94d6"},
        },
    )

    assert len(data.albums) == 1
    album = data.albums[0]
    assert album["id"] == "al-mp3"
    assert album["song_count"] == 3
    assert data.album_id_map == {"al-flac": "al-mp3"}
    assert [t["title"] for t in owned_tracks(data, "al-mp3")] == ["Enjoy", "Asmaa", "Back To Normal"]
    assert find_album(data, "joachim kuhn majid bekkas ramon lopez", "chalaba", "al-flac")["id"] == "al-mp3"
    # Merged spelling-variant artist IDs must not be returned as two separate collaborators.
    artists = local_album_artists(data, album, album["artist"])
    assert [a["name"] for a in artists] == ["Joachim Kühn", "Majid Bekkas", "Ramon Lopez"]


def test_split_album_merges_mismatched_year_when_release_group_matches():
    data = build_owned_data(
        generation=1,
        built_at=100.0,
        artists=[{"id": "ar1", "name": "Doudou N'Diaye Rose", "album_count": 2}],
        albums=[
            {"id": "al-main", "artist_id": "ar1", "artist": "Doudou N'Diaye Rose", "album": "Djabote",
             "year": 1994, "song_count": 2},
            {"id": "al-split", "artist_id": "ar1", "artist": "Doudou N'diaye Rose", "album": "Djabote",
             "year": 1992, "song_count": 1},
        ],
        songs=[
            {"id": "s1", "artistId": "ar1", "artist": "Doudou N'Diaye Rose", "albumId": "al-main",
             "album": "Djabote", "title": "Lingueyou Ndeye", "track": 1, "discNumber": 1, "duration": 200},
            {"id": "s2", "artistId": "ar1", "artist": "Doudou N'Diaye Rose", "albumId": "al-main",
             "album": "Djabote", "title": "Cheikh Anta Diop", "track": 2, "discNumber": 1, "duration": 210},
            {"id": "s3", "artistId": "ar1", "artist": "Doudou N'diaye Rose", "albumId": "al-split",
             "album": "Djabote", "title": "Rose Rhythm", "track": 3, "discNumber": 1, "duration": 220},
        ],
        identities={
            "album:al-main": {"release_group_mbid": "789e9e8f-aa00-4a0c-a470-b657a5032bfe"},
            "album:al-split": {"release_group_mbid": "789e9e8f-aa00-4a0c-a470-b657a5032bfe"},
        },
    )

    assert len(data.albums) == 1
    assert data.albums[0]["song_count"] == 3
    assert data.album_id_map == {"al-split": "al-main"}


def test_different_years_without_matching_release_group_stay_separate():
    data = build_owned_data(
        generation=1,
        built_at=100.0,
        artists=[{"id": "ar1", "name": "Peter Gabriel", "album_count": 2}],
        albums=[
            {"id": "al-1", "artist_id": "ar1", "artist": "Peter Gabriel", "album": "Peter Gabriel",
             "year": 1977, "song_count": 1},
            {"id": "al-2", "artist_id": "ar1", "artist": "Peter Gabriel", "album": "Peter Gabriel",
             "year": 1980, "song_count": 1},
        ],
        songs=[
            {"id": "s1", "artistId": "ar1", "artist": "Peter Gabriel", "albumId": "al-1",
             "album": "Peter Gabriel", "title": "Moribund the Burgermeister", "track": 1, "discNumber": 1},
            {"id": "s2", "artistId": "ar1", "artist": "Peter Gabriel", "albumId": "al-2",
             "album": "Peter Gabriel", "title": "Games Without Frontiers", "track": 5, "discNumber": 1},
        ],
    )

    assert len(data.albums) == 2
