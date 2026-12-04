"""Pure cached discovery-list filtering and response projection."""
from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from typing import Any

from discovery.deep_dive_bridge import bridge_from_stored_deep_dives
from discovery.genre_block import blocked_item_predicate
from discovery.lens_storage import serve_lens_list
from discovery.pick_why import attach_why
from discovery.snapshot import serve_snapshot


# Lists that grow with Deep Dives albums at read time (the lens lists use build_lens_list_response).
BRIDGED_LISTS = frozenset({"personal", "classics", "new_releases"})


def owned_predicate(
    snapshot: Mapping[str, Any],
    music_key: Callable[[Any], str],
) -> Callable[[Mapping[str, Any]], bool]:
    owned = {
        (music_key(album.get("artist", "")), music_key(album.get("album", "")))
        for album in snapshot["albums"]
    }
    return lambda item: (
        music_key(item.get("artist", "")), music_key(item.get("album", ""))
    ) in owned


def get_discovery_list(
    list_name: str,
    count: int,
    *,
    read_list: Callable[[str], dict[str, Any] | None],
    feedback_rows: Callable[[], list[dict[str, Any]]],
    library_snapshot: Callable[[], Mapping[str, Any]],
    acquisition_jobs: Callable[[], Iterable[Mapping[str, Any]]],
    music_key: Callable[[Any], str],
    is_album_candidate: Callable[[Any], bool],
    on_stale: Callable[[Mapping[str, Any]], Any] | None = None,
) -> str:
    """Read a discovery list with its current feedback and ownership filters."""
    if list_name not in {"personal", "for_me", "classics", "artist_deep_dive", "new_releases"}:
        return json.dumps({
            "error": "list_name must be personal, classics, artist_deep_dive, new_releases, or for_me."
        })
    if not 1 <= count <= 150:
        return json.dumps({"error": "count must be between 1 and 150"})

    feedback = feedback_rows()
    saved = {
        (row["artist_key"], row["album_key"]): row
        for row in feedback
        if row["scope"] == "album" and row["status"] == "for_me"
    }

    if list_name == "for_me":
        return build_for_me_list_response(saved, count, library_snapshot=library_snapshot, music_key=music_key)

    try:
        acquired = {
            (job["artist_key"], job["album_key"])
            for job in acquisition_jobs()
            if job["status"] == "imported"
        }
    except Exception:
        acquired = set()
    return build_cached_discovery_list_response(
        list_name,
        count,
        read_list,
        feedback,
        saved,
        music_key,
        is_album_candidate, library_snapshot,
        today=date.today().isoformat(),
        acquired=acquired,
        bridge=lambda shown, hidden: bridge_from_stored_deep_dives(read_list, shown, hidden, music_key),
        on_stale=on_stale,
    )


def build_for_me_list_response(
    saved: Mapping[tuple[str, str], dict[str, Any]],
    count: int,
    *,
    library_snapshot: Callable[[], Mapping[str, Any]],
    music_key: Callable[[Any], str],
) -> str:
    """Project bookmarks in update order with their current inventory status."""
    try:
        snapshot = library_snapshot()
        owned = {
            (music_key(a.get("artist", "")), music_key(a.get("album", "")))
            for a in snapshot["albums"]
        }
        inventory_available = True
    except Exception:
        owned = set()
        inventory_available = False

    entries = []
    for row in sorted(saved.values(), key=lambda item: item["updated_at"], reverse=True):
        entries.append({
            "artist": row["artist"],
            "album": row["album"],
            "saved_at": row["created_at"],
            "updated_at": row["updated_at"],
            "acquired": (
                (row["artist_key"], row["album_key"]) in owned
                if inventory_available else None
            ),
            "metadata": row["metadata"],
        })
    return json.dumps({
        "list": "for_me",
        "count": len(entries[:count]),
        "total": len(entries),
        "items": entries[:count],
        "library_inventory_available": inventory_available,
        "read_only_except_user_list": True,
    }, ensure_ascii=False, indent=2)


def build_cached_discovery_list_response(
    list_name: str,
    count: int,
    read_list: Callable[[str], dict[str, Any] | None],
    feedback: list[dict[str, Any]],
    saved: Mapping[tuple[str, str], dict[str, Any]],
    music_key: Callable[[Any], str],
    is_album_candidate: Callable[[Any], bool],
    library_snapshot: Callable[[], Mapping[str, Any]] | None = None,
    on_stale: Callable[[Mapping[str, Any]], Any] | None = None,
    today: str | None = None,
    acquired: set[tuple[str, str]] | None = None,
    bridge: Callable[[list[Any], Callable[[Mapping[str, Any]], bool]], list[Mapping[str, Any]]] | None = None,
) -> str:
    """Build the legacy JSON response for a cached discovery list.

    For the personal list, ``library_snapshot`` (when given) re-checks stored items
    against the current library on every read (roadmap 3.4). If the library cannot
    be read, the stored items are served unfiltered and the diagnostics say so.
    ``on_stale`` (personal list only) is called with the stored row so a stale snapshot
    can start a background rebuild; the stored list is served regardless of its outcome.
    ``today`` (ISO date, new_releases only) hides stored items released after it, so a
    list built earlier never shows releases that are still in the future.
    ``acquired`` contains normalized identities already imported by the app and hides
    them from every list while the library snapshot catches up with Navidrome.
    Non-personal lists are also re-checked against the library snapshot on read.
    ``bridge`` (``discovery.deep_dive_bridge``; personal, classics and new_releases only) is called
    with the shown items and a ``hidden`` check (dismissed, saved, imported, owned, blocked genre)
    and returns extra Deep Dives albums, which follow the first ``count`` and do not count against
    it. An error in it leaves the list as it was.
    """
    cached = read_list(list_name)
    if not cached:
        return json.dumps({
            "list": list_name,
            "generated_at": None,
            "items": [],
            "message": "No saved list yet. Use discovery_refresh_list or wait for the daily background refresh.",
        }, ensure_ascii=False, indent=2)

    if on_stale is not None and list_name == "personal":
        try:
            on_stale(cached)
        except Exception:
            pass
    payload = cached["payload"]
    source_items = payload.get("recommendations", []) if list_name == "personal" else payload.get("items", [])
    stored_total = len(source_items)
    read_filter = None
    personal_owned = None
    if list_name == "personal" and library_snapshot is not None:
        try:
            owned = owned_predicate(library_snapshot(), music_key)
        except Exception:
            read_filter = {"ownership_checked": False}
        else:
            personal_owned = owned
            served_payload, counts = serve_snapshot(payload, owned)
            payload = served_payload
            source_items = payload.get("recommendations", [])
            read_filter = {"ownership_checked": True, **counts}
    dismissed_albums = {
        (row["artist_key"], row["album_key"])
        for row in feedback
        if row["scope"] == "album" and row["status"] == "not_for_me"
    }
    dismissed_artists = {
        row["artist_key"]
        for row in feedback
        if row["scope"] == "artist" and row["status"] == "not_for_me_artist"
    }
    genre_blocked = blocked_item_predicate(feedback, music_key)
    acquired = acquired or set()
    library_owned = None
    if list_name != "personal" and library_snapshot is not None:
        try:
            library_owned = owned_predicate(library_snapshot(), music_key)
        except Exception:
            library_owned = None
    def hidden(item: Mapping[str, Any]) -> bool:
        artist_key = music_key(item.get("artist", ""))
        album_key = music_key(item.get("album", ""))
        identity = (artist_key, album_key)
        return bool(
            identity in dismissed_albums or artist_key in dismissed_artists
            or identity in saved or genre_blocked(item) or identity in acquired
            or (library_owned or personal_owned or (lambda _item: False))(item))

    visible = []
    for item in source_items:
        if list_name != "for_me" and not is_album_candidate(item):
            continue
        if hidden(item):
            continue
        if (
            list_name == "new_releases"
            and today is not None
            and str(item.get("first_release_date") or "") > today
        ):
            continue
        visible.append(item)

    shown = visible[:count]
    extras: list[Mapping[str, Any]] = []
    if bridge is not None and list_name in BRIDGED_LISTS and shown:
        try:
            extras = list(bridge(shown, hidden))
        except Exception:
            extras = []
    items_with_why = attach_why(shown + extras, list_name=list_name)
    result = {
        "list": list_name,
        "generated_at": cached["generated_at"],
        "total_before_feedback": stored_total,
        "count": min(count, len(visible)),
        "items": items_with_why,
        "source": payload.get("source"),
        "limitations": payload.get("limitations", []),
    }
    if bridge is not None and list_name in BRIDGED_LISTS:
        result["bridged_count"] = len(extras)
    if list_name == "personal":
        result["recommendations"] = items_with_why
        result["diagnostics"] = {
            key: payload.get(key)
            for key in (
                "source", "recent_listens_retrieved", "library_albums_indexed",
                "metadata_lookup_errors", "limitations"
            )
            if key in payload
        }
        if read_filter is not None:
            result["diagnostics"]["read_filter"] = read_filter
    for key in (
        "library_artists_considered", "owned_albums_checked",
        "critical_ratings_available", "artists_with_three_or_more_owned_albums",
        "missing_albums_and_similar_artist_candidates",
    ):
        if key in payload:
            result[key] = payload[key]
    return json.dumps(result, ensure_ascii=False, indent=2)


def dismissed_predicate(
    feedback: list[dict[str, Any]],
    music_key: Callable[[Any], str],
) -> Callable[[Mapping[str, Any]], bool]:
    """Return a check for albums and artists the listener marked "Not for me", and blocked genres.

    Same rules as the Discover path: an album dismissal matches its artist and album keys, and
    an artist dismissal matches every album by that artist.
    """
    dismissed_albums = {
        (row["artist_key"], row["album_key"])
        for row in feedback
        if row["scope"] == "album" and row["status"] == "not_for_me"
    }
    dismissed_artists = {
        row["artist_key"]
        for row in feedback
        if row["scope"] == "artist" and row["status"] == "not_for_me_artist"
    }

    genre_blocked = blocked_item_predicate(feedback, music_key)

    def is_dismissed(item: Mapping[str, Any]) -> bool:
        artist_key = music_key(item.get("artist", ""))
        return (
            (artist_key, music_key(item.get("album", ""))) in dismissed_albums
            or artist_key in dismissed_artists
            or genre_blocked(item)
        )

    return is_dismissed


def build_lens_list_response(
    lens_name: str,
    count: int,
    cached: Mapping[str, Any] | None,
    is_owned: Callable[[Mapping[str, Any]], bool] | None,
    is_dismissed: Callable[[Mapping[str, Any]], bool] | None = None,
    bridge: Callable[[list[Mapping[str, Any]], list[Any]], list[Mapping[str, Any]]] | None = None,
) -> str:
    """Build the JSON response for one stored lens list (Engine 2, Phase 4, slices 3 and 5).

    ``is_owned`` (None when the library could not be read) removes owned albums at read time;
    ``is_dismissed`` (None when the feedback could not be read) removes "Not for me" albums the
    same way. The stored order and ranks are kept. The response reports which checks ran and
    aggregate counts only.

    ``bridge`` (``discovery.deep_dive_bridge``) is called with the served albums and the seed tags
    and returns extra albums, which follow the first ``count`` with the ranks continuing; they do not
    count against ``count``. An error in it leaves the list as it was.
    """
    if not cached:
        return json.dumps({
            "list": lens_name,
            "generated_at": None,
            "items": [],
            "message": "No saved list yet. The daily lens refresh has not stored one.",
        }, ensure_ascii=False, indent=2)

    payload = cached["payload"]
    stored = payload.get("albums") if isinstance(payload.get("albums"), list) else []
    if is_owned is None and is_dismissed is None:
        served, read_filter = dict(payload), {"ownership_checked": False}
    else:
        served, counts = serve_lens_list(payload, is_owned or (lambda _item: False), is_dismissed)
        read_filter = {"ownership_checked": is_owned is not None, **counts}
    # Ranks count what the listener sees: a dismissed or owned album leaves no gap at the top.
    # Entries that are not albums are dropped here, as filter_snapshot drops them when checks run,
    # so an unchecked read of a malformed cache entry still serves a valid response.
    stored_albums = served.get("albums")
    if not isinstance(stored_albums, list):
        stored_albums = []
    usable = [album for album in stored_albums if isinstance(album, Mapping)]
    albums = [{**album, "rank": position} for position, album in enumerate(usable, start=1)]
    shown = albums[:count]
    extras: list[Mapping[str, Any]] = []
    if bridge is not None and shown:
        try:
            extras = bridge(shown, payload.get("seed_tags") or [])
        except Exception:
            extras = []
    shown = attach_why(
        shown + [{**extra, "rank": position} for position, extra in enumerate(extras, start=len(shown) + 1)],
        list_name=lens_name,
    )
    return json.dumps({
        "list": lens_name,
        "label": payload.get("label"),
        "day": payload.get("day"),
        "generated_at": cached["generated_at"],
        "total_before_filter": len(stored),
        "count": min(count, len(albums)),
        "bridged_count": len(extras),
        "items": shown,
        "seed_tags": payload.get("seed_tags", []),
        "read_filter": read_filter,
    }, ensure_ascii=False, indent=2)
