"""``KnowledgeReader``: read-only access to entities, relationships and source status.

Everything here is a read of the knowledge store (and the attached state file), so a request
never waits on a provider and never writes. Answers carry their provenance: each relationship
says which source stated it, the evidence class and match quality, and whether it may be shown
as a credit (inferred or unmatched edges never are). Nothing is inferred here.

Honest absence: a profile reports the MusicBrainz slice as ``pending`` when no slice has been
loaded, ``loaded`` when the entity has relationships from it, and ``no_relationships_in_slice``
when the slice is loaded but holds none for this entity. It never presents a missing fact as a
fact about the world.

This is the facade of efficiency.md E5. It reads the store only; the legacy-cache fallback and the
profile tables (``artist_profile``, ``album_profile``) arrive with the route migrations.
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any, Callable, Iterable

from .public import public
from ..graph import Limits, explore, is_credit, pairs_for_page
from ..graph.album_curation import album_recorded_dates, cached_artist_essentials, original_album_dates
from ..graph.traversal import Evidence, Hop, Page, Pair
from ..store import generations
from ..store import repositories as repo

SLICE_SOURCE = "musicbrainz_dump"
SLICE_META_PREFIX = "musicbrainz_slice."
PROFILE_RELATIONSHIPS = 50
ALBUM_TYPES = ("release", "release_group")
_PERSON_TYPES = ("artist", "person", "group")
_REL_APPEARS_ON = "appears_on"
_ARTIST_CREDIT_RELS = ("credited_to", "release_artist")
_PRECISION = {4: "year", 7: "month", 10: "day"}


def _precision(date: str | None) -> str | None:
    """How much of the date MusicBrainz states: year, month or day (null when there is none)."""
    return _PRECISION.get(len(date)) if date else None


def slice_status(db: sqlite3.Connection, now: float | None = None) -> dict[str, Any]:
    """Whether a MusicBrainz slice is loaded, its dump date and age, and its size."""
    meta = {r["key"][len(SLICE_META_PREFIX):]: r["value"] for r in db.execute(
        "SELECT key, value FROM meta WHERE key LIKE ?", (SLICE_META_PREFIX + "%",))}
    edges = db.execute("SELECT COUNT(*) FROM edges WHERE source = ?", (SLICE_SOURCE,)).fetchone()[0]
    loaded_at = float(meta["loaded_at"]) if meta.get("loaded_at") else None
    now = time.time() if now is None else now
    return {
        "loaded": loaded_at is not None,
        "dump_timestamp": meta.get("dump_timestamp"),
        "schema_sequence": int(meta["schema_sequence"]) if meta.get("schema_sequence") else None,
        "loaded_at": loaded_at,
        "age_seconds": max(0.0, now - loaded_at) if loaded_at is not None else None,
        "edges": edges,
        "data_version": generations.data_version(db, "musicbrainz_slice"),
    }


class KnowledgeReader:
    def __init__(self, db: sqlite3.Connection, clock: Callable[[], float] = time.time,
                 cache_get: Callable[..., Any] | None = None):
        self._db, self._clock, self._cache_get = db, clock, cache_get

    # ---------------------------------------------------------------- entities
    def entity(self, type: str | None = None, *, id: int | None = None, mbid: str | None = None,
               navidrome_id: str | None = None) -> dict[str, Any] | None:
        """One entity by store id, or by ``type`` plus ``mbid`` or ``navidrome_id``."""
        if id is not None:
            return repo.get_entity(self._db, id)
        ids = {k: v.lower() if k == "mbid" else v for k, v in (("mbid", mbid), ("navidrome_id", navidrome_id)) if v}
        if not type or not ids:
            raise ValueError("give an id, or a type with an mbid or navidrome_id")
        return repo.find_entity(self._db, type, **ids)

    def find_by_name(self, type: str, name: str) -> list[dict[str, Any]]:
        """Entities of ``type`` with this name; more than one means ambiguous, and callers must say so."""
        return repo.find_entities_by_name(self._db, type, name)

    # ---------------------------------------------------------------- relationships
    def connections(self, entity_id: int, *, credits_only: bool = False, relations: Iterable[str] | None = None,
                    direction: str = "both", limits: Limits = Limits(), cursor: str | None = None,
                    collapse_tracks: bool = False) -> dict[str, Any]:
        """Bounded walk from an entity (see :func:`intelligence.graph.explore`), with names and provenance."""
        return self._walk(entity_id, credits_only=credits_only, relations=relations, direction=direction,
                          limits=limits, cursor=cursor, collapse_tracks=collapse_tracks)[1]

    def _walk(self, entity_id: int, *, credits_only: bool, relations: Iterable[str] | None, direction: str,
              limits: Limits, cursor: str | None, collapse_tracks: bool,
              album_popularity: dict[str, tuple[int, int]] | None = None) -> tuple[Page, dict[str, Any]]:
        page = explore(self._db, entity_id, relations=relations, direction=direction,
                       credits_only=credits_only, limits=limits, cursor=cursor, collapse_tracks=collapse_tracks,
                       album_popularity=album_popularity)
        return page, {
            "hops": [self._hop(h, folded_editions=page.folded_editions) for h in page.hops],
            "next_cursor": page.next_cursor,
            "truncated": page.truncated,
        }

    def connections_page(self, *, id: int | None = None, mbid: str | None = None, navidrome_id: str | None = None,
                         type: str | None = None, credits_only: bool = False, relations: Iterable[str] | None = None,
                         direction: str = "both", limits: Limits = Limits(), cursor: str | None = None,
                         collapse_tracks: bool = False, include_graph: bool = False) -> dict[str, Any] | None:
        """Public bounded walk from one entity; each hop names the entity one step closer by ``via_mbid``.

        None when the start is unknown. A bad cursor or direction raises ``ValueError``. With
        ``include_graph`` the body also carries ``edges``, ``album_dates`` and ``graph_coverage`` for the
        nodes of this page (see :meth:`_graph`); without it the body is exactly the legacy one.
        """
        start = self.entity(type, id=id, mbid=mbid, navidrome_id=navidrome_id)
        if start is None:
            return None
        album_popularity = None
        if collapse_tracks and start.get("type") in ("artist", "person", "group"):
            album_popularity = cached_artist_essentials(self._cache_get, start.get("mbid"))
        page, walk = self._walk(start["id"], credits_only=credits_only, relations=relations, direction=direction,
                                limits=limits, cursor=cursor, collapse_tracks=collapse_tracks,
                                album_popularity=album_popularity)
        mbids = {start["id"]: start.get("mbid")}
        hops = []
        for hop in walk["hops"]:
            via = hop["via_entity_id"]
            if via not in mbids:
                mbids[via] = (repo.get_entity(self._db, via) or {}).get("mbid")
            hops.append({**hop, "via_mbid": mbids[via]})
        start_payload = {k: start.get(k) for k in ("id", "type", "mbid", "canonical_name", "owned")}
        if start.get("type") in ("artist", "person", "group"):
            from .pages import _life_span
            life_span = _life_span(self._db, start["id"])
            if life_span is not None:
                start_payload["life_span"] = life_span
        body = {
            "start": start_payload,
            "hops": hops,
            "next_cursor": walk["next_cursor"],
            "truncated": walk["truncated"],
            "sources": {SLICE_SOURCE: self._coverage_of(hops)},
        }
        if include_graph:
            body.update(self._graph(start, page, hops, cursor is None, credits_only=credits_only,
                                    relations=relations, direction=direction, limits=limits,
                                    collapse_tracks=collapse_tracks))
        return public(body)

    def _graph(self, start: dict[str, Any], page: Page, hops: list[dict[str, Any]], first_page: bool, *,
               credits_only: bool, relations: Iterable[str] | None, direction: str, limits: Limits,
               collapse_tracks: bool) -> dict[str, Any]:
        """``edges``, ``album_dates`` and ``graph_coverage`` for the nodes that arrive on this page.

        A pair is returned with the page where its later endpoint arrives (links to earlier pages
        included), so pages added together equal one single page and a retried page is identical.
        Album dates are returned for the albums that arrive here; the start counts on the first page.
        Reads the store only: no provider call and no per-album request.
        """
        pairs = pairs_for_page(self._db, page, relations=relations, direction=direction, credits_only=credits_only,
                               collapse_tracks=collapse_tracks, limits=limits, clock=self._clock)
        needed = {i for p in pairs.pairs for i in (p.near_id, p.far_id)}
        needed.update(e.track_id for p in pairs.pairs for e in p.evidence if e.track_id is not None)
        known = self._entities_by_id(needed)
        edges = [self._edge(p, known) for p in pairs.pairs]
        arriving = ([start] if first_page else []) + [h["entity"] for h in hops]
        dates, unfinished = self._album_dates(
            [e for e in arriving if e["type"] in ALBUM_TYPES], limits,
            folded_editions=page.folded_editions, credit_editions=page.credit_editions,
        )
        edge_reasons = [pairs.truncated] if pairs.truncated else []
        date_reasons = ["time"] if unfinished else []
        return {
            "edges": edges,
            "album_dates": dates,
            "graph_coverage": {
                "edges": {"complete": not edge_reasons, "reasons": edge_reasons,
                          "checked": pairs.checked, "loaded": pairs.total},
                "dates": {"complete": not date_reasons, "reasons": date_reasons, "albums": len(dates) + unfinished,
                          "dated": sum(1 for d in dates if d["date"]), "unknown": sum(1 for d in dates if not d["date"]),
                          "unfinished": unfinished},
            },
        }

    def _entities_by_id(self, ids: set[int]) -> dict[int, dict[str, Any]]:
        found: dict[int, dict[str, Any]] = {}
        ordered = sorted(ids)
        for at in range(0, len(ordered), 500):
            chunk = ordered[at:at + 500]
            marks = ",".join("?" * len(chunk))
            for row in self._db.execute(
                    f"SELECT id, type, mbid, canonical_name FROM entities WHERE id IN ({marks})", chunk):
                found[row["id"]] = dict(row)
        return found

    @staticmethod
    def _edge(pair: Pair, known: dict[int, dict[str, Any]]) -> dict[str, Any]:
        end = lambda i: {"type": known[i]["type"], "mbid": known[i]["mbid"]}  # noqa: E731
        album_pair = any(known[i]["type"] in ALBUM_TYPES for i in (pair.near_id, pair.far_id))
        evidence: list[dict[str, Any]] = []
        for pe in pair.evidence:
            e = pe.evidence
            track = known.get(pe.track_id) if pe.track_id is not None else None
            row = {"relation": e.relation, "role": e.role,
                   "scope": "album" if pe.scope == "direct" and album_pair else pe.scope,
                   "track": track["canonical_name"] if track else None, "track_mbid": track["mbid"] if track else None,
                   "direction": e.direction, "source": e.source, "source_url": e.source_url,
                   "evidence_class": e.evidence_class, "match_quality": e.match_quality, "credit": is_credit(e),
                   "valid_from": e.valid_from, "valid_to": e.valid_to}
            if row not in evidence:
                evidence.append(row)
        return {"from": end(pair.near_id), "to": end(pair.far_id), "credit": pair.credit, "evidence": evidence}

    def _album_dates(self, albums: list[dict[str, Any]], limits: Limits,
                     folded_editions: dict[int, tuple[int, ...]] | None = None,
                     credit_editions: dict[int, tuple[int, ...]] | None = None) -> tuple[list[dict[str, Any]], int]:
        """Earliest original MusicBrainz date (and stated recording date when available) per album, in batches."""
        deadline, out = self._clock() + limits.max_seconds, []
        folded = folded_editions or {}
        credits_map = credit_editions or {}
        gen = generations.current_generation(self._db)
        rg_cache: dict[int, int | None] = {}
        for at in range(0, len(albums), 100):
            if self._clock() > deadline:
                return out, len(albums) - at
            chunk = albums[at:at + 100]
            chunk_ids = [a["id"] for a in chunk]
            dated = original_album_dates(
                self._db, chunk_ids, generation=gen, rg_cache=rg_cache, folded_editions=folded,
            )
            roots = {a["id"]: credits_map.get(a["id"]) or (a["id"],) for a in chunk}
            recorded = album_recorded_dates(self._db, roots, generation=gen)
            for album in chunk:
                date = dated.get(album["id"])
                entry: dict[str, Any] = {
                    "type": album["type"], "mbid": album["mbid"], "date": date, "precision": _precision(date),
                }
                rec_date = recorded.get(album["id"])
                if rec_date:
                    entry["recorded_date"] = rec_date
                out.append(entry)
        return out, 0

    def _coverage_of(self, hops: list[dict[str, Any]]) -> dict[str, Any]:
        status = slice_status(self._db, self._clock())
        if not status["loaded"]:
            coverage = "pending"
        else:
            from_slice = any(e["source"] == SLICE_SOURCE for h in hops for e in h["evidence"])
            coverage = "loaded" if from_slice else "no_relationships_in_slice"
        return {"coverage": coverage, "dump_timestamp": status["dump_timestamp"]}

    def profile(self, type: str, *, id: int | None = None, mbid: str | None = None,
                navidrome_id: str | None = None, limit: int = PROFILE_RELATIONSHIPS) -> dict[str, Any] | None:
        """An entity with aliases, its direct relationships and where its facts come from."""
        entity = self.entity(type, id=id, mbid=mbid, navidrome_id=navidrome_id)
        if entity is None:
            return None
        walk = self.connections(entity["id"], limits=Limits(max_depth=1, max_rows=limit, page_size=limit))
        status = slice_status(self._db, self._clock())
        from_slice = sum(1 for h in walk["hops"] for e in h["evidence"] if e["source"] == SLICE_SOURCE)
        if not status["loaded"]:
            coverage = "pending"
        else:
            coverage = "loaded" if from_slice else "no_relationships_in_slice"
        return {
            "entity": entity,
            "aliases": [{"alias": a, "kind": k} for a, k in repo.aliases(self._db, entity["id"])],
            "relationships": walk["hops"],
            "relationships_truncated": walk["truncated"] or (walk["next_cursor"] is not None),
            "sources": {SLICE_SOURCE: {"coverage": coverage, "dump_timestamp": status["dump_timestamp"]}},
        }

    def slice_status(self) -> dict[str, Any]:
        return slice_status(self._db, self._clock())

    def album_dossier(self, *, id: int | None = None, mbid: str | None = None, navidrome_id: str | None = None,
                      type: str = "release", limit: int = 100) -> dict[str, Any] | None:
        """Release family, credits and labels for a release (or release group); None when unknown."""
        from .dossier import album_dossier
        entity = self.entity(type, id=id, mbid=mbid, navidrome_id=navidrome_id)
        return None if entity is None else public(album_dossier(self, entity, limit=limit))

    def person_page(self, *, id: int | None = None, mbid: str | None = None, navidrome_id: str | None = None,
                    type: str = "artist", limit: int = 200) -> dict[str, Any] | None:
        """Credits of an artist, person or group split into in-library and not; None when unknown."""
        from .pages import person_page
        entity = self.entity(type, id=id, mbid=mbid, navidrome_id=navidrome_id)
        return None if entity is None else public(person_page(self, entity, limit=limit))

    def label_page(self, *, id: int | None = None, mbid: str | None = None, limit: int = 200) -> dict[str, Any] | None:
        """Related labels, owned catalogue and the rest of the slice for a label; None when unknown."""
        from .pages import label_page
        entity = self.entity("label", id=id, mbid=mbid)
        return None if entity is None else public(label_page(self, entity, limit=limit))

    def work_page(self, *, id: int | None = None, mbid: str | None = None, limit: int = 200,
                  generation: int | None = None) -> dict[str, Any] | None:
        """One composition with its recordings, writers and related works; None when unknown."""
        from .works import work_page
        entity = self.entity("work", id=id, mbid=mbid)
        return None if entity is None else public(work_page(self, entity, limit=limit, generation=generation))

    def place_page(self, *, id: int | None = None, mbid: str | None = None, limit: int = 200) -> dict[str, Any] | None:
        """A place with its stated area chain, recordings, people and events; None when unknown."""
        from .context_pages import place_page
        entity = self.entity("place", id=id, mbid=mbid)
        return None if entity is None else public(place_page(self, entity, limit=limit))

    def atlas_page(self, *, limit: int = 500) -> dict[str, Any]:
        """Places with stated coordinates and their recording counts, for the atlas map."""
        from .atlas import atlas_page
        return public(atlas_page(self, limit=limit))

    def timeline_page(self, *, id: int | None = None, mbid: str | None = None, navidrome_id: str | None = None,
                      type: str = "artist", limit: int = 200) -> dict[str, Any] | None:
        """Dated albums and events of an artist, person or group, undated ones last; None when unknown."""
        from .timeline import timeline_page
        entity = self.entity(type, id=id, mbid=mbid, navidrome_id=navidrome_id)
        return None if entity is None else public(timeline_page(self, entity, limit=limit))

    def event_page(self, *, id: int | None = None, mbid: str | None = None, limit: int = 200) -> dict[str, Any] | None:
        """An event with its stated places and area, people and recordings; None when unknown."""
        from .context_pages import event_page
        entity = self.entity("event", id=id, mbid=mbid)
        return None if entity is None else public(event_page(self, entity, limit=limit))

    def works_of_recording(self, *, id: int | None = None, mbid: str | None = None,
                           navidrome_id: str | None = None, limit: int = 50) -> dict[str, Any] | None:
        """The works a recording is a performance of, with counts of other recordings; None when unknown."""
        from .works import works_of_recording
        entity = self.entity("recording", id=id, mbid=mbid, navidrome_id=navidrome_id)
        return None if entity is None else public(works_of_recording(self, entity, limit=limit))

    def song_facts(self, *, mbid: str | None = None, navidrome_id: str | None = None, album_mbid: str | None = None,
                   album_type: str = "release", artist_mbid: str | None = None, artist_type: str = "artist",
                   limit: int = 200) -> dict[str, Any] | None:
        """One-line facts about a recording, its album and its artist; None when the recording is unknown.

        An album or artist the store does not know is left out rather than failing the call. When
        ``album_mbid`` or ``artist_mbid`` is omitted, the recording's linked release and credited artist
        from the store are used when present."""
        from .song_facts import song_facts_page
        recording = self.entity("recording", mbid=mbid, navidrome_id=navidrome_id)
        if recording is None:
            return None
        album = self.entity(album_type, mbid=album_mbid) if album_mbid else self._recording_album(recording["id"])
        if artist_mbid:
            artist = self.entity(artist_type, mbid=artist_mbid)
        else:
            artist = self._recording_artist(recording["id"], album["id"] if album is not None else None)
        return public(song_facts_page(self, recording, album=album, artist=artist, limit=limit))

    def _recording_album(self, recording_id: int) -> dict[str, Any] | None:
        releases = [
            entity
            for edge in repo.edges_from(self._db, recording_id, _REL_APPEARS_ON)
            if (entity := repo.get_entity(self._db, edge["to_id"])) is not None and entity["type"] in ALBUM_TYPES
        ]
        return min(releases, key=lambda e: (not e.get("owned"), e["id"])) if releases else None

    def _recording_artist(self, recording_id: int, album_id: int | None) -> dict[str, Any] | None:
        for source_id in (album_id, recording_id):
            if source_id is None:
                continue
            for rel in _ARTIST_CREDIT_RELS:
                artists = [
                    entity
                    for edge in repo.edges_from(self._db, source_id, rel)
                    if (entity := repo.get_entity(self._db, edge["to_id"])) is not None and entity["type"] in _PERSON_TYPES
                ]
                if artists:
                    return min(artists, key=lambda e: (not e.get("owned"), e["id"]))
        return None

    # ---------------------------------------------------------------- helpers
    def _hop(self, hop: Hop, *, folded_editions: dict[int, tuple[int, ...]] | None = None) -> dict[str, Any]:
        other = repo.get_entity(self._db, hop.entity_id) or {}
        entity = {k: other.get(k) for k in ("id", "type", "mbid", "canonical_name", "owned")}
        if folded_editions and entity.get("type") in ALBUM_TYPES and not entity.get("owned"):
            members = folded_editions.get(hop.entity_id, ())
            if members:
                marks = ",".join("?" * len(members))
                row = self._db.execute(
                    f"SELECT 1 FROM entities WHERE id IN ({marks}) AND owned = 1 LIMIT 1",
                    members,
                ).fetchone()
                if row is not None:
                    entity["owned"] = 1
        return {
            "entity": entity,
            "depth": hop.depth,
            "via_entity_id": hop.via_entity_id,
            "credit": hop.credit,
            "evidence": [self._evidence(e) for e in hop.evidence],
        }

    @staticmethod
    def _evidence(e: Evidence) -> dict[str, Any]:
        return {
            "relation": e.relation, "role": e.role, "direction": e.direction,
            "evidence_class": e.evidence_class, "match_quality": e.match_quality,
            "source": e.source, "source_url": e.source_url,
            "valid_from": e.valid_from, "valid_to": e.valid_to,
        }
