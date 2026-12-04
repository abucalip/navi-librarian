"""Pure response projection for personal music recommendations.

Ownership is decided by the allocator inputs and reflected in the response.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Mapping

from discovery.allocation_contract import MAX_CANDIDATE_CHECKS
from discovery.selection_policy import selection_policy_report


def build_personal_recommendation_payload(
    candidate: Mapping[str, Any],
    recent_artist_listens: int,
) -> dict[str, Any]:
    """Build the legacy base payload for a prepared personal recommendation."""
    category = candidate["discovery_category"]
    reason = {
        "adjacent": (
            "Genre tags connect this artist to your established musical interests."
        ),
        "cross_genre": (
            "Genre tags suggest a bridge between multiple musical families in your profile."
        ),
        "adventurous": (
            "Available genre tags suggest a departure from the strongest mapped genre matches."
        ),
        "unclassified": (
            "Genre metadata is unavailable, so this candidate's musical fit is uncertain."
        ),
    }[category]
    if not candidate["genre_metadata_available"]:
        reason += (
            " Genre metadata was unavailable, so this classification has low confidence."
        )

    listeners = candidate.get("listeners")
    playcount = candidate.get("playcount")
    popularity_tags = candidate.get("popularity_tags")
    if popularity_tags is None:
        popularity_tags = []
    raw_bonus = candidate.get("popularity_bonus")
    if raw_bonus is None:
        raw_bonus = 1.0
    popularity_bonus = round(raw_bonus, 3)

    return {
        "artist": candidate["artist"],
        "album": candidate["album"],
        "discovery_category": category,
        "diversity_style": candidate.get("diversity_style", "other"),
        "genres": candidate["genres"],
        "genre_families": candidate["genre_families"],
        "recent_profile_family": candidate.get("recent_profile_family"),
        "recent_profile_families": candidate.get("recent_profile_families", []),
        "recent_profile_bonus": round(candidate.get("recent_profile_bonus", 1.0), 3),
        "genre_metadata_available": candidate["genre_metadata_available"],
        "listenbrainz_score": (
            candidate["score"]
            if candidate.get("discovery_source", "listenbrainz") == "listenbrainz"
            else None
        ),
        "discovery_source": candidate.get("discovery_source", "listenbrainz"),
        "discovery_score": round(candidate["discovery_score"], 6),
        "recent_artist_listens": recent_artist_listens,
        "listeners": listeners,
        "playcount": playcount,
        "popularity_tags": popularity_tags,
        "popularity_bonus": popularity_bonus,
        "suggested_tracks": candidate["tracks"][:3],
        "reason": reason,
    }


def build_recommendation_response(
    gathered, allocation, found, possible_matches, *, targets, selection_policy,
    cooled_candidates, diversity_style_targets, selected_styles, selected_profile_families,
    candidate_debug, candidate_category_counts, pool_diagnostics, popularity_available,
    popularity_checked,
):
    """Assemble the legacy recommendation response from completed pipeline results."""
    failures = gathered["failures"]
    recent_family_play_counts = gathered.get("recent_family_play_counts", gathered["recent_family_counts"])
    selected_counts = allocation.category_counts
    return {
        "source": "ListenBrainz + MusicBrainz + Navidrome",
        "regional_candidates_added": gathered["regional_candidates_added"],
        "regional_search_results_seen": gathered["regional_results_seen"],
        "recent_history_days": 30,
        "recent_listens_retrieved": len(gathered["listens"]),
        "recent_genre_profile_listens_classified": sum(recent_family_play_counts.values()),
        "recent_genre_family_counts": dict(
            recent_family_play_counts.most_common()
        ),
        "selected_recent_genre_families": dict(selected_profile_families),
        "popularity_provider_configured": popularity_available,
        "popularity_albums_checked": popularity_checked,
        "popularity_last_error": None,
        "lastfm_api_configured": popularity_available,
        "lastfm_albums_checked": popularity_checked,
        "lastfm_last_error": None,
        "recommendations": found,
        "debug_candidate_category_counts": dict(candidate_category_counts),
        "debug_all_candidates": candidate_debug,

        **selection_policy_report(selection_policy, allocation.selected_candidate_ids, cooled_candidates),
        "category_targets": targets,
        "allocator_checked_count": allocation.checked_count,
        "allocator_max_checks": MAX_CANDIDATE_CHECKS,
        "allocator_phase_diagnostics": dict(allocation.phase_diagnostics),
        "allocator_decision_counts": dict(Counter(decision.status for decision in allocation.decisions)),
        "category_counts": dict(selected_counts),
        "category_shortfalls": {
            category: max(0, target - selected_counts.get(category, 0))
            for category, target in targets.items()
        },
        "category_targets_met": all(
            selected_counts.get(category, 0) >= target
            for category, target in targets.items()
        ),
        "recommendations_returned": len(found),
        "unclassified_recommendations": sum(
            1 for recommendation in found
            if recommendation.get("discovery_category") == "unclassified"
        ),
        "diversity_style_targets": diversity_style_targets,
        "diversity_style_counts": {
            style: selected_styles.get(style, 0)
            for style in diversity_style_targets
        },
        "possible_library_matches": possible_matches,
        "pool_diagnostics": pool_diagnostics,
        "candidate_albums_resolved": len(gathered["albums"]),
        "artists_genre_checked": len(gathered["genre_cache"]),
        "library_albums_indexed": len(gathered["library_albums"]),
        "metadata_lookup_errors": failures[:10],
        "provider_failure_count": len(failures),
        "provider_lookup_count": len(gathered["cf_recording_mbids"]),
        "limitations": [
            "Up to the first 100 ListenBrainz recording recommendations are resolved.",
            "Genre tags are community-supplied and may be missing or incomplete.",
            "Candidates without genre tags are classified as unclassified, not adventurous.",
            "MusicBrainz genres are retrieved for up to 60 candidate artists plus up to 15 recently scrobbled artists.",
            "ListenBrainz album listeners and playcounts are cached for 30 days and provide a capped popularity bonus; missing album data is ignored.",
            "Recent genre balance uses a rolling 30-day scrobble profile and may be limited by available artist MBIDs and genre tags.",
            "Ownership checks use normalized album titles and artist credits; "
            "alternate editions or artist aliases may need manual review.",
            "Recommendations are read-only and no files or playlists are changed."
        ],
    }
