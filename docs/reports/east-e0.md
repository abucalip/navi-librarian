# East E0 baseline

The [saved report](east-e0-baseline.json) replays the current owned HTTP routes against the 2026-11-03 library snapshot. Its 754 artists produced results for 68 of 124 spelling queries. Across 372 warm artist requests, p50 was 2.152 ms and p95 was 2.512 ms in-process. The top result matched 12 of 32 queries associated with catalog-backed artist MBIDs. The separate cache-derived sample matched 41 of 83.

The ensemble credit returned Khaled’s solo MBID. The near-name and short-name controls each returned a result without the forbidden MBID or spelling. Six exact spellings of Umm Kulthum appeared under separate library IDs, three with the expected MBID. Three Mulatu Astatke spellings had separate library IDs with one shared MBID.

The owner’s live endpoints were unreachable during capture. The snapshot contains artists and albums. Live recording tags, provider timeouts and deployed latency remain unmeasured. A separate historical search cache contains six MusicBrainz artist responses for fixture queries, four with candidates. Successful cached entries cannot establish timeout rates.

## Replay

From the repository root, validate the 43 artist cases and 53 release cases.

```sh
.venv/bin/python scripts/east_probe.py --validate-only
```

Replay a checkpointed discovery snapshot, or use the authenticated live Librarian endpoint.

```sh
.venv/bin/python scripts/east_probe.py --snapshot PATH_TO_SNAPSHOT --summary --output east-snapshot.json
.venv/bin/python scripts/east_probe.py --navidrome --providers --output east-live.json
```

For E2, add `--artist-cache PATH_TO_KNOWLEDGE_SNAPSHOT` and keep the matching state file beside it.

Live mode reads `LIBRARIAN_URL` and an existing `LIBRARIAN_SESSION` cookie value from the environment. `--navidrome` reads `NAVIDROME_URL`, `NAVIDROME_USER` and `NAVIDROME_PASSWORD` for recording tags. Use a warm index for comparable numbers. Full reports include private library IDs. Use `--summary` when sharing.

`--providers` measures the current MusicBrainz and configured Discogs artist search once per distinct primary query with an in-memory cache. Discogs uses `DISCOGS_TOKEN` when set. Coverage counts responses with candidates. `--provider-streams` accepts a JSON mapping of query to captured SSE text. `--provider-cache` counts historical successes from a checkpointed discovery database. Provider observation stays outside owned-search timing.

## Reference labels

The [v1 fixture](../../tests/fixtures/east_gold_v1.json) combines catalog-backed IDs and library-derived candidates. A snapshot tag or inferred MBID remains provisional until independently checked. Null IDs and empty recording lists mark missing references. The fixture stores five catalog-backed recording IDs and the shared work for the live/studio pair. The split-LP case keeps both sides distinct from a 58:57 recording of the same song. [MusicBrainz live and studio work](https://musicbrainz.org/work/949473d3-17e5-4b89-9a05-b02c3ef340e1), [split vinyl](https://musicbrainz.org/release/866c98cf-d5aa-4cbd-bdd2-919a3aaf3341), [long recording](https://musicbrainz.org/recording/3601bc7a-e806-4344-8edb-3c479a184d0b).
