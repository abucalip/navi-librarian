"""Candidate decision diagnostics and private pool recording for personal discovery."""

from collections import Counter

from discovery import store
from discovery.allocation_contract import MAX_CANDIDATE_CHECKS
from discovery.popularity import candidate_popularity_fields
from discovery.recommendations import artist_identity, classify_recommendation_category


def build_candidate_debug(gathered, candidate_by_id, allocation, targets, count, *, music_key):
    """Build score-ordered diagnostics for the entire resolved candidate pool."""
    genre_cache = gathered["genre_cache"]
    core_families = gathered["core_families"]
    exploration_families = gathered["exploration_families"]
    library_by_title = gathered["library_by_title"]
    recent_artist_play_counts = gathered.get("recent_artist_play_counts", gathered["recent_artists"])
    selected_counts = Counter(allocation.category_counts)
    selected_artists = {
        artist_identity(candidate_by_id[candidate_id])
        for candidate_id in allocation.selected_candidate_ids
    }
    candidate_decisions = {
        id(candidate_by_id[decision.candidate_id]): {
            "status": decision.status,
            "reason": decision.reason,
        }
        for decision in allocation.decisions
    }

    candidate_debug = []
    candidate_category_counts = Counter()
    for candidate in gathered["albums"].values():
        tags = genre_cache.get(candidate.get("artist_mbid"), [])
        category, families = classify_recommendation_category(
            candidate, tags, core_families, exploration_families,
            music_key_fn=music_key,
        )

        title_key = music_key(candidate["album"])
        same_title = library_by_title.get(title_key, [])
        exact_owned = any(
            music_key(match.get("artist", ""))
            == music_key(candidate["primary_artist"])
            for match in same_title
        )

        candidate_category_counts[category] += 1

        decision = candidate_decisions.get(id(candidate))
        if decision is None:
            if category == "unclassified":
                decision = {
                    "status": "not_considered",
                    "reason": (
                        "Candidates without genre metadata are not included "
                        "in the three-category selection allocation."
                    ),
                }
            elif (
                category in targets
                and selected_counts[category] >= targets[category]
            ):
                decision = {
                    "status": "category_quota_filled",
                    "reason": (
                        f"The target of {targets[category]} recommendations "
                        f"for the {category} category was already filled."
                    ),
                }
            elif len(allocation.selected_candidate_ids) >= count:
                decision = {
                    "status": "not_considered",
                    "reason": (
                        "The requested number of recommendations was reached "
                        "before this candidate was evaluated."
                    ),
                }
            elif allocation.checked_count >= MAX_CANDIDATE_CHECKS:
                decision = {
                    "status": "not_considered",
                    "reason": (
                        f"The candidate search limit of {MAX_CANDIDATE_CHECKS} checks was reached "
                        "before this candidate was evaluated."
                    ),
                }
            else:
                decision = {
                    "status": "not_considered",
                    "reason": (
                        "The candidate was not reached by the selection loops."
                    ),
                }

        candidate_debug.append({
            "discovery_source": candidate.get("discovery_source", "listenbrainz"),
            "artist": candidate["artist"],
            "album": candidate["album"],
            "diversity_style": candidate.get("diversity_style", "other"),
            "score": candidate["score"],
            "recent_artist_play_count": recent_artist_play_counts.get(
                music_key(candidate["primary_artist"]), 0
            ),
            "exploration_family_match": bool(families & exploration_families),
            "discovery_score": round(
                candidate.get("discovery_score", 0), 6
            ),
            "genre_tags": tags,
            "genre_families": sorted(families),
            "recent_profile_family": candidate.get("recent_profile_family"),
            "recent_profile_families": candidate.get("recent_profile_families", []),
            "recent_profile_bonus": round(
                candidate.get("recent_profile_bonus", 1.0), 3
            ),
            **candidate_popularity_fields(candidate),
            "assigned_category": category,
            "allocation_category": candidate.get("discovery_category", "unclassified"),
            "genre_metadata_available": bool(tags),
            "exact_owned": exact_owned,
            "same_title_library_matches": len(same_title),
            "already_selected_artist": (
                artist_identity(candidate)
                in selected_artists
            ),
            "selection_decision": decision["status"],
            "selection_reason": decision["reason"],
        })

    candidate_debug.sort(
        key=lambda item: item["discovery_score"],
        reverse=True,
    )
    return candidate_debug, candidate_category_counts


def record_pool_diagnostics(
    database_path, gathered, recommendations, candidate_debug, *, music_key, refresh_origin,
):
    """Attach source history for persistence without changing public debug rows."""
    albums = gathered["albums"].values()
    source_by_candidate = {
        (music_key(candidate.get("artist", "")), music_key(candidate.get("album", ""))):
            candidate.get("discovery_sources", [])
        for candidate in albums
    }
    diagnostic_candidate_debug = [
        {
            **row,
            "discovery_sources": source_by_candidate.get(
                (music_key(row.get("artist", "")), music_key(row.get("album", ""))),
                [],
            ),
        }
        for row in candidate_debug
    ]
    return store.record_recommendation_diagnostics(
        database_path, gathered, albums, recommendations,
        refresh_origin=refresh_origin, candidate_diagnostics=diagnostic_candidate_debug,
    )
