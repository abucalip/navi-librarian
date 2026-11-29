#!/usr/bin/env python3
"""Compare a personal LB response with an exported existing New Releases payload.

Usage: .venv/bin/python scripts/compare_fresh_releases.py --personal lb.json \
    --musicbrainz new_releases.json --today 2026-11-29
Only aggregate counts are printed; no names, MBIDs or credentials are emitted.
MusicBrainz snapshots are read-only; --fetch-personal makes one cached LB read.
"""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from discovery.fresh_releases import compare_releases
from discovery.search.network import LIMITER
from integrations.listenbrainz.fresh_releases import (
    MAX_RESPONSE_BYTES, FreshReleasesError, fresh_releases, parse_releases,
)


def read_snapshot(path):
    with path.open("rb") as stream:
        content = stream.read(MAX_RESPONSE_BYTES + 1)
    if len(content) > MAX_RESPONSE_BYTES:
        raise ValueError("Snapshot too large")
    return json.loads(content)


def fetch_personal(cache_path):
    """One cached provider read; credentials never enter the report or cache file."""
    cached = read_snapshot(cache_path) if cache_path.exists() else {}
    if not isinstance(cached, dict):
        raise ValueError("Invalid cache")

    def write(key, value):
        # Keep this command's cache bounded to the current account/window.
        cache_path.write_text(json.dumps({key: value}), encoding="utf-8")

    rows = fresh_releases(os.environ.get("LISTENBRAINZ_USERNAME"),
                          token=os.environ.get("LISTENBRAINZ_TOKEN"),
                          read=cached.get, write=write, limiter=LIMITER)
    if rows is None:
        raise ValueError("ListenBrainz is unconfigured")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--personal", type=Path)
    source.add_argument("--fetch-personal", action="store_true",
                        help="Read LISTENBRAINZ_USERNAME/TOKEN from the environment")
    parser.add_argument("--cache", type=Path, help="Persistent personal-feed cache for --fetch-personal")
    parser.add_argument("--musicbrainz", type=Path, required=True)
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()
    try:
        if args.fetch_personal:
            if args.cache is None:
                parser.error("--fetch-personal requires --cache")
            personal = fetch_personal(args.cache)
        else:
            personal = parse_releases(read_snapshot(args.personal))
        mb = read_snapshot(args.musicbrainz)
        # Support both the API payload and the discovery store's payload wrapper.
        if isinstance(mb, dict) and "payload" in mb:
            mb = mb["payload"]
        items = mb.get("items") if isinstance(mb, dict) else None
        if not isinstance(items, list):
            raise ValueError("Invalid MusicBrainz New Releases snapshot")
        print(json.dumps(compare_releases(personal, items, today=args.today), indent=2, sort_keys=True))
    except (OSError, ValueError, TypeError, FreshReleasesError):
        parser.exit(1, "Unable to compare releases: provider unavailable or unreadable, oversized or invalid input.\n")


if __name__ == "__main__":
    main()
