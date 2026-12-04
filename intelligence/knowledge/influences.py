"""Read Wikidata ``influenced by`` edges from the knowledge store.

Pure read-only queries against the ``edges`` and ``entities`` tables (credit-grade
edges only, current generation). Never writes to the store or calls a provider.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ..store import open_readonly
from ..store import repositories as repo
from ..store.generations import current_generation

RELATION = "influenced by"
ARTIST_TYPES = ("artist", "person", "group")
_CREDIT_GRADE = "e.evidence_class != 'inferred' AND e.match_quality NOT IN ('fuzzy_unconfirmed', 'unresolved')"


def _find_artist(db: sqlite3.Connection, mbid: str) -> dict[str, Any] | None:
    needle = str(mbid or "").strip().lower()
    if not needle:
        return None
    for entity_type in ARTIST_TYPES:
        entity = repo.find_entity(db, entity_type, mbid=needle)
        if entity is not None:
            return entity
    return None


def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "mbid": row["mbid"],
        "name": row["canonical_name"],
        "owned": bool(row["owned"]),
        "source": row["source"],
        "source_url": row["source_url"],
    }


def artist_influences(db: sqlite3.Connection, mbid: str) -> dict[str, list[dict[str, Any]]] | None:
    """Return ``{"influenced_by": [...], "influenced": [...]}`` for the artist with ``mbid``, or None if unknown."""
    entity = _find_artist(db, mbid)
    if entity is None:
        return None
    gen = current_generation(db)
    out_rows = db.execute(
        f"""
        SELECT t.id, t.mbid, t.canonical_name, t.owned, e.source, e.source_url
        FROM edges e
        JOIN entities t ON t.id = e.to_id
        WHERE e.from_id = ? AND e.relation = ? AND e.generation = ? AND {_CREDIT_GRADE}
          AND t.type IN ('artist', 'person', 'group') AND t.id != ?
        ORDER BY t.owned DESC, t.canonical_name COLLATE NOCASE ASC, t.id ASC
        """,
        (entity["id"], RELATION, gen, entity["id"]),
    ).fetchall()
    in_rows = db.execute(
        f"""
        SELECT f.id, f.mbid, f.canonical_name, f.owned, e.source, e.source_url
        FROM edges e
        JOIN entities f ON f.id = e.from_id
        WHERE e.to_id = ? AND e.relation = ? AND e.generation = ? AND {_CREDIT_GRADE}
          AND f.type IN ('artist', 'person', 'group') AND f.id != ?
        ORDER BY f.owned DESC, f.canonical_name COLLATE NOCASE ASC, f.id ASC
        """,
        (entity["id"], RELATION, gen, entity["id"]),
    ).fetchall()
    return {
        "influenced_by": [_row_to_item(r) for r in out_rows],
        "influenced": [_row_to_item(r) for r in in_rows],
    }


def read_artist_influences(store_path: Path, mbid: str) -> dict[str, list[dict[str, Any]]] | None:
    """Safe read-only wrapper around :func:`artist_influences`; returns None when unknown or unreadable."""
    try:
        db = open_readonly(store_path)
        try:
            return artist_influences(db, mbid)
        finally:
            db.close()
    except Exception:
        return None


def find_influence_link(db: sqlite3.Connection, mbid: str) -> dict[str, Any] | None:
    """Return a 1-hop influence link between ``mbid`` and owned artists, or None."""
    data = artist_influences(db, mbid)
    if not data:
        return None
    owned_influences = [item for item in data["influenced_by"] if item["owned"]]
    if owned_influences:
        return {
            "direction": "influenced_by",
            "artists": [item["name"] for item in owned_influences],
            "source": owned_influences[0]["source"],
            "source_url": owned_influences[0]["source_url"],
        }
    owned_descendants = [item for item in data["influenced"] if item["owned"]]
    if owned_descendants:
        return {
            "direction": "influenced",
            "artists": [item["name"] for item in owned_descendants],
            "source": owned_descendants[0]["source"],
            "source_url": owned_descendants[0]["source_url"],
        }
    return None


def lineage_artist_records(db: sqlite3.Connection, seed_mbid: str) -> list[dict[str, Any]]:
    """Direct influences and influenced artists formatted as ``radio_artists`` records (owned first)."""
    data = artist_influences(db, seed_mbid)
    if not data:
        return []
    records: list[dict[str, Any]] = []
    seen: set[int] = set()
    for relation_key in ("influenced_by", "influenced"):
        for item in data[relation_key]:
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            records.append({
                "mbid": item["mbid"],
                "name": item["name"],
                "relation": relation_key,
            })
    return records


def read_lineage_records(store_path: Path, seed_mbid: str) -> list[dict[str, Any]]:
    """Safe read-only wrapper around :func:`lineage_artist_records`; returns ``[]`` when unreadable."""
    try:
        db = open_readonly(store_path)
        try:
            return lineage_artist_records(db, seed_mbid)
        finally:
            db.close()
    except Exception:
        return []
