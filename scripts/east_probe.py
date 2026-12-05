#!/usr/bin/env python3
"""Capture the East owned-search baseline with GET requests and local output."""

import argparse
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from hashlib import md5
from importlib import import_module
import json
import math
import os
from pathlib import Path
import re
from secrets import token_hex
import sqlite3
import sys
from time import monotonic, perf_counter
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx


REPO = Path(__file__).resolve().parents[1]
GOLD = REPO / "tests/fixtures/east_gold_v1.json"
PROVIDERS = ("musicbrainz", "lastfm", "listenbrainz", "discogs", "wikidata")
MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
QID = re.compile(r"Q[1-9][0-9]*")
READY = {"fresh", "stale"}


def read_json(path):
    """Load a UTF-8 fixture or observation file."""
    return json.loads(path.read_text(encoding="utf-8"))


def validate(gold):
    """Check the version, references, identifier shapes and control invariants."""
    if gold["version"] != 1:
        raise ValueError("Unsupported gold-set version")
    artists = {row["key"]: row for row in gold["artists"]}
    releases = {row["mbid"]: row for row in gold["releases"]}
    if len(artists) != len(gold["artists"]) or len(releases) != len(gold["releases"]):
        raise ValueError("Duplicate artist key or release ID")
    ids = [row["mbid"] for row in artists.values() if row["mbid"]]
    if len(ids) != len(set(ids)) or any(not MBID.fullmatch(mbid) for mbid in ids):
        raise ValueError("Invalid or reused artist MBID")
    qids = [row["qid"] for row in artists.values() if row["qid"]]
    if len(qids) != len(set(qids)) or any(not QID.fullmatch(qid) for qid in qids):
        raise ValueError("Invalid or reused artist QID")
    for row in artists.values():
        queries = row["queries"]
        if (not queries or len(set(queries)) != len(queries)
                or any(not query.strip() or len(query) > 200 for query in queries)):
            raise ValueError("Invalid artist queries")
    recordings = {}
    for mbid, row in releases.items():
        if not MBID.fullmatch(mbid) or not row["title"].strip() or not row["artists"]:
            raise ValueError("Invalid release")
        if set(row["artists"]) - artists.keys():
            raise ValueError("Unknown artist in release credits")
        for recording in row["recordings"]:
            recording_id, work = recording["mbid"], recording["work_mbid"]
            if not MBID.fullmatch(recording_id) or (work and not MBID.fullmatch(work)):
                raise ValueError("Invalid recording or work MBID")
            if recordings.setdefault(recording_id, work) != work:
                raise ValueError("Conflicting work on the same recording")
    validate_controls(gold["controls"], artists, releases, recordings)


def validate_controls(controls, artists, releases, recordings):
    """Check that each control describes a distinguishable case."""
    for name in ("ensemble", "near_name", "short_name"):
        case = controls[name]
        if (case["forbidden_artist"] not in artists or case["query_artist"] not in artists
                or case["forbidden_artist"] == case["query_artist"]
                or case["query"] not in artists[case["query_artist"]]["queries"]):
            raise ValueError("Invalid artist control")
    live, studio = controls["same_work_live_studio"]
    if (live == studio or live not in recordings or studio not in recordings
            or not recordings[live] or recordings[live] != recordings[studio]):
        raise ValueError("The live and studio controls must share a work and differ by recording")
    long_track, split_lp = (releases[key] for key in controls["long_track_split_lp"])
    full, sides = long_track["recordings"], split_lp["recordings"]
    if (len(full) != 1 or full[0]["duration_seconds"] <= 120
            or [row["position"] for row in sides] != ["A", "B"]
            or len({row["mbid"] for row in full + sides}) != 3):
        raise ValueError("Invalid long-track or split-LP control")


def inventory(client):
    """Walk one complete artist snapshot or reject mixed/incomplete pages."""
    artists, cursors = [], set()
    cursor = None
    snapshot = None
    while True:
        params = {"limit": 200}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get("/api/library/artists", params=params)
        response.raise_for_status()
        page = response.json()
        marker = (page["snapshot_at"], page["total"])
        if page["index_state"] not in READY or None in marker:
            raise ValueError("Owned artist index is unavailable or still building")
        if snapshot is not None and marker != snapshot:
            raise ValueError("Artist inventory changed during pagination")
        snapshot = marker
        artists.extend({key: row[key] for key in ("id", "name")} for row in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            if len(artists) != page["total"] or len({row["id"] for row in artists}) != len(artists):
                raise ValueError("Incomplete or duplicate artist inventory")
            return snapshot[0], artists
        if cursor in cursors:
            raise ValueError("Repeated artist inventory cursor")
        cursors.add(cursor)


def events(body):
    """Parse events framed with LF or CRLF, including multiple data lines."""
    for frame in body.replace("\r\n", "\n").split("\n\n"):
        fields = [(key, value.removeprefix(" ")) for key, _, value in
                  (line.partition(":") for line in frame.splitlines())]
        data = "\n".join(value for key, value in fields if key == "data")
        if data:
            name = next((value for key, value in fields if key == "event"), "message")
            yield name, json.loads(data)


def owned_search(client, query, kind):
    """Time a complete, usable owned SSE response and keep only identity fields."""
    started = perf_counter()
    response = client.get("/api/search", params={"q": query, "scope": "owned", "types": kind, "limit": 50},
                          headers={"Accept": "text/event-stream"})
    elapsed = (perf_counter() - started) * 1000
    response.raise_for_status()
    stream = list(events(response.text))
    if (not stream or stream[-1][0] != "done" or stream[-1][1]["partial"]
            or any(name == "error" for name, _ in stream)):
        raise ValueError("Incomplete owned search stream")
    fields = ("id", "name", "mbid", "artist", "album_id", "duration", "release_group_mbid")
    results = [{key: result[key] for key in fields if key in result}
               for name, result in stream if name == "result" and result["owned"] and result["type"] == kind]
    return elapsed, results


def latency(samples):
    """Report nearest-rank percentiles over completed requests, in milliseconds."""
    ordered = sorted(samples)
    return {"samples": len(ordered), **{
        f"p{percent}": round(ordered[math.ceil(len(ordered) * percent / 100) - 1], 3) if ordered else None
        for percent in (50, 95)
    }}


def provider_coverage(captures):
    """Summarize terminal source events from separately collected provider streams."""
    totals = {name: Counter(requests=0, covered=0, timeouts=0) for name in PROVIDERS}
    for stream in captures:
        terminal = {event["source"]: event for name, event in stream
                    if name == "source" and event["state"] != "pending"}
        for source, event in terminal.items():
            counts = totals.setdefault(source, Counter(requests=0, covered=0, timeouts=0))
            counts["requests"] += 1
            counts["covered"] += event["state"] in {"done", "cached"} and event["count"] > 0
            counts["timeouts"] += event["state"] == "timeout"
            counts[f"state_{event['state']}"] += 1
    return {
        source: ({**counts, "measured": True} if counts["requests"] else
                 {"measured": False, "requests": 0, "covered": None, "timeouts": None})
        for source, counts in totals.items()
    }


def cached_provider_coverage(path, gold):
    """Count historical successful artist responses separately from live observations."""
    sys.path.insert(0, str(REPO))
    normalize = import_module("discovery.search.normalize").normalize_query
    queries = {normalize(query) for artist in gold["artists"] for query in artist["queries"]}
    totals = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as database:
        for key, payload in database.execute(
                "SELECT name, payload_json FROM discovery_lists WHERE name LIKE 'search:%:artist:depth50'"):
            _, provider, _generation, rest = key.split(":", 3)
            query, _, _ = rest.rsplit(":", 2)
            if query not in queries:
                continue
            records = json.loads(payload).get("results")
            if isinstance(records, list):
                counts = totals.setdefault(provider, Counter(cached_entries=0, covered=0))
                counts["cached_entries"] += 1
                counts["covered"] += bool(records)
    return totals


def provider_streams(gold):
    """Measure current artist discovery providers with their request pacing and RAM cache."""
    sys.path.insert(0, str(REPO))
    network = import_module("discovery.search.network")
    runner = import_module("discovery.search.runner")
    normalize = import_module("discovery.search.normalize")
    cache = {}
    external = network.external_search(
        settings_read=dict, cache_read=cache.get, cache_write=cache.__setitem__,
    )
    queries = dict.fromkeys(normalize.normalize_query(row["queries"][0]) for row in gold["artists"])
    for query in queries:
        started = monotonic()
        yield external.stream(query=query, types=["artist"], owned=None,
                              started=started, run=runner.RunState())


def subsonic_song(client, song_id):
    """Read the recording MBID from Navidrome, since owned song SSE omits it."""
    response = client.get("/rest/getSong.view", params={"id": song_id})
    response.raise_for_status()
    root = response.json()["subsonic-response"]
    if root["status"] != "ok":
        raise ValueError("Navidrome could not read a matched song")
    return root["song"].get("musicBrainzId") or None


def open_navidrome():
    """Create a Subsonic client using a fresh salt and environment credentials."""
    salt = token_hex(16)
    token = md5((os.environ["NAVIDROME_PASSWORD"] + salt).encode(), usedforsecurity=False).hexdigest()
    return httpx.Client(base_url=base_url("NAVIDROME_URL"), timeout=15,
                        params={"u": os.environ["NAVIDROME_USER"], "s": salt, "t": token,
                                "v": "1.16.1", "c": "east-probe", "f": "json"})


def base_url(key):
    """Keep credentials in auth fields and prevent redirecting them to another host."""
    url = os.environ[key]
    parts = urlsplit(url)
    if (parts.scheme not in {"https", "http"} or not parts.hostname
            or parts.username is not None or parts.query or parts.fragment):
        raise ValueError(f"Invalid {key}")
    return url


def open_librarian():
    """Use a session cookie supplied by the caller. The probe only issues GETs."""
    client = httpx.Client(base_url=base_url("LIBRARIAN_URL"), timeout=15)
    client.headers["Cookie"] = "navil_session=" + os.environ["LIBRARIAN_SESSION"]
    return client


@contextmanager
def open_snapshot(path, artist_cache=None):
    """Replay the unchanged HTTP routes over the saved index without touching the store."""
    sys.path.insert(0, str(REPO))
    library = import_module("app.api.library")
    search = import_module("app.api.search")
    index = import_module("discovery.search.index")
    app = import_module("fastapi").FastAPI()

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as database:
        snapshot, timestamp = database.execute(
            "SELECT payload_json, generated_at FROM discovery_lists WHERE name = ?", ("library_snapshot:navidrome0",)
        ).fetchone() or (None, None)
        identities = {name.split(":", 2)[2]: json.loads(payload) for name, payload in database.execute(
            "SELECT name, payload_json FROM discovery_lists WHERE name LIKE 'identity:navidrome0:%'"
        )}
    if snapshot is None:
        raise ValueError("Snapshot has no navidrome0 library inventory")
    options = {}
    if artist_cache:
        crosswalk = import_module("intelligence.store.artist_crosswalk")
        options["load_crosswalk"] = lambda generation: crosswalk.load_crosswalk(artist_cache, generation)
    data = index.build_owned_data(generation=0, built_at=timestamp, songs=[], identities=identities, **options,
                                  **json.loads(snapshot))
    view = index.IndexView(state="fresh", data=data, reason=None)
    app.dependency_overrides[search.get_librarian] = lambda: None
    app.include_router(library.router)
    app.include_router(search.router)
    test_client = import_module("fastapi.testclient").TestClient
    with patch.object(library, "owned_view", return_value=view), patch.object(search, "owned_view", return_value=view):
        with test_client(app) as client:
            yield client


def artist_queries(client, queries, repeats):
    """Warm each query once, measure complete responses and detect unstable results."""
    results, timings = {}, []
    for query in dict.fromkeys(queries):
        owned_search(client, query, "artist")
        for _ in range(repeats):
            elapsed, matches = owned_search(client, query, "artist")
            timings.append(elapsed)
            if query in results and matches != results[query]:
                raise ValueError("Owned results changed within the measured run")
            results[query] = matches
    return results, latency(timings)


def spelling_keys(artist):
    """Match the fixture's written spellings without assuming transliteration."""
    return {query.casefold() for query in artist["queries"]}


def artist_summary(artists, results, gold):
    """Summarize fragmentation and label reference-based recall separately."""
    fragments = {}
    score = {basis: Counter(queries=0, hits=0) for basis in ("catalog", "snapshot_candidate")}
    for row in gold["artists"]:
        spellings = spelling_keys(row)
        stated = [item["id"] for item in artists if item["name"].casefold() in spellings]
        tagged = set()
        if row["mbid"]:
            counts = score[row["evidence"]]
            for query in row["queries"]:
                hits = results[query]
                counts["queries"] += 1
                counts["hits"] += bool(hits and hits[0]["mbid"] == row["mbid"])
                tagged.update(item["id"] for item in hits if item["mbid"] == row["mbid"])
        fragments[row["key"]] = {"exact_spelling_ids": stated, "matching_mbid_ids": sorted(tagged)}
    return fragments, score


def artist_controls(results, gold):
    """Count returned identities that each control explicitly forbids."""
    by_key = {row["key"]: row for row in gold["artists"]}
    controls = {}
    for name in ("ensemble", "near_name", "short_name"):
        control = gold["controls"][name]
        forbidden = by_key[control["forbidden_artist"]]
        spellings = spelling_keys(forbidden)
        hits = results[control["query"]]
        controls[name] = {
            "returned": len(hits),
            "forbidden_hits": sum(
                item["name"].casefold() in spellings
                or bool(forbidden["mbid"] and item["mbid"] == forbidden["mbid"]) for item in hits
            ),
        }
    return controls


def song_queries(client, gold, navidrome):
    """Record owned track IDs and optional recording tags for the reference tracks."""
    titles = dict.fromkeys(recording["title"] for release in gold["releases"]
                           for recording in release["recordings"])
    recordings, results = {}, {}
    for title in titles:
        _, matches = owned_search(client, title, "song")
        for item in matches:
            song_id = item["id"]
            if navidrome is not None and song_id not in recordings:
                recordings[song_id] = subsonic_song(navidrome, song_id)
            item["recording_mbid"] = recordings.get(song_id)
        results[title] = matches
    return results


def enrichment_coverage(client, results, gold):
    """Count verified offline metadata fields (bios by source, localized names, context links) on gold artists."""
    seen_ids = set()
    counts = Counter(
        artists_checked=0,
        artists_with_bio=0,
        wikidata_bios=0,
        apple_music_bios=0,
        apple_music_names=0,
        artists_with_context_links=0,
        context_links=0,
    )
    for row in gold["artists"]:
        matched = next(
            (hit for query in row["queries"] for hit in results.get(query, ())
             if row["mbid"] and hit.get("mbid") == row["mbid"]),
            None,
        )
        if matched is None or matched["id"] in seen_ids:
            continue
        seen_ids.add(matched["id"])
        response = client.get(f"/api/artists/{matched['name']}", params={"id": matched["id"], "offline": "true"})
        if response.status_code != 200:
            continue
        artist = response.json().get("sections", {}).get("artist", {}).get("artist") or {}
        counts["artists_checked"] += 1
        bios = artist.get("biographies") or {}
        if bios:
            counts["artists_with_bio"] += 1
        for bio in bios.values():
            source = bio.get("source") or "wikidata"
            if source == "apple_music":
                counts["apple_music_bios"] += 1
            else:
                counts["wikidata_bios"] += 1
        counts["apple_music_names"] += sum(
            1 for item in artist.get("credited_spellings") or () if item.get("source") == "apple_music"
        )
        links = artist.get("context_links") or []
        if links:
            counts["artists_with_context_links"] += 1
            counts["context_links"] += len(links)
    return dict(counts)


def probe(client, gold, repeats, *, navidrome=None, snapshot=False):
    """Measure a stable index snapshot with a consistent set of owned requests."""
    timestamp, artists = inventory(client)
    queries = [query for row in gold["artists"] for query in row["queries"]]
    results, timings = artist_queries(client, queries, repeats)
    fragments, recall = artist_summary(artists, results, gold)
    songs = {} if snapshot else song_queries(client, gold, navidrome)
    if inventory(client)[0] != timestamp:
        raise ValueError("Artist index changed during the measured run")
    return {
        "fixture_version": gold["version"],
        "mode": "snapshot_replay" if snapshot else "live",
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "inventory_snapshot_at": timestamp,
        "inventory_artists": len(artists),
        "artist_latency_ms": timings,
        "unique_artist_queries": len(results),
        "queries_with_results": sum(bool(hits) for hits in results.values()),
        "recall_at_1": recall,
        "artist_controls": artist_controls(results, gold),
        "fragmentation": fragments,
        "artist_queries": results,
        "song_queries": songs,
        "recording_tags_measured": navidrome is not None,
        "enrichment_coverage": enrichment_coverage(client, results, gold),
    }


def main():
    """Validate the gold set or write an owned-search report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, default=GOLD)
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--snapshot", type=Path, help="Replay a saved Librarian discovery SQLite snapshot")
    parser.add_argument("--artist-cache", type=Path, help="Read a matching E2 knowledge/state snapshot with --snapshot")
    parser.add_argument("--navidrome", action="store_true", help="Resolve owned song tags through Subsonic GETs")
    providers = parser.add_mutually_exclusive_group()
    providers.add_argument("--providers", action="store_true",
                           help="Measure paced MusicBrainz/Discogs artist discovery in memory")
    providers.add_argument("--provider-streams", type=Path,
                           help="JSON mapping of query to previously captured SSE")
    parser.add_argument("--provider-cache", type=Path,
                        help="Read historical provider coverage from a discovery SQLite snapshot")
    parser.add_argument("--summary", action="store_true", help="Save aggregate measurements only")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.artist_cache and (not args.snapshot or not args.artist_cache.is_file()):
        parser.error("--artist-cache requires --snapshot and an existing knowledge database")
    if not args.validate_only and (args.output is None or args.repeats < 1 or (args.snapshot and args.navidrome)):
        parser.error("A report needs --output and positive --repeats. --navidrome requires live mode.")
    try:
        gold = read_json(args.fixture)
        validate(gold)
        if args.validate_only:
            print(f"Validated {len(gold['artists'])} artists and {len(gold['releases'])} releases.")
            return
        with ExitStack() as stack:
            if args.snapshot:
                client = stack.enter_context(open_snapshot(args.snapshot, args.artist_cache))
            else:
                client = stack.enter_context(open_librarian())
            navidrome = stack.enter_context(open_navidrome()) if args.navidrome else None
            report = probe(client, gold, args.repeats, navidrome=navidrome,
                           snapshot=bool(args.snapshot))
        streams = ()
        if args.providers:
            streams = provider_streams(gold)
        if args.provider_streams:
            streams = (events(body) for body in read_json(args.provider_streams).values())
        report["providers"] = provider_coverage(streams)
        if args.provider_cache:
            report["historical_provider_cache"] = cached_provider_coverage(args.provider_cache, gold)
        if args.summary:
            report.pop("artist_queries")
            report.pop("song_queries")
            report["fragmentation"] = {
                artist: {field: len(ids) for field, ids in matches.items()}
                for artist, matches in report["fragmentation"].items()
                if any(len(ids) > 1 for ids in matches.values())
            }
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
    except httpx.HTTPStatusError as error:
        parser.exit(1, f"Probe stopped with HTTP {error.response.status_code}.\n")
    except (KeyError, TypeError, OSError, ValueError, sqlite3.Error, httpx.RequestError) as error:
        # Exception strings from HTTP and filesystem clients can contain connection details.
        message = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(1, f"Probe stopped: {message}.\n")


if __name__ == "__main__":
    main()
