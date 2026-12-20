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
from dataclasses import dataclass, replace
from typing import Callable, Iterable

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

    split = 0
    deferred: list[Hop] = []
    artist_walk = collapse_tracks and _entity_type(db, start_id, entity_types) in _PEOPLE

    def neighbours(parent):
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
            for track, _, _ in _tracks_of(db, parent, wanted, gen, credits_only, entity_types):
                for other, ev in _edges_at(db, track, direction, wanted, gen, credits_only):
                    # Another edition containing the same track is not a contributor.
                    if _entity_type(db, other, entity_types) not in _TRACK_TYPES | _ALBUM_TYPES:
                        yield other, ev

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
        if artist_walk:
            # Visit albums before incidental links, then their people before
            # other neighbours. Keep the id tie-break and reserve expansion room.
            preferred = _ALBUM_TYPES if depth == 1 else _PEOPLE
            level.sort(key=lambda h: entity_types[h.entity_id] not in preferred)
            if depth == 1 and limits.max_depth > 1 and len(level) > max(1, room // 2):
                seen.update(found)
                split = max(1, room // 2)
                level, deferred = level[:split], level[split:]
        if len(level) > room:
            level, truncated = level[:room], truncated or "rows"
        ordered.extend(level)
        seen.update(h.entity_id for h in level)
        frontier = [h.entity_id for h in level]
        if truncated or not frontier:
            break

    if deferred:
        # If the expansion did not use its allowance, return more direct links.
        extra = deferred[:limits.max_rows - len(ordered)]
        ordered[split:split] = extra
        if not truncated:
            truncated = "rows"
    start = 0
    if after is not None:
        if artist_walk:
            start = next((i + 1 for i, h in enumerate(ordered) if (h.depth, h.entity_id) == after), len(ordered))
        else:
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
        for track, scope, recording in _tracks_of(db, album, wanted, gen, credits_only, types):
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


def _tracks_of(db, album, wanted, gen, credits_only, types):
    """(track id, scope, recording id) for the album's recordings and the works they perform.

    Membership links ignore ``direction`` (a recording belongs to its album whichever way it is stored).
    A work is reached only from a recording of this album, never from another recording of the work.
    """
    queue, seen = deque(), {album}
    for neighbour, _ in _edges_at(db, album, "both", wanted, gen, credits_only):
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
