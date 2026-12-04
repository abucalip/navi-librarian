"""Assemble the Artist Deep Dive discovery list."""

import random
import time

from discovery import deep_dive_candidates, popularity
from discovery.genre_block import current_blocked_keys, drop_blocked_items
from discovery.recommendations import rank_and_diversify_deep_dive_candidates


def build_artist_deep_dive_list(
    snapshot,
    *,
    cache_get,
    cache_set,
    read_list_fn,
    music_key,
    is_album_candidate,
    critical_rating_fn,
    feedback_rows_fn,
    genre_families_fn,
    pause_fn,
    uniform_fn=random.uniform,
    now_fn=time.time,
):
    """Rank missing albums and similar artists around existing library depth."""
    artists = snapshot["artists"]
    albums = snapshot["albums"]
    owned_artists = {
        music_key(item["name"]): item
        for item in artists
    }
    owned_albums = {
        (music_key(item["artist"]), music_key(item["album"]))
        for item in albums
    }
    anchors = [
        item for item in artists
        if item["album_count"] >= 3 and item["name"]
    ]
    candidates = {}

    lookups = popularity.build_discovery_lookups(
        cache_get=cache_get,
        cache_set=cache_set,
        is_album_candidate=is_album_candidate,
    )
    deep_dive_candidates.collect_missing_album_candidates(
        anchors, owned_albums, candidates,
        top_albums_lookup=lookups.top_albums, music_key=music_key, pause=pause_fn,
    )
    # Only albums by artists with 3+ owned albums are reused from the resolved
    # personal pool, so this lane stays anchored in library depth.
    personal_cache = read_list_fn("personal")
    personal_payload = personal_cache.get("payload", {}) if personal_cache else {}
    deep_dive_candidates.merge_resolved_pool_candidates(
        personal_payload.get("debug_all_candidates", []),
        {music_key(item["name"]): item for item in anchors},
        owned_albums, candidates, music_key=music_key,
    )
    deep_dive_candidates.collect_similar_artist_candidates(
        anchors, owned_artists, owned_albums, candidates,
        similar_artists_lookup=lookups.similar_artists,
        top_albums_lookup=lookups.top_albums, music_key=music_key, pause=pause_fn,
    )
    deep_dive_candidates.enrich_candidate_genres(
        candidates.values(),
        artist_genres=lookups.artist_genres,
        genre_families=genre_families_fn,
        music_key=music_key,
    )
    ranked, diversified = rank_and_diversify_deep_dive_candidates(
        drop_blocked_items(candidates.values(), current_blocked_keys(feedback_rows_fn, music_key), music_key),
        music_key=music_key,
        is_album_candidate=is_album_candidate,
        jitter=uniform_fn,
    )
    # Resolve years only for a bounded top slice with MusicBrainz IDs. The
    # release-group metadata is cached, so later refreshes reuse these lookups.
    for item in ranked[:25]:
        if item.get("year") or not item.get("mbid"):
            continue
        rating = critical_rating_fn(item.get("mbid"), include_year=True)
        if rating and rating.get("year"):
            item["year"] = rating["year"]
    return {
        "list": "artist_deep_dive",
        "source": "Library depth + similar-artist candidates, exploration rotation and genre diversity",
        "generated_at": now_fn(),
        "artists_with_three_or_more_owned_albums": len(anchors),
        "missing_albums_and_similar_artist_candidates": len(ranked),
        "items": diversified[:150],
        # Ranked candidates the diversity pass held back (artist, anchor and family caps). Deep Dives does
        # not show them; the lens lists bridge from them (discovery/deep_dive_bridge.py), uncapped by artist.
        "extra_items": [item for item in ranked if id(item) not in {id(shown) for shown in diversified[:150]}][:150],
        "limitations": [
            "Artist similarity is sourced from Last.fm and is not a guarantee of musical fit.",
            "Popularity is deliberately down-weighted and candidates rotate across genres and artists.",
            "Ownership checks compare normalized artist and album names; aliases and editions may need review.",
        ],
    }
