"""Regression tests for the three directly importable discovery builders."""

from datetime import date
from unittest.mock import Mock, call

import httpx

from discovery import new_releases, popularity
from discovery.classics_builder import build_classics_list
from discovery.deep_dive_builder import build_artist_deep_dive_list
from discovery.new_releases import build_new_releases_list
from discovery.recommendations import is_album_candidate, music_key


def test_new_releases_keeps_valid_cached_results_when_an_artist_lookup_fails(monkeypatch):
    snapshot = {
        "artists": [
            {"name": "Anchor", "album_count": 2},
            {"name": "Other", "album_count": 1},
            {"name": "Various Artists", "album_count": 1},
        ],
        "albums": [
            {"artist": artist, "album": "Owned", "song_count": 6}
            for artist in ("Anchor", "Other", "Various Artists")
        ],
    }
    cached_groups = [
        {
            "title": title,
            "first-release-date": released,
            "primary-type": "Album",
            "artist-credit": [{"name": artist}],
        }
        for title, released, artist in [
            ("Recent", "2026-01-01", "Anchor"),
            ("Owned", "2025-06-01", "Anchor"),
            ("Future", "2026-12-31", "Anchor"),
            ("Wrong Artist", "2026-01-01", "Anchor Tribute"),
        ]
    ]
    lane = Mock()
    monkeypatch.setattr(new_releases, "musicbrainz_lane", Mock(return_value=lane))
    http_get = Mock(side_effect=httpx.ConnectError("offline"))
    cache_set = Mock()
    cache_get = Mock(side_effect=[cached_groups, None])

    result = build_new_releases_list(
        snapshot, cache_get=cache_get, cache_set=cache_set, http_get=http_get,
        music_key=music_key, is_album_candidate=is_album_candidate,
        today_fn=lambda: date(2026, 12, 4), now_fn=lambda: 42.0,
    )

    assert result["list"] == "new_releases"
    assert result["generated_at"] == 42.0
    assert result["qualified_library_artists"] == result["artists_scanned"] == 2
    assert [item["album"] for item in result["items"]] == ["Recent"]
    assert result["lookup_errors"] == [{"artist": "Other", "error": "ConnectError"}]
    assert cache_get.call_args_list == [
        call("mb:new-releases:v1:2024:anchor", ttl_seconds=30 * 24 * 60 * 60),
        call("mb:new-releases:v1:2024:other", ttl_seconds=30 * 24 * 60 * 60),
    ]
    lane.acquire.assert_called_once_with()
    http_get.assert_called_once()
    cache_set.assert_not_called()


def test_classics_filters_owned_and_blocked_albums_and_keeps_ratings(monkeypatch):
    snapshot = {
        "artists": [{"name": "Anchor", "album_count": 3}, {"name": "Other", "album_count": 1}],
        "albums": [{"artist": "ANCHOR", "album": "Owned"}],
    }
    top_albums = Mock(side_effect=[
        [{"artist": "Anchor", "album": "Owned"}, {"artist": "Anchor", "album": "Keep", "mbid": "keep"}],
        [{"artist": "Other", "album": "Blocked", "mbid": "blocked"}],
    ])
    lookups = popularity.DiscoveryProviderLookups(
        top_albums=top_albums,
        similar_artists=Mock(),
        artist_genres=lambda artist: ["Jazz" if artist == "Anchor" else "Rock"],
    )
    monkeypatch.setattr(popularity, "build_discovery_lookups", Mock(return_value=lookups))
    rating = Mock(return_value={"rating": 4.5, "votes": 10, "year": 1994})

    result = build_classics_list(
        snapshot, cache_get=Mock(), cache_set=Mock(), music_key=music_key,
        is_album_candidate=is_album_candidate, critical_rating_fn=rating,
        feedback_rows_fn=lambda: [{"scope": "genre", "status": "blocked_genre", "artist_key": "rock"}],
        genre_families_fn=lambda tags: [tag.lower() for tag in tags],
        pause_fn=Mock(), uniform_fn=lambda low, high: 0.0, now_fn=lambda: 42.0,
    )

    assert result["list"] == "classics"
    assert result["generated_at"] == 42.0
    assert result["owned_albums_checked"] == 1
    assert result["critical_ratings_available"] == 1
    assert [(item["album"], item["year"], item["genres"]) for item in result["items"]] == [
        ("Keep", 1994, ["Jazz"]),
    ]
    assert top_albums.call_args_list == [call("Anchor", limit=8), call("Other", limit=8)]
    assert rating.call_args_list == [call("keep", include_year=True), call("blocked", include_year=True)]


def test_deep_dive_reuses_resolved_pool_and_preserves_overflow(monkeypatch):
    snapshot = {
        "artists": [{"name": "Anchor", "album_count": 3}, {"name": "Sparse", "album_count": 1}],
        "albums": [{"artist": "Anchor", "album": "Owned"}],
    }
    lookups = popularity.DiscoveryProviderLookups(
        top_albums=Mock(return_value=[
            {"artist": "Anchor", "album": "Owned"},
            {"artist": "Anchor", "album": "First Missing", "year": 1990},
            {"artist": "Anchor", "album": "Second Missing", "listeners": 100, "mbid": "second"},
        ]),
        similar_artists=Mock(return_value=[]),
        artist_genres=Mock(return_value=["Jazz"]),
    )
    monkeypatch.setattr(popularity, "build_discovery_lookups", Mock(return_value=lookups))
    read_list = Mock(return_value={"payload": {"debug_all_candidates": [
        {"artist": "Anchor", "album": "From Personal", "mbid": "personal", "discovery_score": 2},
        {"artist": "Sparse", "album": "Outside Anchor", "discovery_score": 10},
    ]}})
    rating = Mock(side_effect=[{"year": 1991}, {"year": 1992}])

    result = build_artist_deep_dive_list(
        snapshot, cache_get=Mock(), cache_set=Mock(), read_list_fn=read_list, music_key=music_key,
        is_album_candidate=is_album_candidate, critical_rating_fn=rating, feedback_rows_fn=list,
        genre_families_fn=lambda tags: [tag.lower() for tag in tags], pause_fn=Mock(),
        uniform_fn=lambda low, high: 0.0, now_fn=lambda: 42.0,
    )

    assert result["list"] == "artist_deep_dive"
    assert result["generated_at"] == 42.0
    assert result["artists_with_three_or_more_owned_albums"] == 1
    assert result["missing_albums_and_similar_artist_candidates"] == 3
    assert [(item["album"], item["year"]) for item in result["items"]] == [
        ("From Personal", 1991), ("First Missing", 1990),
    ]
    assert [(item["album"], item["year"]) for item in result["extra_items"]] == [("Second Missing", 1992)]
    read_list.assert_called_once_with("personal")
    lookups.similar_artists.assert_called_once_with("Anchor", limit=15)
    assert rating.call_args_list == [call("personal", include_year=True), call("second", include_year=True)]
