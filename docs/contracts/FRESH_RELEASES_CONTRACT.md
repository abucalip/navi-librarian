# Fresh Releases (LB-23)

Authenticated `GET /api/discovery/fresh-releases`, `Cache-Control: no-store`.

- Query: `view=personal|upcoming` (default personal), optional `release_type=Album|EP|Single`, `count=1..150` (default 30). Invalid values return 422; unauthenticated requests return 401.
- Body: `state=ready|empty|unconfigured|unavailable`, `view`, `release_type`, `as_of` (server local calendar date), `index_state` (owned index state or null), `total_count` (before count limit), `items`, `fallback=/api/discovery/new_releases`.
- Personal includes released and upcoming entries. Upcoming selects dates whose earliest possible day is after `as_of`. Source order is retained; duplicate `release_group_mbid` editions collapse to the most precise valid date, first source row on ties. Missing IDs/metadata, invalid dates and other release types are omitted.
- Items retain LB-22 metadata: `release_group_mbid`, `release_mbid`, `artist`, `artist_mbids`, `album`, `release_date`, `primary_type`, `secondary_types`, `caa_id`, `caa_release_mbid`. Added: `date_precision=year|month|day`, `upcoming`, `owned`, `album_id`, `label=Owned|Out now|Upcoming`, `acquisition_available`.
- Original partial dates remain unchanged. Out now means not definitely future; a partial date in the current month/year does not prove availability. Acquisition is available only for known unowned entries whose latest possible release day is today or earlier. This read endpoint starts no downloads.
- Ownership joins `OwnedData.albums` by release-group or any source edition's release MBID, then by a unique normalized full artist/title pair without conflicting group tags. Exact matches choose the lowest album ID when multiple local editions exist. Owned entries use `album_id` for library navigation; other entries retain provider IDs for album browsing. Upcoming entries remain browse-only. Missing owned data returns `owned=null`, `album_id=null`, and disables acquisition; stale complete indexes remain usable.
- One bounded six-hour cached personal ListenBrainz read, using existing request pacing. Ownership and local date classification are recomputed on every read, including cache hits. No global feed or per-release provider lookups.
- Unconfigured or unavailable personal data returns HTTP 200 with empty items and the corresponding state. Clients retain the existing MusicBrainz view via `fallback`; its behavior and payload remain unchanged. Empty successful feeds return `empty`.

Verification: `tests/test_api_fresh_releases.py`, `tests/test_fresh_release_view.py`.
