"""Missing Roots insight: unowned artists who influenced multiple owned artists.

Read-only against the knowledge store (credit-grade ``influenced by`` edges in
the current generation). Never writes to the store or calls a provider.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable

from ..knowledge.influences import RELATION
from ..store.generations import current_generation

CARD_KIND = "missing_roots"
_CREDIT_GRADE = "e.evidence_class != 'inferred' AND e.match_quality NOT IN ('fuzzy_unconfirmed', 'unresolved')"


@dataclass(frozen=True)
class MissingRootsConfig:
    min_influenced_owned: int = 2
    limit: int = 20

    def __post_init__(self):
        if self.min_influenced_owned < 1 or self.limit < 1:
            raise ValueError("config bounds must be positive")


@dataclass(frozen=True)
class MissingRoot:
    entity_id: int
    mbid: str | None
    name: str
    influenced_owned: tuple[dict[str, Any], ...]

    @property
    def key(self) -> str:
        return f"{CARD_KIND}:{self.mbid or self.entity_id}"

    @property
    def count(self) -> int:
        return len(self.influenced_owned)

    @property
    def summary(self) -> str:
        noun = "artist" if self.count == 1 else "artists"
        return f"Influenced {self.count} {noun} in your library"

    def to_card(self) -> dict[str, Any]:
        return {
            "kind": CARD_KIND,
            "key": self.key,
            "entity_id": self.entity_id,
            "mbid": self.mbid,
            "name": self.name,
            "count": self.count,
            "summary": self.summary,
            "influenced_owned": list(self.influenced_owned),
            "reasons": [{
                "kind": "influenced_owned_artists",
                "evidence": {
                    "source": "wikidata",
                    "count": self.count,
                    "artists": [item["name"] for item in self.influenced_owned],
                },
            }],
        }


def find_missing_roots(
    db: sqlite3.Connection,
    *,
    config: MissingRootsConfig = MissingRootsConfig(),
    dismissed: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Return Missing Root insight cards ranked by count of owned artists influenced."""
    suppressed = set(dismissed)
    gen = current_generation(db)
    rows = db.execute(
        f"""
        SELECT t.id AS root_id, t.mbid AS root_mbid, t.canonical_name AS root_name,
               f.id AS owned_id, f.mbid AS owned_mbid, f.canonical_name AS owned_name,
               e.source_url
        FROM edges e
        JOIN entities f ON f.id = e.from_id AND f.owned = 1 AND f.type IN ('artist', 'person', 'group')
        JOIN entities t ON t.id = e.to_id AND t.owned = 0 AND t.type IN ('artist', 'person', 'group')
        WHERE e.relation = ? AND e.generation = ? AND {_CREDIT_GRADE} AND f.id != t.id
        ORDER BY t.id ASC, f.canonical_name COLLATE NOCASE ASC, f.id ASC
        """,
        (RELATION, gen),
    ).fetchall()

    grouped: dict[int, tuple[str | None, str, list[dict[str, Any]]]] = {}
    seen_pairs: set[tuple[int, int]] = set()
    for row in rows:
        pair = (row["root_id"], row["owned_id"])
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        entry = grouped.get(row["root_id"])
        if entry is None:
            entry = (row["root_mbid"], row["root_name"], [])
            grouped[row["root_id"]] = entry
        entry[2].append({
            "id": row["owned_id"],
            "mbid": row["owned_mbid"],
            "name": row["owned_name"],
            "source_url": row["source_url"],
        })

    roots: list[MissingRoot] = []
    for root_id, (root_mbid, root_name, owned_list) in grouped.items():
        if len(owned_list) < config.min_influenced_owned:
            continue
        candidate = MissingRoot(
            entity_id=root_id,
            mbid=root_mbid,
            name=root_name,
            influenced_owned=tuple(owned_list),
        )
        if candidate.key in suppressed:
            continue
        roots.append(candidate)

    roots.sort(key=lambda r: (-r.count, r.name.casefold(), r.entity_id))
    return [root.to_card() for root in roots[: config.limit]]
