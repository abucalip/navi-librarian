"""Direct tests for owned-index genre artwork selection."""

from app.services.genre_covers import genre_cover_ids
from discovery.search.index import OwnedIndex
from discovery.search.genre_page import owned_items


def test_genre_covers_rank_owned_albums_and_cap_results():
    albums = [
        {"id": f"album-{i:02}", "album": f"Album {i}", "artist": "Artist", "artist_id": "artist",
         "genre": " Jazz " if i % 2 else "JAZZ", "created": f"2025-01-{i + 1:02}T00:00:00Z"}
        for i in range(12)
    ]
    albums.extend([
        {**albums[0], "id": "untagged", "genre": ""},
        {**albums[0], "id": "rock", "genre": "Rock"},
    ])
    songs = [
        {"id": "song-1", "albumId": "album-00", "title": "First", "playCount": 5},
        {"id": "song-2", "albumId": "album-01", "title": "Second", "playCount": 5},
        {"id": "song-3", "albumId": "rock", "title": "Rock song", "playCount": 20},
    ]
    index = OwnedIndex(
        load_library=lambda: ([{"id": "artist", "name": "Artist"}], albums),
        load_songs=lambda: songs,
        background=False,
    )
    assert genre_cover_ids(index.view()) == {}
    index.ensure(1)

    view = index.view()
    covers = genre_cover_ids(view)
    assert covers["jazz"] == ["album-01", "album-00", *(f"album-{i:02}" for i in range(11, 4, -1))]
    assert covers["rock"] == ["rock"]
    assert covers.get("", []) == []
    assert covers.get("unknown", []) == []
    artists, _ = owned_items(view, "jazz")
    assert [artist["cover_id"] for artist in artists] == ["album-01"]
