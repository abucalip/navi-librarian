"""Assemble the Classics discovery list."""

import random
import time

from discovery import popularity
from discovery.classics_candidates import collect_classic_candidates
from discovery.classics_genres import enrich_classic_genres
from discovery.classics_ratings import enrich_critical_ratings
from discovery.genre_block import current_blocked_keys, drop_blocked_items
from discovery.recommendations import (
    diversify_classic_candidates,
    refresh_exploration_scores,
    score_classic_candidates,
)


def build_classics_list(
    snapshot,
    *,
    cache_get,
    cache_set,
    music_key,
    is_album_candidate,
    critical_rating_fn,
    feedback_rows_fn,
    genre_families_fn,
    pause_fn,
    uniform_fn=random.uniform,
    now_fn=time.time,
):
    """Collect, enrich, and diversify unowned classic albums."""
    library_artists = snapshot["artists"]
    owned = {
        (music_key(item["artist"]), music_key(item["album"]))
        for item in snapshot["albums"]
    }
    lookups = popularity.build_discovery_lookups(
        cache_get=cache_get,
        cache_set=cache_set,
        is_album_candidate=is_album_candidate,
    )
    candidates = collect_classic_candidates(
        library_artists,
        owned,
        top_albums_lookup=lookups.top_albums,
        music_key=music_key,
        is_album_candidate=is_album_candidate,
        pause=pause_fn,
    )

    enrich_critical_ratings(candidates.values(), critical_rating_fn)

    # Build a broad candidate pool before choosing the visible collection list.
    # Popularity is only a weak tie-breaker; critical recognition and rotating
    # exploration have much more influence than Last.fm listener totals.
    score_classic_candidates(candidates.values(), uniform_fn)

    ranked = sorted(candidates.values(), key=lambda item: item["exploration_score"], reverse=True)

    enrich_classic_genres(
        ranked,
        lookups.artist_genres,
        genre_families_fn,
    )
    # A blocked genre leaves the pool before the list is chosen (it is also hidden at read time).
    ranked = drop_blocked_items(ranked, current_blocked_keys(feedback_rows_fn, music_key), music_key)

    # Re-sort after enriching the broader pool; add fresh jitter so a manual
    # refresh can rotate recommendations even when upstream API caches are warm.
    refresh_exploration_scores(ranked, uniform_fn)
    ranked.sort(key=lambda item: item["exploration_score"], reverse=True)

    diversified = diversify_classic_candidates(ranked, limit=100, per_artist=2, per_family=8)
    return {
        "list": "classics",
        "source": "Exploration-weighted candidates with MusicBrainz ratings and genre/artist diversity",
        "generated_at": now_fn(),
        "library_artists_considered": len(library_artists),
        "owned_albums_checked": len(owned),
        "critical_ratings_available": sum(
            1 for item in ranked if item["critical_recognition_available"]
        ),
        "items": diversified[:100],
        "diversity_strategy": "Popularity is a weak signal; rotate the pool with genre caps and at most two albums per artist.",
        "limitations": [
            "Last.fm top-album lists are popularity signals, not definitive critical consensus.",
            "MusicBrainz ratings are community-supplied and may be absent or based on few votes.",
            "Ownership checks compare normalized artist and album names; aliases and editions may need review.",
        ],
    }
