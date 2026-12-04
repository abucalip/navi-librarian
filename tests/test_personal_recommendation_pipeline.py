"""Direct coverage of the personal pipeline without the compatibility server."""

from collections import Counter
from contextlib import closing
import json
import sqlite3
from unittest.mock import Mock

from discovery.candidate_gathering import RecommendationProviders
from discovery.personal_pipeline import run_personal_recommendation_pipeline
from discovery.recommendations import music_key


def _gathered():
    albums = {
        name: {
            "artist": artist, "primary_artist": artist, "artist_mbid": artist,
            "album": name, "score": score, "tracks": [f"{name} track"],
            "discovery_sources": ["listenbrainz_cf"],
        }
        for name, artist, score in (
            ("New Album", "First Artist", 1.0),
            ("Shared Title", "Second Artist", 2.0),
            ("Owned Album", "Third Artist", 3.0),
        )
    }
    owned = [
        {"name": "Shared Title", "artist": "Other Artist"},
        {"name": "Owned Album", "artist": "Third Artist"},
    ]
    return {
        "albums": albums,
        "listens": [],
        "recent_artists": Counter({music_key("First Artist"): 4}),
        "recent_artist_play_counts": Counter({music_key("First Artist"): 7}),
        "recent_family_counts": Counter({"jazz": 4}),
        "recent_family_play_counts": Counter({"jazz": 7}),
        "core_families": {"jazz"},
        "exploration_families": set(),
        "genre_cache": {candidate["artist_mbid"]: ["jazz"] for candidate in albums.values()},
        "library_albums": owned,
        "library_by_title": {music_key(album["name"]): [album] for album in owned},
        "failures": [],
        "regional_candidates_added": 0,
        "regional_results_seen": 0,
        "cf_recording_mbids": ["recording"],
    }


def _providers():
    unexpected_call = Mock(side_effect=AssertionError("unexpected provider call"))
    return RecommendationProviders(
        listenbrainz_recent=unexpected_call, listenbrainz_username=unexpected_call,
        music_key=music_key, metadata_cache_get=unexpected_call, metadata_cache_set=unexpected_call,
        is_album_candidate=unexpected_call, api_call=unexpected_call, items=unexpected_call,
        http_get=unexpected_call, http_client=unexpected_call, sleep=unexpected_call,
        http_post=unexpected_call, settings_read=lambda: {}, feedback_rows=unexpected_call,
    )


def test_pipeline_returns_ownership_decisions_and_capture_inputs(tmp_path):
    database_path = tmp_path / "discovery.sqlite3"
    ranking_context = {"ranking_now": 1000.0, "history": [], "diversity_setting": 25}
    result, calls, ranked_with = run_personal_recommendation_pipeline(
        _gathered(), 3, providers=_providers(), database_path=database_path,
        ranking_context_override=ranking_context, record_diagnostics=False,
        capture_path=str(tmp_path / "capture.json"),
        popularity_fn=lambda _artist, _album: {"listeners": 25, "playcount": 50},
    )

    assert ranked_with == ranking_context
    assert {call["album"] for call in calls} == {"New Album", "Shared Title", "Owned Album"}
    assert result["popularity_albums_checked"] == result["lastfm_albums_checked"] == 3
    assert result["recommendations"][0]["album"] == "New Album"
    assert result["recommendations"][0]["recent_artist_listens"] == 7
    assert result["possible_library_matches"][0]["album"] == "Shared Title"
    assert [row["album"] for row in result["debug_all_candidates"]] == [
        "Owned Album", "Shared Title", "New Album",
    ]
    assert result["debug_all_candidates"][0]["selection_decision"] == "already_owned"
    assert result["pool_diagnostics"] is None
    assert not database_path.exists()


def test_pipeline_records_source_breakdown_without_exposing_it_in_public_debug_rows(tmp_path):
    database_path = tmp_path / "discovery.sqlite3"
    result, _, _ = run_personal_recommendation_pipeline(
        _gathered(), 3, providers=_providers(), database_path=database_path,
        ranking_context_override={"ranking_now": 1000.0, "history": [], "diversity_setting": 0},
        popularity_fn=lambda _artist, _album: None, refresh_origin="scheduler",
    )

    assert result["pool_diagnostics"]["resolved_album_count"] == 3
    assert all("discovery_sources" not in row for row in result["debug_all_candidates"])
    with closing(sqlite3.connect(database_path)) as connection:
        stored = connection.execute("SELECT metrics_json FROM recommendation_pool_diagnostics").fetchone()
    metrics = json.loads(stored[0])
    assert metrics["refresh_origin"] == "scheduler"
    assert metrics["candidate_diagnostics"]["candidate_counts_by_source"] == {"listenbrainz_cf": 3}
