"""Bounded breadth-first exploration of the edge table.

Every call is capped by depth, row count and elapsed time, so a hub entity (a large
label, a session player) cannot turn a page request into an unbounded walk. Each
reachable entity appears once, at its shortest depth, however many cycles or parallel
edges lead to it; the facts behind it (relation, role, source, evidence class, match
quality) are kept on the hop, never merged away. Results are ordered deterministically
and resumed with an opaque cursor, so a client can page through them.

Nothing here writes to the store or calls a provider (docs/plans/ServerV2.md, Phase 4 item 6).
"""
from __future__ import annotations

import base64
import binascii
import sqlite3
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable

from intelligence.graph.album_curation import (
    album_group_key,
    album_type_rank,
    canonical_album_title,
    canonical_credit_editions,
    is_essential,
    release_group_members,
    resolve_release_groups,
)
from intelligence.store.generations import current_generation

DIRECTIONS = ("out", "in", "both")
# Match qualities that leave the other end of an edge uncertain.
_UNCERTAIN_MATCHES = ("fuzzy_unconfirmed", "unresolved")
_ALBUM_TYPES = frozenset(("release", "release_group"))
_PEOPLE = frozenset(("artist", "person", "group"))
# Explicit relationships can be well sourced without being contributions to a record.
_CONTEXT = frozenset({
    "married", "parent", "sibling", "family", "relationship", "romantic relationship",
    "named after artist", "named after", "tribute", "dedication", "dedicated to",
    "member of band", "subgroup", "is person", "collaboration", "personal relationship",
    "recording contract", "personal publisher", "label founder", "artist rename",
    "influenced by", "inspiration", "teacher", "student", "tribute to",
    "creative position at", "business association", "label ownership", "legal representation",
})
_TRACK_TYPES = frozenset(("recording", "work"))


@dataclass(frozen=True)
class Limits:
    max_depth: int = 2
    max_rows: int = 200
    max_seconds: float = 2.0
    page_size: int = 50

    def __post_init__(self):
        if self.max_depth < 1 or self.max_rows < 1 or self.page_size < 1 or self.max_seconds <= 0:
            raise ValueError("limits must be positive")


@dataclass(frozen=True)
class Evidence:
    edge_id: int
    relation: str
    role: str | None
    direction: str  # "out": the edge leaves the parent entity; "in": it arrives at it
    evidence_class: str
    match_quality: str
    source: str
    source_url: str | None
    valid_from: str | None
    valid_to: str | None
    contextual: bool = False  # Only album-focused walks distinguish social links from contributions.


@dataclass(frozen=True)
class Hop:
    entity_id: int
    depth: int
    via_entity_id: int  # the entity one step closer to the start
    evidence: tuple[Evidence, ...]  # every edge between via_entity_id and entity_id

    @property
    def credit(self) -> bool:
        """True only if some edge here may be shown as a credit (see :func:`is_credit`)."""
        return any(is_credit(e) for e in self.evidence)


@dataclass(frozen=True)
class Page:
    hops: tuple[Hop, ...]
    next_cursor: str | None
    # Why the walk stopped early: "rows", "time", or None when it ran out of graph or depth.
    truncated: str | None
    # Walk order of the nodes loaded so far: the start, then every hop up to the end of this page.
    # ``loaded[page_offset:]`` are this page's hops. Used to find edges among loaded nodes.
    loaded: tuple[int, ...] = ()
    page_offset: int = 0
    # Canonical album entity_id -> tuple of folded edition release entity_ids (including member_of releases).
    folded_editions: dict[int, tuple[int, ...]] = field(default_factory=dict)
    # Canonical album entity_id -> earliest canonical release entity_ids used for track credit attribution.
    credit_editions: dict[int, tuple[int, ...]] = field(default_factory=dict)


def is_credit(evidence: Evidence) -> bool:
    """An inferred edge, or one whose other end is not firmly matched, is never a credit."""
    return (evidence.evidence_class != "inferred" and evidence.match_quality not in _UNCERTAIN_MATCHES
            and not evidence.contextual)


def explore(
    db: sqlite3.Connection,
    start_id: int,
    *,
    relations: Iterable[str] | None = None,
    direction: str = "both",
    credits_only: bool = False,
    collapse_tracks: bool = False,
    generation: int | None = None,
    limits: Limits = Limits(),
    cursor: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    album_popularity: Mapping[str, tuple[int, int]] | None = None,
    initial_albums: int = 8,
) -> Page:
    """Entities within ``limits.max_depth`` steps of ``start_id``, nearest first.

    ``credits_only`` drops every edge that :func:`is_credit` refuses, before the walk,
    so an uncertain edge cannot even act as a bridge to a credited neighbour.
    When ``collapse_tracks`` is true, albums (``release`` / ``release_group``) inherit
    credits from their ``recording`` and ``work`` children at the same depth without
    emitting individual track nodes.
    Edges are read for ``generation`` (default: the current one).
    """
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    after = _decode_cursor(cursor)
    gen = generation if generation is not None else current_generation(db)
    wanted = frozenset(relations) if relations is not None else None
    deadline = clock() + limits.max_seconds

    seen = {start_id}
    frontier = [start_id]
    ordered: list[Hop] = []
    truncated: str | None = None
    entity_types: dict[int, str] = {}

    folded_editions: dict[int, tuple[int, ...]] = {}
    credit_editions: dict[int, tuple[int, ...]] = {}
    artist_walk = collapse_tracks and _entity_type(db, start_id, entity_types) in _PEOPLE

    def neighbours(parent, member_ids=()):
        album = collapse_tracks and _entity_type(db, parent, entity_types) in _ALBUM_TYPES
        tracks = []
        has_album = False
        for i, (other, ev) in enumerate(_edges_at(db, parent, direction, wanted, gen, credits_only, musical=collapse_tracks)):
            if collapse_tracks:
                if i and i % 64 == 0 and clock() > deadline:
                    return
                kind = _entity_type(db, other, entity_types)
                if kind in _TRACK_TYPES:
                    if artist_walk and parent == start_id:
                        tracks.append((other, ev))
                    continue
                has_album |= kind in _ALBUM_TYPES
            yield other, ev
        # Prefer the artist's discography. For a session player with only track
        # credits, use the records carrying those credits as the first step.
        if tracks and not has_album:
            for track, ev in tracks:
                if clock() > deadline:
                    return
                for target, _, _ in _albums_of(db, track, wanted, gen, credits_only, entity_types):
                    yield target, ev
        if album:
            for track, _, _ in _tracks_of(db, parent, wanted, gen, credits_only, entity_types, member_ids=member_ids):
                for other, ev in _edges_at(db, track, direction, wanted, gen, credits_only):
                    # Another edition containing the same track is not a contributor.
                    if _entity_type(db, other, entity_types) not in _TRACK_TYPES | _ALBUM_TYPES:
                        yield other, ev

    page_breaks: list[int] = []
    has_more_batches = False
    if artist_walk:
        ordered, truncated, folded_editions, credit_editions, page_breaks, has_more_batches = _explore_artist(
            db, start_id, gen=gen, limits=limits, direction=direction, wanted=wanted,
            credits_only=credits_only, entity_types=entity_types, neighbours=neighbours,
            clock=clock, deadline=deadline, album_popularity=album_popularity,
            initial_albums=initial_albums, after=after,
        )
    else:
        for depth in range(1, limits.max_depth + 1):
            found: dict[int, tuple[int, list[Evidence]]] = {}
            for parent in frontier:
                if clock() > deadline:
                    truncated = "time"
                    break
                for i, (neighbour, ev) in enumerate(neighbours(parent)):
                    if collapse_tracks and i and i % 64 == 0 and clock() > deadline:
                        truncated = "time"
                        break
                    if neighbour not in seen and found.setdefault(neighbour, (parent, []))[0] == parent:
                        found[neighbour][1].append(ev)
                if collapse_tracks and clock() > deadline:
                    truncated = "time"
                    break
            # Shortest path wins: an entity found at this depth is never revisited deeper.
            level = []
            for entity_id in sorted(found):
                parent, evs = found[entity_id]
                level.append(Hop(entity_id, depth, parent, tuple(sorted(evs, key=lambda e: e.edge_id))))
            room = limits.max_rows - len(ordered)
            if len(level) > room:
                level, truncated = level[:room], truncated or "rows"
            ordered.extend(level)
            seen.update(h.entity_id for h in level)
            frontier = [h.entity_id for h in level]
            if truncated or not frontier:
                break

    start = 0
    if after is not None:
        if artist_walk:
            start = next((i + 1 for i, h in enumerate(ordered) if (h.depth, h.entity_id) == after), len(ordered))
        else:
            start = next((i for i, h in enumerate(ordered) if (h.depth, h.entity_id) > after), len(ordered))
    end = start + limits.page_size
    if artist_walk and page_breaks:
        next_break = next((b for b in page_breaks if start < b < end), None)
        if next_break is not None:
            end = next_break
    page = ordered[start:end]
    more = end < len(ordered) or has_more_batches
    loaded = (start_id, *(h.entity_id for h in ordered[:end]))
    return Page(tuple(page), _encode_cursor(page[-1]) if more and page else None, truncated,
                loaded, 1 + start, folded_editions=folded_editions, credit_editions=credit_editions)


def _album_meta(
    db: sqlite3.Connection,
    entity_ids: Iterable[int],
) -> dict[int, tuple[str, str, str, int, str]]:
    """Batch-read ``(type, mbid, canonical_name, owned, earliest_date)`` for album entities."""
    ids = sorted(set(entity_ids))
    meta: dict[int, tuple[str, str, str, int, str]] = {}
    for at in range(0, len(ids), 500):
        chunk = ids[at:at + 500]
        marks = ",".join("?" * len(chunk))
        rows = db.execute(
            f"SELECT e.id, e.type, e.mbid, e.canonical_name, e.owned, f.date "
            f"FROM entities e LEFT JOIN release_facts f ON f.entity_id = e.id "
            f"WHERE e.id IN ({marks})",
            chunk,
        ).fetchall()
        for row in rows:
            meta[row["id"]] = (
                row["type"] or "",
                (row["mbid"] or "").lower(),
                row["canonical_name"] or "",
                int(row["owned"] or 0),
                row["date"] or "",
            )
    return meta


def _explore_artist(
    db: sqlite3.Connection,
    start_id: int,
    *,
    gen: int,
    limits: Limits,
    direction: str,
    wanted: frozenset[str] | None,
    credits_only: bool,
    entity_types: dict[int, str],
    neighbours: Callable[..., Iterable[tuple[int, Evidence]]],
    clock: Callable[[], float],
    deadline: float,
    album_popularity: Mapping[str, tuple[int, int]] | None,
    initial_albums: int,
    after: tuple[int, int] | None = None,
) -> tuple[list[Hop], str | None, dict[int, tuple[int, ...]], dict[int, tuple[int, ...]], list[int], bool]:
    """Curated artist walk: fold reissues, rank Essentials/studio first, and interleave sidemen."""
    truncated: str | None = None
    seen = {start_id}
    found_d1: dict[int, list[Evidence]] = {}
    for i, (nbr, ev) in enumerate(neighbours(start_id)):
        if i and i % 64 == 0 and clock() > deadline:
            truncated = "time"
            break
        if nbr not in seen:
            found_d1.setdefault(nbr, []).append(ev)

    album_ids = [eid for eid in sorted(found_d1) if _entity_type(db, eid, entity_types) in _ALBUM_TYPES]
    other_ids = [eid for eid in sorted(found_d1) if _entity_type(db, eid, entity_types) not in _ALBUM_TYPES]
    rg_cache: dict[int, int | None] = {}
    release_d1 = [eid for eid in album_ids if entity_types.get(eid) == "release"]
    if release_d1:
        resolve_release_groups(db, release_d1, gen, rg_cache)

    # Read metadata for discovered albums and any linked release groups.
    meta_ids = set(album_ids) | {gid for gid in rg_cache.values() if gid is not None}
    meta = _album_meta(db, meta_ids)

    # Fold editions by release_group (preferred) or canonical title.
    groups: dict[tuple[str, int | str], list[int]] = {}
    for eid in album_ids:
        etype, _, cname, _, _ = meta.get(eid, (entity_types.get(eid, ""), "", "", 0, ""))
        key = album_group_key(db, eid, etype, cname, generation=gen, rg_cache=rg_cache)
        groups.setdefault(key, []).append(eid)

    rg_group_ids = [key[1] for key in groups if key[0] == "rg" and isinstance(key[1], int)]
    rg_members = release_group_members(db, rg_group_ids, gen) if rg_group_ids else {}
    all_member_ids = [mid for mids in rg_members.values() for mid in mids if mid not in meta]
    if all_member_ids:
        meta.update(_album_meta(db, all_member_ids))

    folded_editions: dict[int, tuple[int, ...]] = {}
    credit_editions: dict[int, tuple[int, ...]] = {}
    album_hops: dict[int, Hop] = {}
    for key, members in groups.items():
        if key[0] == "rg" and isinstance(key[1], int) and key[1] in meta:
            rep_id = key[1]
            entity_types[rep_id] = meta[rep_id][0]
            all_releases = set(rg_members.get(rep_id, ())) | {m for m in members if entity_types.get(m) == "release"}
        else:
            def _rep_order(eid: int) -> tuple[str, int, int, int]:
                _, _, cname, owned, date = meta.get(eid, ("", "", "", 0, ""))
                return (date or "9999", len(cname), -owned, eid)
            rep_id = min(members, key=_rep_order)
            all_releases = {m for m in members if entity_types.get(m) == "release"}
        if all_releases:
            folded_editions[rep_id] = tuple(sorted(all_releases))
        evs_by_id: dict[int, Evidence] = {}
        for mid in members:
            for ev in found_d1[mid]:
                evs_by_id.setdefault(ev.edge_id, ev)
        if rep_id in album_hops:
            for ev in album_hops[rep_id].evidence:
                evs_by_id.setdefault(ev.edge_id, ev)
        album_hops[rep_id] = Hop(rep_id, 1, start_id, tuple(sorted(evs_by_id.values(), key=lambda e: e.edge_id)))

    # Mark all folded member releases and canonical reps as seen so depth-2 never re-emits them.
    d1_reserved = set(album_hops) | set(other_ids)
    for mids in folded_editions.values():
        d1_reserved.update(mids)
    d1_reserved.update(album_ids)

    rep_ids = list(album_hops)
    rep_names = {rid: meta.get(rid, ("", "", "", 0, ""))[2] for rid in rep_ids}
    type_ranks = album_type_rank(db, rep_ids, rep_names, generation=gen, rg_cache=rg_cache)

    pop = album_popularity or {}

    def _album_sort_key(rid: int) -> tuple:
        _, mbid, cname, rep_owned, rep_date = meta.get(rid, ("", "", "", 0, ""))
        members = folded_editions.get(rid, ())
        owned = rep_owned or any(meta.get(m, ("", "", "", 0, ""))[3] for m in members)
        dates = [d for d in (rep_date, *(meta.get(m, ("", "", "", 0, ""))[4] for m in members)) if d]
        earliest = min(dates) if dates else "9999"
        trank = type_ranks.get(rid, 0)
        counts = pop.get(mbid) if mbid else None
        if counts is None:
            counts = pop.get(canonical_album_title(cname))
        playcount, listeners = counts if counts is not None else (0, 0)
        essential = is_essential(playcount, listeners)
        return (trank >= 3, not essential, -playcount, trank, -int(bool(owned)), earliest, rid)

    sorted_album_ids = sorted(rep_ids, key=_album_sort_key)
    non_album_hops = [Hop(eid, 1, start_id, tuple(sorted(found_d1[eid], key=lambda e: e.edge_id))) for eid in other_ids]
    non_album_hops.sort(key=lambda h: (entity_types.get(h.entity_id) not in _PEOPLE, h.entity_id))

    ordered: list[Hop] = []
    if limits.max_depth == 1:
        for rid in sorted_album_ids:
            if len(ordered) >= limits.max_rows:
                truncated = truncated or "rows"
                break
            if rid in folded_editions and rid not in credit_editions:
                credit_editions[rid] = canonical_credit_editions(
                    db, rid, folded_editions[rid], meta, generation=gen,
                )
            ordered.append(album_hops[rid])
        for hop in non_album_hops:
            if len(ordered) >= limits.max_rows:
                truncated = truncated or "rows"
                break
            ordered.append(hop)
        return ordered, truncated, folded_editions, credit_editions, [], False

    # Interleaved album-batch ordering so Page 1 shows canonical albums AND their sidemen.
    # Batch size and per-batch sideman cap are independent of ``limits.page_size`` so paging
    # at any size yields the exact same walk order and merged edges as a single page.
    # Depth-2 neighbours are scanned lazily per batch so large discographies never time out
    # scanning hundreds of later albums before emitting Page 1.
    batch_size = max(1, initial_albums)
    per_batch_budget = max(batch_size, 50)
    emitted = set(d1_reserved) | {start_id}
    d2_frontier: list[int] = []
    page_breaks: list[int] = []
    target_end: int | None = limits.page_size if after is None else None
    has_more_batches = False

    def _append_hop(hop: Hop) -> None:
        nonlocal target_end
        ordered.append(hop)
        if target_end is None and after is not None and (hop.depth, hop.entity_id) == after:
            target_end = len(ordered) + limits.page_size

    for at in range(0, len(sorted_album_ids), batch_size):
        room = limits.max_rows - len(ordered)
        if room <= 0:
            truncated = truncated or "rows"
            break
        if ordered:
            page_breaks.append(len(ordered))
        batch = sorted_album_ids[at:at + min(batch_size, room)]
        batch_hops = [album_hops[rid] for rid in batch]
        for hop in batch_hops:
            _append_hop(hop)

        # Lazily resolve canonical credit editions and scan depth-2 neighbours for this batch only.
        batch_d2: dict[int, dict[int, list[Evidence]]] = {}
        for rid in batch:
            if clock() > deadline:
                truncated = "time"
                break
            if rid in folded_editions and rid not in credit_editions:
                credit_editions[rid] = canonical_credit_editions(
                    db, rid, folded_editions[rid], meta, generation=gen,
                )
            nbr_evs: dict[int, list[Evidence]] = {}
            for nbr, ev in neighbours(rid, member_ids=credit_editions.get(rid, ())):
                if nbr == start_id or nbr in d1_reserved:
                    continue
                nbr_evs.setdefault(nbr, []).append(ev)
            batch_d2[rid] = nbr_evs

        # Count how many albums in this batch each unseen depth-2 candidate appears on.
        album_counts: dict[int, int] = {}
        for rid in batch:
            for nid in batch_d2.get(rid, ()):
                if nid not in emitted:
                    album_counts[nid] = album_counts.get(nid, 0) + 1

        # Round-robin across the batch's albums so every album gets its top credited sidemen
        # and ``via_entity_id`` balances across albums instead of one dense album starving others.
        per_album_queues: dict[int, list[int]] = {}
        for rid in batch:
            nbr_map = batch_d2.get(rid, {})
            cands = [nid for nid in nbr_map if nid not in emitted]
            cands.sort(
                key=lambda nid: (
                    _entity_type(db, nid, entity_types) not in _PEOPLE,
                    -album_counts[nid],
                    -len(nbr_map[nid]),
                    nid,
                )
            )
            per_album_queues[rid] = cands

        d2_room = min(
            max(0, per_batch_budget - len(batch_hops)),
            max(0, limits.max_rows - len(ordered)),
        )
        picked: list[tuple[int, int, list[Evidence]]] = []
        picked_ids: set[int] = set()
        positions = {rid: 0 for rid in batch}
        while len(picked) < d2_room:
            progressed = False
            for rid in batch:
                if len(picked) >= d2_room:
                    break
                queue = per_album_queues[rid]
                pos = positions[rid]
                while pos < len(queue) and queue[pos] in picked_ids:
                    pos += 1
                if pos < len(queue):
                    nid = queue[pos]
                    positions[rid] = pos + 1
                    picked_ids.add(nid)
                    picked.append((nid, rid, batch_d2[rid][nid]))
                    progressed = True
                else:
                    positions[rid] = pos
            if not progressed:
                break
        if len(picked) < len(album_counts) and limits.max_rows - len(ordered) <= d2_room:
            truncated = truncated or "rows"
        for nid, parent, evs in picked:
            emitted.add(nid)
            d2_frontier.append(nid)
            _append_hop(Hop(nid, 2, parent, tuple(sorted(evs, key=lambda e: e.edge_id))))

        has_remaining = (
            at + batch_size < len(sorted_album_ids)
            or bool(non_album_hops)
            or (limits.max_depth >= 3 and bool(d2_frontier))
        )
        if len(ordered) >= limits.max_rows:
            if has_remaining:
                truncated = truncated or "rows"
            break
        if target_end is not None and len(ordered) >= target_end:
            if has_remaining:
                has_more_batches = True
            break

    # Append direct non-album depth-1 hops if room remains and we did not stop early for a page.
    if not has_more_batches:
        for hop in non_album_hops:
            if len(ordered) >= limits.max_rows:
                truncated = truncated or "rows"
                break
            _append_hop(hop)

    # Depth 3 expansion if requested and budget remains.
    if not has_more_batches and limits.max_depth >= 3 and d2_frontier and len(ordered) < limits.max_rows and truncated != "time":
        found_d3: dict[int, tuple[int, list[Evidence]]] = {}
        for parent in d2_frontier:
            if clock() > deadline:
                truncated = "time"
                break
            for i, (nbr, ev) in enumerate(neighbours(parent)):
                if i and i % 64 == 0 and clock() > deadline:
                    truncated = "time"
                    break
                if nbr not in emitted and found_d3.setdefault(nbr, (parent, []))[0] == parent:
                    found_d3[nbr][1].append(ev)
            if clock() > deadline:
                truncated = "time"
                break
        level3 = [
            Hop(eid, 3, parent, tuple(sorted(evs, key=lambda e: e.edge_id)))
            for eid, (parent, evs) in sorted(found_d3.items())
        ]
        level3.sort(key=lambda h: (_entity_type(db, h.entity_id, entity_types) not in _PEOPLE, h.entity_id))
        room = limits.max_rows - len(ordered)
        if len(level3) > room:
            level3, truncated = level3[:room], truncated or "rows"
        ordered.extend(level3)

    return ordered, truncated, folded_editions, credit_editions, page_breaks, has_more_batches


def _entity_type(db: sqlite3.Connection, entity_id: int, cache: dict[int, str]) -> str:
    kind = cache.get(entity_id)
    if kind is None:
        row = db.execute("SELECT type FROM entities WHERE id = ?", (entity_id,)).fetchone()
        kind = row["type"] if row is not None else ""
        cache[entity_id] = kind
    return kind


def _edges_at(db, entity_id, direction, wanted, generation, credits_only, *, musical=True):
    queries = []
    if direction in ("out", "both"):
        queries.append(("out", "from_id", "to_id"))
    if direction in ("in", "both"):
        queries.append(("in", "to_id", "from_id"))
    for label, here, there in queries:
        rows = db.execute(
            f"SELECT * FROM edges WHERE {here} = ? AND generation = ? AND {there} != ? ORDER BY id",
            (entity_id, generation, entity_id),
        ).fetchall()
        for row in rows:
            if wanted is not None and row["relation"] not in wanted:
                continue
            ev = Evidence(
                row["id"], row["relation"], row["role"], label, row["evidence_class"],
                row["match_quality"], row["source"], row["source_url"], row["valid_from"], row["valid_to"],
                contextual=musical and row["relation"].casefold().replace("_", " ") in _CONTEXT,
            )
            if credits_only and not is_credit(ev):
                continue
            yield row[there], ev


def _encode_cursor(hop: Hop) -> str:
    return base64.urlsafe_b64encode(f"{hop.depth}:{hop.entity_id}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str | None) -> tuple[int, int] | None:
    if cursor is None:
        return None
    try:
        depth, entity_id = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode().split(":")
        return int(depth), int(entity_id)
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ValueError("invalid cursor") from exc


# ---------------------------------------------------------------- edges among loaded nodes
MAX_GRAPH_EDGES = 1000  # pairs returned for one page; more is reported as partial, never silently cut
SCOPES = ("direct", "recording", "work")


@dataclass(frozen=True)
class PairEvidence:
    evidence: Evidence  # ``direction`` is relative to the pair's ``near_id`` endpoint
    scope: str  # "direct" (between the two endpoints), "recording" or "work" (stated on an album's track)
    track_id: int | None  # the album's recording the credit was stated on, when scope is not "direct"


@dataclass(frozen=True)
class Pair:
    near_id: int  # the endpoint reached first by the walk (the start is first)
    far_id: int
    evidence: tuple[PairEvidence, ...]

    @property
    def credit(self) -> bool:
        return any(is_credit(p.evidence) for p in self.evidence)


@dataclass(frozen=True)
class PairPage:
    pairs: tuple[Pair, ...]
    # None when every hop of the page was checked; "edge_cap" or "time" when the page stopped early.
    truncated: str | None
    checked: int  # hops of the page whose pairs were read
    total: int  # hops on the page


def pairs_for_page(
    db: sqlite3.Connection,
    page: Page,
    *,
    relations: Iterable[str] | None = None,
    direction: str = "both",
    credits_only: bool = False,
    collapse_tracks: bool = False,
    generation: int | None = None,
    limits: Limits = Limits(),
    max_pairs: int = MAX_GRAPH_EDGES,
    clock: Callable[[], float] = time.monotonic,
) -> PairPage:
    """Every supported link between each hop of ``page`` and the nodes loaded before it (start included).

    A pair belongs to the page where its later endpoint arrives in walk order, so pages added together
    equal one single page and a retried page returns the same pairs. Links to nodes the walk has not
    reached yet are never required. The filters are those of :func:`explore`; ``direction`` is read
    relative to the endpoint the walk reached first. With ``collapse_tracks`` an album also pairs with
    whoever is credited on its recordings or their works, keeping the track on the evidence.
    Reads the store only.
    """
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {DIRECTIONS}")
    gen = generation if generation is not None else current_generation(db)
    wanted = frozenset(relations) if relations is not None else None
    rank = {entity_id: i for i, entity_id in enumerate(page.loaded)}
    types: dict[int, str] = {}
    deadline = clock() + limits.max_seconds
    pairs: list[Pair] = []
    truncated: str | None = None
    # Index the loaded albums once. Looking up every recording ever credited
    # to each arriving musician can exhaust the page budget on large stores.
    folded = None
    checked = 0
    for index in range(page.page_offset, len(page.loaded)):
        if clock() > deadline:
            truncated = "time"
            break
        node = page.loaded[index]
        found: dict[int, list[PairEvidence]] = {}
        _direct_pairs(db, node, index, rank, wanted, gen, credits_only, direction, found, collapse_tracks)
        if collapse_tracks:
            if folded is None:
                folded = _folded_pairs(db, page, rank, wanted, gen, credits_only, direction, types,
                                       lambda: clock() > deadline)
                if folded is None:
                    truncated = "time"
                    break
            for other, evidence in folded.get(node, ()):
                found.setdefault(other, []).append(evidence)
        node_pairs = [Pair(page.loaded[min(rank[other], index)], page.loaded[max(rank[other], index)],
                           tuple(sorted(evs, key=_pair_order)))
                      for other, evs in sorted(found.items(), key=lambda kv: rank[kv[0]])]
        room = max_pairs - len(pairs)
        if len(node_pairs) > room:
            pairs.extend(node_pairs[:room])
            truncated = "edge_cap"
            break
        pairs.extend(node_pairs)
        checked += 1
    return PairPage(tuple(pairs), truncated, checked, len(page.loaded) - page.page_offset)


def _flip(label: str) -> str:
    return "in" if label == "out" else "out"


def _direction_ok(direction: str, near_label: str) -> bool:
    return direction in ("both", near_label)


def _pair_order(p: PairEvidence):
    return (SCOPES.index(p.scope), p.track_id or 0, p.evidence.edge_id, p.evidence.direction)


def _direct_pairs(db, node, index, rank, wanted, gen, credits_only, direction, found, collapse_tracks):
    for other, ev in _edges_at(db, node, "both", wanted, gen, credits_only, musical=collapse_tracks):
        if other not in rank or rank[other] >= index:
            continue
        near = _flip(ev.direction)  # ``ev`` is relative to the later endpoint ``node``
        if _direction_ok(direction, near):
            found.setdefault(other, []).append(PairEvidence(_with_direction(ev, near), "direct", None))


def _with_direction(ev: Evidence, direction: str) -> Evidence:
    return replace(ev, direction=direction)


def _folded_pairs(db, page, rank, wanted, gen, credits_only, direction, types, expired):
    """Index track evidence by the later endpoint, regardless of which end arrived first."""
    folded = {}
    for album in page.loaded:
        if _entity_type(db, album, types) not in _ALBUM_TYPES:
            continue
        member_ids = page.credit_editions.get(album, page.folded_editions.get(album, ()))
        for track, scope, recording in _tracks_of(db, album, wanted, gen, credits_only, types, member_ids=member_ids):
            if expired():
                return None
            for other, ev in _edges_at(db, track, "both", wanted, gen, credits_only):
                if other not in rank or _entity_type(db, other, types) in _TRACK_TYPES | _ALBUM_TYPES:
                    continue
                earlier, later = (album, other) if rank[album] < rank[other] else (other, album)
                near = ev.direction if earlier == album else _flip(ev.direction)
                if rank[later] >= page.page_offset and _direction_ok(direction, near):
                    evidence = PairEvidence(_with_direction(ev, near), scope, recording)
                    folded.setdefault(later, []).append((earlier, evidence))
    return folded


def _tracks_of(db, album, wanted, gen, credits_only, types, member_ids=()):
    """(track id, scope, recording id) for the album's recordings and the works they perform.

    Membership links ignore ``direction`` (a recording belongs to its album whichever way it is stored).
    A work is reached only from a recording of this album, never from another recording of the work.
    """
    roots = list(member_ids) if member_ids else [album]
    if _entity_type(db, album, types) == "release_group" and album not in roots:
        roots.insert(0, album)
    queue, seen = deque(), set(roots)
    for root in roots:
        for neighbour, _ in _edges_at(db, root, "both", wanted, gen, credits_only):
            if _entity_type(db, neighbour, types) in _TRACK_TYPES and neighbour not in seen:
                seen.add(neighbour)
                queue.append((neighbour, neighbour))
    while queue:
        track, recording = queue.popleft()
        kind = _entity_type(db, track, types)
        yield track, "recording" if kind == "recording" else "work", recording
        if kind == "recording":
            for neighbour, _ in _edges_at(db, track, "both", wanted, gen, credits_only):
                if _entity_type(db, neighbour, types) == "work" and neighbour not in seen:
                    seen.add(neighbour)
                    queue.append((neighbour, track))


def _albums_of(db, track, wanted, gen, credits_only, types):
    """(album id, scope, recording id) for the albums a credited recording, or work's recording, appears on.

    Mirrors :func:`_tracks_of`: a work reaches an album once, through the first recording that links it.
    """
    if _entity_type(db, track, types) == "recording":
        recordings, scope = [track], "recording"
    else:
        recordings = [n for n, _ in _edges_at(db, track, "both", wanted, gen, credits_only)
                      if _entity_type(db, n, types) == "recording"]
        scope = "work"
    done: set[int] = set()
    for recording in recordings:
        for album, _ in _edges_at(db, recording, "both", wanted, gen, credits_only):
            if _entity_type(db, album, types) in _ALBUM_TYPES and (scope == "recording" or album not in done):
                done.add(album)
                yield album, scope, recording
