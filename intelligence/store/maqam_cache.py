"""Dataset-scoped DiArMaqAr cache, independent of library account and settings."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time

CACHE_FILE = "maqam_cache.sqlite3"
ARCHIVE_TTL = 90 * 86400


class MaqamCache:
    """Cache one card per maqām and tuning, plus archive-level lookup data."""

    def __init__(self, data_dir, *, clock=time.time):
        self.path = Path(data_dir) / CACHE_FILE
        self.clock = clock

    def _connect(self):
        return sqlite3.connect(self.path, timeout=0.1)

    def read(self, maqam_id, tuning_system="", *, fingerprint="", stale=False):
        if not self.path.is_file():
            return None
        with closing(self._connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='maqam_cache'").fetchone():
                return None
            row = db.execute(
                "SELECT payload, expires_at FROM maqam_cache "
                "WHERE maqam_id=? AND tuning_system=? AND fingerprint=?",
                (maqam_id, tuning_system, fingerprint),
            ).fetchone()
        if row is not None and (stale or row[1] > self.clock()):
            return json.loads(row[0])
        return None

    def write(self, maqam_id, payload, tuning_system="", *, fingerprint="", ttl=ARCHIVE_TTL):
        with closing(self._connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS maqam_cache (
                maqam_id TEXT NOT NULL, tuning_system TEXT NOT NULL, fingerprint TEXT NOT NULL,
                payload TEXT NOT NULL, expires_at REAL NOT NULL,
                PRIMARY KEY (maqam_id, tuning_system)
            )""")
            db.execute(
                "INSERT OR REPLACE INTO maqam_cache VALUES (?, ?, ?, ?, ?)",
                (maqam_id, tuning_system, fingerprint, json.dumps(payload, ensure_ascii=False), self.clock() + ttl),
            )
