"""Persist owned artist spellings and refresh derived keys during owned index builds."""

from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
import logging
from pathlib import Path
import sqlite3

from discovery.search.multilingual_norm import NORM_VERSION, LookupKeys, index_keys
from intelligence.store.db import open_writer

_LOG = logging.getLogger(__name__)
_LIBRARY_SOURCE = "navidrome"


@dataclass(frozen=True)
class ArtistAlias:
    """A locally attested spelling attached to one owned artist ID."""

    artist_id: str
    text: str
    source: str
    lang: str = ""
    credited_release_id: str = ""


def _write(
    db: sqlite3.Connection, generation: int, aliases: Iterable[ArtistAlias], keys: Mapping[str, LookupKeys],
) -> None:
    db.executemany(
        """INSERT INTO artist_alias
           (generation, artist_id, text, source, lang, credited_release_id,
            norm_key, skeleton_key, script, latin_key, norm_version)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (generation, artist_id, text, source, lang, credited_release_id) DO UPDATE SET
             norm_key=excluded.norm_key, skeleton_key=excluded.skeleton_key, script=excluded.script,
             latin_key=excluded.latin_key, norm_version=excluded.norm_version""",
        (
            (generation, alias.artist_id, alias.text, alias.source, alias.lang, alias.credited_release_id,
             key.norm_key, key.skeleton_key, key.script, key.latin_key, NORM_VERSION)
            for alias in aliases
            for key in (keys[alias.text],)
        ),
    )


def put_aliases(db: sqlite3.Connection, generation: int, aliases: Iterable[ArtistAlias]) -> None:
    """Store verified local spellings in a caller-owned transaction."""
    aliases = tuple(aliases)
    _write(db, generation, aliases, index_keys(alias.text for alias in aliases))


def refresh_aliases(
    db: sqlite3.Connection, generation: int, names: Mapping[str, str], canonical: Mapping[str, LookupKeys],
) -> list[tuple[str, LookupKeys]]:
    """Sync library spellings and reindex stale evidence in one transaction.

    This runs on the background owned-index build. The write lock keeps a
    concurrent evidence update from being overwritten by a stale reindex.
    """
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = list(db.execute(
            """SELECT artist_id, text FROM artist_alias WHERE generation = ? AND source = ?""",
            (generation, _LIBRARY_SOURCE),
        ))
        db.executemany(
            """DELETE FROM artist_alias WHERE generation = ? AND source = ? AND artist_id = ? AND text = ?""",
            ((generation, _LIBRARY_SOURCE, row["artist_id"], row["text"]) for row in previous
             if names.get(row["artist_id"]) != row["text"]),
        )
        _write(db, generation, (ArtistAlias(ident, name, _LIBRARY_SOURCE) for ident, name in names.items()), canonical)

        stale = [ArtistAlias(*row) for row in db.execute(
            """SELECT artist_id, text, source, lang, credited_release_id FROM artist_alias
               WHERE generation = ? AND source != ? AND norm_version < ?""",
            (generation, _LIBRARY_SOURCE, NORM_VERSION),
        )]
        if stale:
            put_aliases(db, generation, stale)

        return [
            (row["artist_id"], LookupKeys(row["norm_key"], row["skeleton_key"], row["script"], row["latin_key"]))
            for row in db.execute(
                """SELECT artist_id, norm_key, skeleton_key, script, latin_key FROM artist_alias
                   WHERE generation = ? AND source != ? AND norm_version = ?""",
                (generation, _LIBRARY_SOURCE, NORM_VERSION),
            )
        ]


def load_owned_aliases(
    path: Path, generation: int, names: Mapping[str, str], canonical: Mapping[str, LookupKeys],
) -> list[tuple[str, LookupKeys]]:
    """Load indexed evidence while keeping owned search available during store failures."""
    try:
        with closing(open_writer(path)) as db:
            return refresh_aliases(db, generation, names, canonical)
    except sqlite3.Error:
        _LOG.warning("Could not refresh the owned artist alias store")
        return []
