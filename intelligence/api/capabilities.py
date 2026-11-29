"""``/api/capabilities`` body: which intelligence features are populated (docs/plans/ServerV2.md 8).

Clients hide absent sections instead of rendering errors, so every feature carries an
explicit state and, when it is not available, a reason. Facts about the outside world
(is ListenBrainz connected, is a sonic plugin installed) are passed in by the caller;
this module never touches the network, the filesystem or a provider.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from ..graph.paths import SLICE_RESOURCE as PATHS_RESOURCE
from ..store import LATEST_VERSION, generations

CONTRACT_VERSION = 1

# feature name -> the resource whose data_version shows it has been populated.
FEATURES: dict[str, str] = {
    "library_health": "health",
    "unresolved_queue": "unresolved",
    "insights": "insights",
    # Discovery paths are built from the MusicBrainz slice; "available" means the slice is loaded.
    "paths": PATHS_RESOURCE,
}


@dataclass(frozen=True)
class ServerFacts:
    """Outside-world facts the store cannot know; unknown means False."""

    sonic_available: bool = False
    listenbrainz_connected: bool = False
    graph_coverage: str | None = None


GRAPH_COVERAGE_CLASSES = ("none", "partial", "broad")
_MB_SOURCES = ("musicbrainz_dump", "musicbrainz_api")
_BROAD_COVERAGE_RATIO = 0.5


def measure_graph_coverage(db: sqlite3.Connection, versions: dict[str, int] | None = None) -> str:
    """Classify MusicBrainz graph coverage in the store as ``none``, ``partial``, or ``broad``."""
    versions = generations.data_versions(db) if versions is None else versions
    has_slice = versions.get(PATHS_RESOURCE, 0) > 0
    if not has_slice:
        row = db.execute("SELECT 1 FROM meta WHERE key = 'musicbrainz_slice.loaded_at'").fetchone()
        has_slice = row is not None
    if not has_slice:
        return "none"
    row = db.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(
                CASE WHEN EXISTS (
                    SELECT 1 FROM edges
                    WHERE (from_id = e.id OR to_id = e.id)
                      AND source IN (?, ?)
                ) THEN 1 ELSE 0 END
            ) AS covered
        FROM entities AS e
        WHERE e.owned = 1 AND e.type IN ('artist', 'person', 'group')
        """,
        _MB_SOURCES,
    ).fetchone()
    total = int(row[0] or 0) if row else 0
    covered = int(row[1] or 0) if row else 0
    if total > 0 and (covered / total) >= _BROAD_COVERAGE_RATIO:
        return "broad"
    return "partial"


def build_capabilities(db: sqlite3.Connection, facts: ServerFacts | None = None) -> dict[str, Any]:
    """Describe what this server can serve right now."""
    facts = facts or ServerFacts()
    versions = generations.data_versions(db)
    if facts.graph_coverage is None:
        coverage = measure_graph_coverage(db, versions)
    else:
        coverage = facts.graph_coverage if facts.graph_coverage in GRAPH_COVERAGE_CLASSES else "none"
    return {
        "contract_version": CONTRACT_VERSION,
        "schema_version": LATEST_VERSION,
        "generation": generations.current_generation(db),
        "cursor": generations.change_seq(db),
        "graph_coverage": coverage,
        "sonic_available": bool(facts.sonic_available),
        "listenbrainz_connected": bool(facts.listenbrainz_connected),
        "features": {name: _feature(resource, versions) for name, resource in FEATURES.items()},
        "data_versions": dict(sorted(versions.items())),
    }


def _feature(resource: str, versions: dict[str, int]) -> dict[str, Any]:
    version = versions.get(resource, 0)
    if version > 0:
        return {"available": True, "resource": resource, "data_version": version}
    return {"available": False, "resource": resource, "data_version": 0, "reason": "not_populated"}
