"""Save Discair-generated local mix editions to the Playlist Inbox and Navidrome."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Literal

from discovery.playlist_sync import SyncResult, sync_edition
from discovery.recording_match import TrackMatch
from discovery.rediscover_library import DEFAULT_LIMIT, build_rediscover_mix
from discovery.search.index import OwnedData
from integrations.listenbrainz.jspf import PlaylistTrack
from integrations.navidrome.playlists import PlaylistClient
from intelligence.store import open_readonly, open_writer
from intelligence.store.playlist_editions import (
    PlaylistSnapshot,
    current_edition_id,
    get_edition,
    publish_edition,
)

LOCAL_SOURCE_KIND = "local"
LOCAL_CREATOR = "Discair"
REDISCOVER_RECIPE = "rediscover"
REDISCOVER_TITLE = "Discair · Rediscover your library"


@dataclass(frozen=True)
class LocalMixRecipe:
    """Definition of a recurring Discair-generated local mix."""

    key: str
    title: str
    generate: Callable[[OwnedData], Iterable[TrackMatch]]


@dataclass(frozen=True)
class LocalMixResult:
    """Outcome of publishing and optionally syncing one scheduled local mix edition."""

    state: Literal[
        "synced",
        "saved",
        "empty",
        "busy",
        "pending",
        "conflict",
        "missing",
        "unlinked",
        "superseded",
        "index_unavailable",
    ]
    edition_id: int | None = None
    sync: SyncResult | None = None


def _require_text(value: str, label: str) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned:
        raise ValueError(f"{label} is required.")
    return cleaned


def local_feed_key(recipe_key: str) -> str:
    """Return the stable rolling-copy feed key for a local mix recipe."""
    return f"{LOCAL_SOURCE_KIND}:{_require_text(recipe_key, 'Recipe key')}"


def _snapshot_track(position: int, track: PlaylistTrack) -> dict[str, Any]:
    return {
        "position": position,
        "recording_mbid": track.recording_mbid,
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "duration_ms": track.duration_ms,
    }


def local_mix_snapshot(
    recipe_key: str,
    edition_key: str,
    matches: Iterable[TrackMatch],
    *,
    title: str,
    now: float,
) -> PlaylistSnapshot:
    """Build an Inbox snapshot with Discair attribution for a scheduled local mix."""
    clean_recipe = _require_text(recipe_key, "Recipe key")
    clean_edition = _require_text(edition_key, "Scheduled edition key")
    clean_title = _require_text(title, "Playlist title")
    if not isfinite(now):
        raise ValueError("Generation time must be finite.")
    tracks = tuple(
        _snapshot_track(position, match.track)
        for position, match in enumerate(matches)
    )
    metadata = {
        "title": clean_title,
        "creator": LOCAL_CREATOR,
        "source_patch": clean_recipe,
        "generated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
    }
    return PlaylistSnapshot(LOCAL_SOURCE_KIND, clean_recipe, clean_edition, metadata, tracks)


def save_local_mix_edition(
    store_path,
    recipe: LocalMixRecipe,
    owned: OwnedData | None,
    *,
    edition_key: str,
    now: float,
    navidrome: PlaylistClient | None = None,
    scan_marker=None,
) -> LocalMixResult:
    """Publish a scheduled local mix edition to the Inbox and sync its rolling copy.

    Keyed by ``(recipe.key, edition_key)``. Retrying the same scheduled edition
    reuses the saved immutable snapshot before retrying Navidrome sync. Empty
    generation or an unavailable owned index retains the prior edition untouched.
    """
    clean_recipe = _require_text(recipe.key, "Recipe key")
    clean_title = _require_text(recipe.title, "Playlist title")
    clean_edition = _require_text(edition_key, "Scheduled edition key")
    if not isfinite(now):
        raise ValueError("Generation time must be finite.")

    with closing(open_readonly(store_path)) as db:
        existing_id = current_edition_id(db, LOCAL_SOURCE_KIND, clean_recipe)
        current = get_edition(db, existing_id) if existing_id is not None else None

    if owned is None:
        return LocalMixResult("index_unavailable", current.id if current else None)

    if current is not None and current.snapshot.edition_key == clean_edition:
        edition_id = current.id
    else:
        matches = tuple(recipe.generate(owned))
        if not matches:
            return LocalMixResult("empty", current.id if current else None)
        snapshot = local_mix_snapshot(
            clean_recipe, clean_edition, matches, title=clean_title, now=now,
        )
        with closing(open_writer(store_path)) as db:
            edition_id = publish_edition(
                db,
                snapshot,
                expected_current_id=current.id if current else None,
                fetched_at=now,
            )
        if edition_id is None:
            return LocalMixResult("superseded")

    if navidrome is None:
        return LocalMixResult("saved", edition_id)

    sync = sync_edition(
        store_path,
        navidrome,
        feed_key=local_feed_key(clean_recipe),
        edition_id=edition_id,
        name=clean_title,
        owned=owned,
        scan_marker=scan_marker,
    )
    return LocalMixResult(sync.state, edition_id, sync)


def save_rediscover_edition(
    store_path,
    owned: OwnedData | None,
    *,
    edition_key: str,
    now: float,
    listens: Iterable[Mapping[str, Any]] = (),
    limit: int = DEFAULT_LIMIT,
    hated: frozenset[str] = frozenset(),
    navidrome: PlaylistClient | None = None,
    scan_marker=None,
) -> LocalMixResult:
    """Generate and save a scheduled Rediscover your library edition to the Inbox."""
    recipe = LocalMixRecipe(
        key=REDISCOVER_RECIPE,
        title=REDISCOVER_TITLE,
        generate=lambda data: build_rediscover_mix(data, listens, now=now, limit=limit, hated=hated),
    )
    return save_local_mix_edition(
        store_path,
        recipe,
        owned,
        edition_key=edition_key,
        now=now,
        navidrome=navidrome,
        scan_marker=scan_marker,
    )
