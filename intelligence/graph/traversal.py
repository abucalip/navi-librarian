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
from dataclasses import dataclass
from typing import Callable, Iterable

from intelligence.store.generations import current_generation

DIRECTIONS = ("out", "in", "both")
# Match qualities that leave the other end of an edge uncertain.
_UNCERTAIN_MATCHES = ("fuzzy_unconfirmed", "unresolved")
_ALBUM_TYPES = frozenset(("release", "release_group"))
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


def is_credit(evidence: Evidence) -> bool:
    """An inferred edge, or one whose other end is not firmly matched, is never a credit."""
    return evidence.evidence_class != "inferred" and evidence.match_quality not in _UNCERTAIN_MATCHES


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

    for depth in range(1, limits.max_depth + 1):
        found: dict[int, tuple[int, list[Evidence]]] = {}
        for parent in frontier:
            if clock() > deadline:
                truncated = "time"
                break
            collapse_here = collapse_tracks and _entity_type(db, parent, entity_types) in _ALBUM_TYPES
            track_queue: list[int] = []
            for neighbour, ev in _edges_at(db, parent, direction, wanted, gen, credits_only):
                if collapse_here and _entity_type(db, neighbour, entity_types) in _TRACK_TYPES:
                    if neighbour not in seen:
                        seen.add(neighbour)
                        track_queue.append(neighbour)
                    continue
                # Evidence stays with the first parent to reach an entity, so a hop's
                # edges all lie between the same two entities.
                if neighbour not in seen and found.setdefault(neighbour, (parent, []))[0] == parent:
                    found[neighbour][1].append(ev)
            while track_queue:
                if clock() > deadline:
                    truncated = "time"
                    break
                track_id = track_queue.pop(0)
                track_kind = _entity_type(db, track_id, entity_types)
                for neighbour, ev in _edges_at(db, track_id, direction, wanted, gen, credits_only):
                    neighbour_kind = _entity_type(db, neighbour, entity_types)
                    if neighbour_kind in _TRACK_TYPES:
                        # Only descend from an album's recording into its work; never hop from a
                        # work back into other recordings of the same composition (or across recordings).
                        if track_kind == "recording" and neighbour_kind == "work" and neighbour not in seen:
                            seen.add(neighbour)
                            track_queue.append(neighbour)
                        continue
                    if neighbour not in seen and found.setdefault(neighbour, (parent, []))[0] == parent:
                        found[neighbour][1].append(ev)
            if truncated == "time":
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
        start = next((i for i, h in enumerate(ordered) if (h.depth, h.entity_id) > after), len(ordered))
    page = ordered[start:start + limits.page_size]
    more = start + limits.page_size < len(ordered)
    loaded = (start_id, *(h.entity_id for h in ordered[:start + len(page)]))
    return Page(tuple(page), _encode_cursor(page[-1]) if more and page else None, truncated,
                loaded, 1 + start)


def _entity_type(db: sqlite3.Connection, entity_id: int, cache: dict[int, str]) -> str:
    kind = cache.get(entity_id)
    if kind is None:
        row = db.execute("SELECT type FROM entities WHERE id = ?", (entity_id,)).fetchone()
        kind = row["type"] if row is not None else ""
        cache[entity_id] = kind
    return kind


def _edges_at(db, entity_id, direction, wanted, generation, credits_only):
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
    checked = 0
    for index in range(page.page_offset, len(page.loaded)):
        if clock() > deadline:
            truncated = "time"
            break
        node = page.loaded[index]
        found: dict[int, list[PairEvidence]] = {}
        _direct_pairs(db, node, index, rank, wanted, gen, credits_only, direction, found)
        if collapse_tracks:
            _folded_pairs(db, node, index, rank, wanted, gen, credits_only, direction, types, found)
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
    return direction == "both" or direction == near_label


def _pair_order(p: PairEvidence):
    return (SCOPES.index(p.scope), p.track_id or 0, p.evidence.edge_id, p.evidence.direction)


def _direct_pairs(db, node, index, rank, wanted, gen, credits_only, direction, found):
    for other, ev in _edges_at(db, node, "both", wanted, gen, credits_only):
        if other not in rank or rank[other] >= index:
            continue
        near = _flip(ev.direction)  # ``ev`` is relative to the later endpoint ``node``
        if _direction_ok(direction, near):
            found.setdefault(other, []).append(PairEvidence(_with_direction(ev, near), "direct", None))


def _with_direction(ev: Evidence, direction: str) -> Evidence:
    return Evidence(ev.edge_id, ev.relation, ev.role, direction, ev.evidence_class, ev.match_quality,
                    ev.source, ev.source_url, ev.valid_from, ev.valid_to)


def _folded_pairs(db, node, index, rank, wanted, gen, credits_only, direction, types, found):
    """Credits stated on an album's tracks, as the walk folds them onto the album."""
    kind = _entity_type(db, node, types)
    if kind in _ALBUM_TYPES:
        # The album is the later endpoint; a credit's label is read from the track, which stands for the album.
        for track, scope, recording in _tracks_of(db, node, wanted, gen, credits_only, types):
            for other, ev in _edges_at(db, track, "both", wanted, gen, credits_only):
                if _entity_type(db, other, types) in _TRACK_TYPES or other not in rank or rank[other] >= index:
                    continue
                near = _flip(ev.direction)
                if _direction_ok(direction, near):
                    found.setdefault(other, []).append(PairEvidence(_with_direction(ev, near), scope, recording))
        return
    if kind in _TRACK_TYPES:
        return
    # The node is the later endpoint and not an album: earlier albums whose tracks it is credited on.
    for track, ev in _edges_at(db, node, "both", wanted, gen, credits_only):
        if _entity_type(db, track, types) not in _TRACK_TYPES:
            continue
        near = _flip(ev.direction)  # the album, reached first, is the near endpoint
        if not _direction_ok(direction, near):
            continue
        for album, scope, recording in _albums_of(db, track, wanted, gen, credits_only, types):
            if album in rank and rank[album] < index:
                found.setdefault(album, []).append(PairEvidence(_with_direction(ev, near), scope, recording))


def _tracks_of(db, album, wanted, gen, credits_only, types):
    """(track id, scope, recording id) for the album's recordings and the works they perform.

    Membership links ignore ``direction`` (a recording belongs to its album whichever way it is stored).
    A work is reached only from a recording of this album, never from another recording of the work.
    """
    out, queue, seen = [], [], {album}
    for neighbour, _ in _edges_at(db, album, "both", wanted, gen, credits_only):
        if _entity_type(db, neighbour, types) in _TRACK_TYPES and neighbour not in seen:
            seen.add(neighbour)
            queue.append((neighbour, neighbour))
    while queue:
        track, recording = queue.pop(0)
        kind = _entity_type(db, track, types)
        out.append((track, "recording" if kind == "recording" else "work", recording))
        if kind == "recording":
            for neighbour, _ in _edges_at(db, track, "both", wanted, gen, credits_only):
                if _entity_type(db, neighbour, types) == "work" and neighbour not in seen:
                    seen.add(neighbour)
                    queue.append((neighbour, track))
    return out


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
