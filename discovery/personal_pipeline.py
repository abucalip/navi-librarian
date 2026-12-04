"""Score, allocate, and assemble personal recommendations from gathered inputs."""

import time
from collections import Counter

from discovery import personal_allocator, popularity
from discovery.allocation_contract import AllocationRequest
from discovery.allocation_inputs import build_allocation_inputs
from discovery.candidate_gathering import RecommendationProviders
from discovery.cooldown import prepare_ranking_inputs
from discovery.discovery_mode import discovery_knobs
from discovery.mmr import diversity_setting_to_penalty
from discovery.pick_because import build_pick_context_lookup
from discovery.recommendation_diagnostics import build_candidate_debug, record_pool_diagnostics
from discovery.recommendation_payload import (
    build_personal_recommendation_payload,
    build_recommendation_response,
)
from discovery.recommendations import (
    apply_familiarity_exploration_bonus,
    artist_identity,
    classify_recommendation_candidates,
)
from discovery.selection_policy import selection_request_options
from settings import service as settings


def run_personal_recommendation_pipeline(
    gathered, count, *, providers: RecommendationProviders, database_path,
    ranking_context_override=None, record_diagnostics=True, refresh_origin="direct_api",
    capture_path=None, gathered_override=None, provider_tape=None, popularity_fn=None,
    popularity_available_override=None,
):
    """Return the response payload, recorded popularity calls, and ranking context."""
    albums = gathered["albums"]
    genre_cache = gathered["genre_cache"]
    recent_artists = gathered["recent_artists"]
    recent_family_counts = gathered["recent_family_counts"]
    exploration_families = gathered["exploration_families"]
    music_key = providers.music_key
    settings_read = providers.settings_read

    for candidate in albums.values():
        recent_count = recent_artists.get(music_key(candidate["primary_artist"]), 0)
        candidate_tags = genre_cache.get(candidate.get("artist_mbid"), [])
        apply_familiarity_exploration_bonus(candidate, recent_count, candidate_tags, exploration_families)

    classify_recommendation_candidates(
        albums, genre_cache, gathered["core_families"], exploration_families,
        recent_family_counts, music_key_fn=music_key,
    )
    popularity_available = True if popularity_available_override is None else bool(popularity_available_override)
    popularity_checked, popularity_calls = popularity.run_personal_popularity_pass(
        albums, recent_family_counts, metadata_cache_get=providers.metadata_cache_get,
        metadata_cache_set=providers.metadata_cache_set, music_key=music_key,
        http_post=providers.http_post, capture_path=capture_path, gathered_override=gathered_override,
        provider_tape=provider_tape, popularity_fn=popularity_fn,
    )

    pick_context = build_pick_context_lookup(gathered["listens"], genre_cache, music_key)
    # Empty style targets let measured MMR provide soft diversity.
    diversity_style_targets = {}
    selection_policy = settings.recommendation_selection_policy_value(settings_read)
    targets, policy_options = selection_request_options(
        selection_policy, count, discovery_knobs(settings_read),
    )
    candidate_by_id, allocation_candidates = build_allocation_inputs(
        albums.values(), library_by_title=gathered["library_by_title"], genre_cache=genre_cache,
        music_key=music_key, artist_identity=artist_identity,
    )
    cooled_candidates, ranking_context = prepare_ranking_inputs(
        allocation_candidates, candidate_by_id, database_path, ranking_context_override,
        now_fn=time.time,
        diversity_setting_fn=lambda: settings.recommendation_diversity_value(settings_read),
        feedback_fn=providers.feedback_rows,
    )
    allocation = personal_allocator.allocate_personal_recommendations(AllocationRequest(
        candidates=tuple(cooled_candidates),
        count=count,
        category_targets=targets,
        diversity_style_targets=diversity_style_targets,
        diversity_penalty=diversity_setting_to_penalty(ranking_context["diversity_setting"]),
        family_cap=1,
        **policy_options,
    ))

    recent_artist_play_counts = gathered.get("recent_artist_play_counts", recent_artists)
    found = []
    possible_matches = []
    selected_styles = Counter()
    selected_profile_families = Counter()
    for candidate_id in allocation.selected_candidate_ids:
        candidate = candidate_by_id[candidate_id]
        result = build_personal_recommendation_payload(
            candidate, recent_artist_play_counts.get(music_key(candidate["primary_artist"]), 0),
        )
        result.update(pick_context(candidate))
        result["ownership_check"] = (
            "No exact normalized album-title match found in the indexed "
            "Navidrome inventory; alternate editions may still exist."
        )
        found.append(result)
        style = candidate.get("diversity_style", "other")
        selected_styles[style] += 1
        if style not in diversity_style_targets:
            family = candidate.get("recent_profile_family")
            if family:
                selected_profile_families[family] += 1

    for candidate_id in allocation.ownership_review_candidate_ids:
        candidate = candidate_by_id[candidate_id]
        result = build_personal_recommendation_payload(
            candidate, recent_artist_play_counts.get(music_key(candidate["primary_artist"]), 0),
        )
        result.update(pick_context(candidate))
        result["ownership_note"] = (
            "A same-title album exists in Navidrome under a different "
            "artist credit. Review before treating this as new."
        )
        possible_matches.append(result)

    candidate_debug, candidate_category_counts = build_candidate_debug(
        gathered, candidate_by_id, allocation, targets, count, music_key=music_key,
    )
    pool_diagnostics = None
    if record_diagnostics:
        pool_diagnostics = record_pool_diagnostics(
            database_path, gathered, found, candidate_debug,
            music_key=music_key, refresh_origin=refresh_origin,
        )

    response = build_recommendation_response(
        gathered, allocation, found, possible_matches, targets=targets,
        selection_policy=selection_policy, cooled_candidates=cooled_candidates,
        diversity_style_targets=diversity_style_targets, selected_styles=selected_styles,
        selected_profile_families=selected_profile_families, candidate_debug=candidate_debug,
        candidate_category_counts=candidate_category_counts, pool_diagnostics=pool_diagnostics,
        popularity_available=popularity_available, popularity_checked=popularity_checked,
    )
    return response, popularity_calls, ranking_context
