"""Shared canonical album grouping, type ranking, and cached Essentials lookup.

Read-only helpers shared by Connections traversal and Artist/Album Paths so
reissues, remasters, and deluxe editions collapse to one canonical album and
compilations/box sets sort after core studio and live albums. Zero network calls
and zero store writes.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from integrations.listenbrainz.popularity import (
    POPULARITY_CACHE_PREFIX,
    POPULARITY_TTL_SECONDS,
    TOP_RELEASE_GROUPS_CACHE_PREFIX,
)

REL_MEMBER_OF = "member_of"
ESSENTIAL_MIN_PLAYCOUNT = 100
ESSENTIAL_MIN_LISTENERS = 25

# Explicit reissue/edition/format qualifiers allowed to be stripped from trailing segments.
_EDITION_KEYWORD_RE = re.compile(
    r"\b("
    r"remaster(?:ed)?|re-?issue(?:d)?|deluxe|expanded|anniversary|bonus\s+tracks?|"
    r"collector'?s?|complete\s+masters|legacy\s+edition|special\s+edition|"
    r"limited\s+edition|mono|stereo|sacd|shm-?cd|blu-?spec|xrcd|hdcd|"
    r"japan(?:ese)?(?:\s+edition|\s+press(?:ing)?)?|"
    r"(?:disc|cd|vol(?:ume)?\.?)\s*\d+|"
    r"(?:19|20)\d{2}\s+(?:remaster(?:ed)?|re-?issue(?:d)?|edition|mix|mono|stereo)"
    r")\b",
    re.IGNORECASE,
)

_TRAILING_PAREN_RE = re.compile(r"\s*\(([^()]*)\)\s*$")
_TRAILING_BRACKET_RE = re.compile(r"\s*\[([^\[\]]*)\]\s*$")
_TRAILING_SEP_RE = re.compile(r"\s*(?::|\s+[-–—]\s+)\s*([^:–—-]+?)\s*$")
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")

_COMPILATION_SECONDARY = frozenset({"compilation", "remix", "dj-mix", "interview", "audio drama"})
_COMPILATION_TITLE_MARKERS = (
    "the best of ",
    "best of ",
    "greatest hits",
    "integral ",
    "anthology",
    "very best of",
    "essential collection",
    "the complete ",
    "original mono recordings",
    "complete recordings",
    "box set",
)


def canonical_album_title(title: str | None) -> str:
    """Normalize an album title for edition folding without stripping real subtitles.

    Only trailing parentheticals, brackets, or ``:`` / `` - `` suffixes containing
    explicit reissue/edition/format keywords are removed.
    """
    text = (title or "").strip()
    if not text:
        return ""
    while True:
        stripped = _strip_edition_suffix(text)
        if stripped == text:
            break
        text = stripped
    text = text.casefold()
    text = _PUNCT_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    return text


def _strip_edition_suffix(text: str) -> str:
    for pattern in (_TRAILING_PAREN_RE, _TRAILING_BRACKET_RE):
        match = pattern.search(text)
        if match and _EDITION_KEYWORD_RE.search(match.group(1)):
            candidate = text[:match.start()].strip()
            if candidate:
                return candidate
    match = _TRAILING_SEP_RE.search(text)
    if match and _EDITION_KEYWORD_RE.search(match.group(1)):
        candidate = text[:match.start()].strip()
        if candidate:
            return candidate
    return text


def is_essential(playcount: int, listeners: int) -> bool:
    """True when ListenBrainz counts meet the artist-page Essentials thresholds."""
    return playcount >= ESSENTIAL_MIN_PLAYCOUNT and listeners >= ESSENTIAL_MIN_LISTENERS


def _chunks(values: list[int], size: int = 500) -> Iterable[list[int]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def resolve_release_groups(
    db: sqlite3.Connection,
    release_ids: Iterable[int],
    generation: int,
    rg_cache: dict[int, int | None],
) -> None:
    """Batch-populate ``rg_cache`` (``release_id -> release_group_id or None``)."""
    missing = sorted({i for i in release_ids if i not in rg_cache})
    for chunk in _chunks(missing):
        for rid in chunk:
            rg_cache[rid] = None
        marks = ",".join("?" * len(chunk))
        rows = db.execute(
            f"SELECT from_id, to_id FROM edges WHERE relation = ? AND generation = ? "
            f"AND from_id IN ({marks}) ORDER BY id",
            [REL_MEMBER_OF, generation, *chunk],
        ).fetchall()
        for row in rows:
            if rg_cache[row["from_id"]] is None:
                rg_cache[row["from_id"]] = row["to_id"]


def album_group_key(
    db: sqlite3.Connection,
    entity_id: int,
    entity_type: str,
    canonical_name: str | None,
    *,
    generation: int,
    rg_cache: dict[int, int | None],
) -> tuple[str, int | str]:
    """Canonical grouping key for an album entity (preferring release_group id)."""
    if entity_type == "release_group":
        return ("rg", entity_id)
    if entity_type == "release":
        if entity_id not in rg_cache:
            resolve_release_groups(db, (entity_id,), generation, rg_cache)
        group_id = rg_cache.get(entity_id)
        if group_id is not None:
            return ("rg", group_id)
    title_key = canonical_album_title(canonical_name)
    return ("title", title_key) if title_key else ("id", entity_id)


def release_group_members(
    db: sqlite3.Connection,
    group_ids: Iterable[int],
    generation: int,
) -> dict[int, list[int]]:
    """Batch-read ``member_of`` release IDs for each ``release_group`` ID."""
    ids = sorted(set(group_ids))
    out: dict[int, list[int]] = {gid: [] for gid in ids}
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        rows = db.execute(
            f"SELECT from_id, to_id FROM edges WHERE relation = ? AND generation = ? "
            f"AND to_id IN ({marks}) ORDER BY from_id",
            [REL_MEMBER_OF, generation, *chunk],
        ).fetchall()
        for row in rows:
            members = out.setdefault(row["to_id"], [])
            if row["from_id"] not in members:
                members.append(row["from_id"])
    return out


def album_type_rank(
    db: sqlite3.Connection,
    entity_ids: Iterable[int],
    names: Mapping[int, str | None],
    *,
    generation: int,
    rg_cache: dict[int, int | None],
) -> dict[int, int]:
    """Rank albums by release type: 0 studio, 1 live, 2 EP/single/other, 3 compilation/box set."""
    ids = sorted(set(entity_ids))
    if not ids:
        return {}
    types: dict[int, str] = {}
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for row in db.execute(f"SELECT id, type FROM entities WHERE id IN ({marks})", chunk):
            types[row["id"]] = row["type"]
    releases = [eid for eid in ids if types.get(eid) == "release"]
    if releases:
        resolve_release_groups(db, releases, generation, rg_cache)

    rg_of: dict[int, int] = {}
    for eid in ids:
        if types.get(eid) == "release_group":
            rg_of[eid] = eid
        elif types.get(eid) == "release" and rg_cache.get(eid) is not None:
            rg_of[eid] = rg_cache[eid]  # type: ignore[assignment]

    facts: dict[int, tuple[str | None, tuple[str, ...]]] = {}
    rg_ids = sorted(set(rg_of.values()))
    for chunk in _chunks(rg_ids):
        marks = ",".join("?" * len(chunk))
        rows = db.execute(
            f"SELECT entity_id, primary_type, secondary_types FROM release_group_facts "
            f"WHERE entity_id IN ({marks})",
            chunk,
        ).fetchall()
        for row in rows:
            raw_secondary = row["secondary_types"] or "[]"
            try:
                parsed = json.loads(raw_secondary)
                secondary = tuple(str(s).casefold() for s in parsed if s) if isinstance(parsed, list) else ()
            except (TypeError, ValueError):
                secondary = ()
            primary = (row["primary_type"] or "").casefold() or None
            facts[row["entity_id"]] = (primary, secondary)

    ranks: dict[int, int] = {}
    for eid in ids:
        name = (names.get(eid) or "").casefold()
        rg_id = rg_of.get(eid)
        if rg_id is not None and rg_id in facts:
            primary, secondary = facts[rg_id]
            sec_set = set(secondary)
            if sec_set & _COMPILATION_SECONDARY:
                ranks[eid] = 3
            elif "live" in sec_set:
                ranks[eid] = 1
            elif primary in (None, "album"):
                ranks[eid] = 3 if _looks_like_compilation(name) else 0
            else:
                ranks[eid] = 2
        else:
            ranks[eid] = 3 if _looks_like_compilation(name) else 0
    return ranks


def _looks_like_compilation(name_lower: str) -> bool:
    if not name_lower:
        return False
    return any(name_lower.startswith(marker) or f" {marker}" in name_lower for marker in _COMPILATION_TITLE_MARKERS)


def cached_artist_essentials(
    cache_get: Callable[..., Any] | None,
    artist_mbid: str | None,
    rg_mbids: Iterable[str] = (),
) -> dict[str, tuple[int, int]]:
    """Read cached ListenBrainz album popularity as ``{mbid_or_title: (playcount, listeners)}``.

    Pure cache read: never performs network calls and silently ignores cache misses
    or negative entries.
    """
    if cache_get is None:
        return {}
    out: dict[str, tuple[int, int]] = {}
    if artist_mbid:
        mbid = artist_mbid.strip().lower()
        if mbid:
            cached = _safe_cache_get(cache_get, f"{TOP_RELEASE_GROUPS_CACHE_PREFIX}{mbid}")
            if isinstance(cached, list):
                for entry in cached:
                    if not isinstance(entry, Mapping):
                        continue
                    pair = _extract_counts(entry)
                    if pair is None:
                        continue
                    rg_mbid = str(entry.get("release_group_mbid") or "").strip().lower()
                    if rg_mbid:
                        _merge_counts(out, rg_mbid, pair)
                    title_key = canonical_album_title(entry.get("name"))
                    if title_key:
                        _merge_counts(out, title_key, pair)
    for raw_mbid in rg_mbids:
        rg_mbid = str(raw_mbid or "").strip().lower()
        if not rg_mbid:
            continue
        cached = _safe_cache_get(cache_get, f"{POPULARITY_CACHE_PREFIX}{rg_mbid}")
        if isinstance(cached, Mapping) and not cached.get("negative"):
            pair = _extract_counts(cached)
            if pair is not None:
                _merge_counts(out, rg_mbid, pair)
    return out


def _safe_cache_get(cache_get: Callable[..., Any], key: str) -> Any:
    try:
        return cache_get(key, ttl_seconds=POPULARITY_TTL_SECONDS)
    except TypeError:
        try:
            return cache_get(key, POPULARITY_TTL_SECONDS)
        except Exception:
            return None
    except Exception:
        return None


def _extract_counts(entry: Mapping[str, Any]) -> tuple[int, int] | None:
    playcount = entry.get("playcount")
    listeners = entry.get("listeners")
    if isinstance(playcount, bool) or not isinstance(playcount, (int, float)):
        return None
    if isinstance(listeners, bool) or not isinstance(listeners, (int, float)):
        listeners = 0
    return int(playcount), int(listeners)


def _merge_counts(target: dict[str, tuple[int, int]], key: str, pair: tuple[int, int]) -> None:
    existing = target.get(key)
    if existing is None or pair > existing:
        target[key] = pair


_RECORDING_DATE_RELATIONS = (
    "recorded at",
    "instrument",
    "vocal",
    "performer",
    "main performer",
    "producer",
    "engineer",
    "recording",
)


def _year_prefix(date: str | None) -> str | None:
    head = (date or "").strip()[:4]
    return head if len(head) == 4 and head.isdigit() else None


def _releases_with_tracks(
    db: sqlite3.Connection,
    release_ids: Iterable[int],
    generation: int,
) -> set[int]:
    """Return the subset of ``release_ids`` that have at least one recording/work edge."""
    ids = sorted(set(release_ids))
    if not ids:
        return set()
    has_tracks: set[int] = set()
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for row in db.execute(
            f"SELECT DISTINCT e.to_id AS rid FROM edges e "
            f"JOIN entities t ON t.id = e.from_id "
            f"WHERE e.generation = ? AND e.to_id IN ({marks}) AND t.type IN ('recording', 'work')",
            [generation, *chunk],
        ):
            has_tracks.add(row["rid"])
        for row in db.execute(
            f"SELECT DISTINCT e.from_id AS rid FROM edges e "
            f"JOIN entities t ON t.id = e.to_id "
            f"WHERE e.generation = ? AND e.from_id IN ({marks}) AND t.type IN ('recording', 'work')",
            [generation, *chunk],
        ):
            has_tracks.add(row["rid"])
    return has_tracks


def canonical_credit_editions(
    db: sqlite3.Connection,
    rep_id: int,
    all_releases: Iterable[int],
    meta: Mapping[int, tuple[str, str, str, int, str]],
    *,
    generation: int,
) -> tuple[int, ...]:
    """Choose only the earliest canonical release(s) as the credit source for a folded album.

    Prevents later bonus-track, deluxe, or public-domain multi-album reissues from leaking
    unrelated tracks and sidemen onto the canonical album while still falling back to a later
    edition if the earliest pressing has no track links in the store.
    """
    candidates = sorted(set(all_releases))
    if not candidates:
        return ()
    if len(candidates) == 1:
        return (candidates[0],)

    with_tracks = _releases_with_tracks(db, candidates, generation)
    by_year: dict[str, list[int]] = {}
    undated: list[int] = []
    for rid in candidates:
        year = _year_prefix(meta.get(rid, ("", "", "", 0, ""))[4])
        if year is not None:
            by_year.setdefault(year, []).append(rid)
        else:
            undated.append(rid)

    for year in sorted(by_year):
        in_year = by_year[year]
        tracked = [rid for rid in in_year if rid in with_tracks]
        if tracked:
            return tuple(tracked)

    tracked_undated = [rid for rid in undated if rid in with_tracks]
    if tracked_undated:
        return (tracked_undated[0],)
    if rep_id in candidates:
        return (rep_id,)
    return (candidates[0],)


def original_album_dates(
    db: sqlite3.Connection,
    entity_ids: Iterable[int],
    *,
    generation: int,
    rg_cache: dict[int, int | None] | None = None,
    folded_editions: Mapping[int, Iterable[int]] | None = None,
) -> dict[int, str | None]:
    """Earliest original release date per album across its release group and folded editions.

    Prefers ``min(release_group_facts.first_release_date, earliest sibling/folded release_facts.date)``
    so reissues always resolve to the original release date in Connections and Paths.
    """
    ids = sorted(set(entity_ids))
    if not ids:
        return {}
    cache = rg_cache if rg_cache is not None else {}
    types: dict[int, str] = {}
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for row in db.execute(f"SELECT id, type FROM entities WHERE id IN ({marks})", chunk):
            types[row["id"]] = row["type"]

    releases = [eid for eid in ids if types.get(eid) == "release"]
    if releases:
        resolve_release_groups(db, releases, generation, cache)

    rg_of: dict[int, int] = {}
    for eid in ids:
        if types.get(eid) == "release_group":
            rg_of[eid] = eid
        elif types.get(eid) == "release" and cache.get(eid) is not None:
            rg_of[eid] = cache[eid]  # type: ignore[assignment]

    rg_ids = sorted(set(rg_of.values()))
    rg_members = release_group_members(db, rg_ids, generation) if rg_ids else {}

    rg_first_dates: dict[int, str] = {}
    for chunk in _chunks(rg_ids):
        marks = ",".join("?" * len(chunk))
        for row in db.execute(
            f"SELECT entity_id, first_release_date FROM release_group_facts "
            f"WHERE first_release_date IS NOT NULL AND first_release_date != '' AND entity_id IN ({marks})",
            chunk,
        ):
            rg_first_dates[row["entity_id"]] = row["first_release_date"]

    candidate_releases: dict[int, set[int]] = {}
    all_rel_ids: set[int] = set()
    folded = folded_editions or {}
    for eid in ids:
        rels: set[int] = {eid}
        gid = rg_of.get(eid)
        if gid is not None:
            rels.update(rg_members.get(gid, ()))
        for mid in folded.get(eid, ()):
            rels.add(mid)
        candidate_releases[eid] = rels
        all_rel_ids.update(rels)

    rel_dates: dict[int, str] = {}
    for chunk in _chunks(sorted(all_rel_ids)):
        marks = ",".join("?" * len(chunk))
        for row in db.execute(
            f"SELECT entity_id, MIN(date) FROM release_facts "
            f"WHERE date IS NOT NULL AND date != '' AND entity_id IN ({marks}) GROUP BY entity_id",
            chunk,
        ):
            rel_dates[row[0]] = row[1]

    out: dict[int, str | None] = {}
    for eid in ids:
        dates: list[str] = []
        gid = rg_of.get(eid)
        if gid is not None and gid in rg_first_dates:
            dates.append(rg_first_dates[gid])
        for rid in candidate_releases[eid]:
            if rid in rel_dates:
                dates.append(rel_dates[rid])
        out[eid] = min(dates) if dates else None
    return out


def album_recorded_dates(
    db: sqlite3.Connection,
    album_roots: Mapping[int, Iterable[int]],
    *,
    generation: int,
) -> dict[int, str | None]:
    """Earliest stated MusicBrainz recording date (``edges.valid_from``) per album.

    Reads credit-grade recording/performance edges for each album's canonical track roots.
    Returns ``None`` when no track carries a stated ``valid_from`` date.
    """
    if not album_roots:
        return {}
    all_roots = sorted({rid for roots in album_roots.values() for rid in roots})
    if not all_roots:
        return {aid: None for aid in album_roots}

    root_recs: dict[int, set[int]] = {rid: set() for rid in all_roots}
    all_recs: set[int] = set()
    for chunk in _chunks(all_roots):
        marks = ",".join("?" * len(chunk))
        for row in db.execute(
            f"SELECT e.from_id AS rec_id, e.to_id AS root_id FROM edges e "
            f"JOIN entities t ON t.id = e.from_id "
            f"WHERE e.generation = ? AND e.to_id IN ({marks}) AND t.type = 'recording'",
            [generation, *chunk],
        ):
            root_recs[row["root_id"]].add(row["rec_id"])
            all_recs.add(row["rec_id"])
        for row in db.execute(
            f"SELECT e.to_id AS rec_id, e.from_id AS root_id FROM edges e "
            f"JOIN entities t ON t.id = e.to_id "
            f"WHERE e.generation = ? AND e.from_id IN ({marks}) AND t.type = 'recording'",
            [generation, *chunk],
        ):
            root_recs[row["root_id"]].add(row["rec_id"])
            all_recs.add(row["rec_id"])

    rec_dates: dict[int, str] = {}
    rel_marks = ",".join("?" * len(_RECORDING_DATE_RELATIONS))
    for chunk in _chunks(sorted(all_recs)):
        marks = ",".join("?" * len(chunk))
        for col in ("from_id", "to_id"):
            for row in db.execute(
                f"SELECT {col} AS rec_id, MIN(valid_from) AS dt FROM edges "
                f"WHERE generation = ? AND {col} IN ({marks}) "
                f"AND relation IN ({rel_marks}) "
                f"AND evidence_class != 'inferred' "
                f"AND match_quality NOT IN ('fuzzy_unconfirmed', 'unresolved') "
                f"AND valid_from IS NOT NULL AND valid_from != '' "
                f"GROUP BY {col}",
                [generation, *chunk, *_RECORDING_DATE_RELATIONS],
            ):
                prev = rec_dates.get(row["rec_id"])
                if prev is None or row["dt"] < prev:
                    rec_dates[row["rec_id"]] = row["dt"]

    out: dict[int, str | None] = {}
    for aid, roots in album_roots.items():
        dates = [rec_dates[rec] for rid in roots for rec in root_recs.get(rid, ()) if rec in rec_dates]
        out[aid] = min(dates) if dates else None
    return out
