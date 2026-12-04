# `navidrome_server.py` Refactoring Plan

Detailed extraction plan to shrink `navidrome_server.py` into a thin compatibility shell while honoring **D-016** (`docs/DECISIONS.md`) and existing safety, import-boundary, and test-ratchet rules.

## Baseline & Constraints

- **Baseline commit:** `2bb395e` (`main`, 2026-12-04)
- **Current size:** `2,068` lines (`1,824` lines across 71 top-level functions; `45` import lines; `42` top-level assignment lines).
- **Size ratchet (`scripts/check_server_size.py`):**
  - `SERVER_LINE_LIMIT = 2650`
  - `TOP_LEVEL_FUNCTION_LINE_LIMIT = 280`
  - `FUNCTION_EXCEPTIONS`: `recommend_new_music` capped at `450` lines (currently `385` lines).
  - `_discovery_acquire_album_impl` is **`279` lines** — 1 line below the 280-line ceiling.
- **Hard rules for every slice:**
  1. **D-016:** Every PR touching `navidrome_server.py` must strictly reduce its line count; new code goes into directly importable modules with direct-import unit tests.
  2. **Architecture map:** Add or update the corresponding row in `docs/ARCHITECTURE.md` in the same PR.
  3. **Import boundary (`scripts/check_app_legacy_imports.py`):** `app/` may only import `navidrome_server` lazily inside `app/api/dependencies.py:get_librarian()`.
  4. **Safety-critical slices (Slices 1, 6, and acquisition wrappers in Slice 7):** Acquisition, import, cleanup/deletion, auth, and path validation require canonical paths under configured roots and both safe-success and unsafe-refusal regression tests. Never fold them into opportunistic `simplify:` commits.
  5. **Focused verification only:** Run only focused `pytest <files>`, `python scripts/check_server_size.py`, and `python scripts/check_lint_changed.py --base origin/main` (after committing). Never run the full unit suite.
  6. **Active-work cleanup:** Remove completed items from `docs/ACTIVE_WORK.md` §2n as each slice lands.

## Summary Roadmap

| Slice | Scope | Current lines | Est. lines removed | Target module(s) | Safety-critical? | Suggested order |
| :--- | :--- | ---: | ---: | :--- | :--- | :--- |
| **S2** | Discovery list builders (`new_releases`, `classics`, `artist_deep_dive`) | 229 | ~200 | `discovery/new_releases.py`, `discovery/classics_builder.py`, `discovery/deep_dive_builder.py` | No | Done |
| **S4** | Discovery SQLite schema & feedback CRUD | 126 | ~110 | `discovery/store.py` | No | Done |
| **S5** | Discovery list read (`for_me`), deep-dive bridge, & refresh dispatch | 121 | ~95 | `discovery/list_payload.py`, `discovery/deep_dive_bridge.py`, `discovery/refresh.py` | No | Done |
| **S3** | `recommend_new_music` diagnostics, response builder, & pipeline | 385 | ~185–330 | `discovery/recommendation_payload.py`, `discovery/recommendation_diagnostics.py`, `discovery/personal_pipeline.py` | No | Done |
| **S1** | Album acquisition search & queue loop (`_discovery_acquire_album_impl`) | 279 | ~250 | `acquisition/album_acquire.py` | **Yes** | 5th (or 1st if urgent) |
| **S6** | Acquisition status, live progress, dismissal, & manual queue | 244 | ~195 | `acquisition/state.py`, `acquisition/status_service.py`, `acquisition/dismiss_service.py`, `acquisition/candidate_queue.py` | **Yes** | 6th |
| **S7** | Compatibility wrapper retirement & settings defaults | ~175 | ~60–150 | `acquisition/track_service.py`, `app/api/acquisitions.py`, `settings/service.py` | **Yes** (partial) | 7th |

**Projected line count progression:**
- Baseline: **2,068 lines**
- After non-safety-critical slices (S2 → S4 → S5 → S3): **~1,330–1,480 lines**
- After safety-critical slices (S1 → S6): **~885–1,035 lines**
- After wrapper retirement (S7): **~735–885 lines** (thin compatibility shell)

---

## Slice S2 — Discovery List Builders (Low Risk)

### Current code in `navidrome_server.py`
- `_discovery_is_various_artists` (L707–709, 3 lines) — plain forwarder to `discovery.recommendations.is_various_artists` (already listed in `docs/ACTIVE_WORK.md` §2n).
- `_build_new_releases_list` (L710–780, 71 lines)
- `_build_classics_list` (L783–854, 72 lines)
- `_build_artist_deep_dive_list` (L857–942, 86 lines)

### Proposed extraction
1. **`discovery/new_releases.py` (existing):** Add `build_new_releases_list(snapshot, *, cache_get, cache_set, http_get, music_key, is_album_candidate, today_fn=date.today, now_fn=time.time)`. Move the artist-batch loop, lookup/merge logic, and response assembly out of `_build_new_releases_list`. Inline `is_various_artists` directly inside `discovery/new_releases.py` and delete `_discovery_is_various_artists` from `navidrome_server.py`.
2. **`discovery/classics_builder.py` (new):** Add `build_classics_list(snapshot, *, cache_get, cache_set, music_key, is_album_candidate, critical_rating_fn, feedback_rows_fn, genre_families_fn, pause_fn, uniform_fn=random.uniform, now_fn=time.time)`.
3. **`discovery/deep_dive_builder.py` (new):** Add `build_artist_deep_dive_list(snapshot, *, cache_get, cache_set, read_list_fn, music_key, is_album_candidate, critical_rating_fn, feedback_rows_fn, genre_families_fn, pause_fn, uniform_fn=random.uniform, now_fn=time.time)`.
4. **`navidrome_server.py`:** Replace each builder with a 5–8 line adapter passing the local dependencies so `_discovery_refresh_other` and existing wiring tests continue to work unchanged.

### Callers & test impact
- **Production callers:** Only `_discovery_refresh_other` (internal to `navidrome_server.py`).
- **Tests referencing these symbols:** `tests/test_legacy_server_wiring.py`, `tests/test_discovery_refresh_guard.py`, `tests/test_musicbrainz_rating_client.py`.
- **New tests to add:** Direct-import unit tests for `build_new_releases_list`, `build_classics_list`, and `build_artist_deep_dive_list` (e.g., `tests/test_discovery_list_builders.py`).
- **Docs to update:** `docs/ARCHITECTURE.md` (Discovery row), `docs/ACTIVE_WORK.md` §2n (remove `_discovery_is_various_artists`).

### Verification
```bash
pytest tests/test_discovery_list_builders.py tests/test_legacy_server_wiring.py tests/test_discovery_refresh_guard.py -v
python scripts/check_server_size.py
python scripts/check_lint_changed.py --base origin/main
```

---

## Slice S4 — Discovery SQLite Schema & Feedback CRUD (Low Risk)

### Current code in `navidrome_server.py`
- `_discovery_init` (L521–559, 39 lines) — raw `CREATE TABLE IF NOT EXISTS` for `discovery_feedback`, `discovery_lists`, and `discovery_acquisitions`.
- `_discovery_feedback_rows` (L574–589, 16 lines) — raw `SELECT` + JSON parsing.
- `_discovery_save_feedback` (L592–613, 22 lines) — validation + `INSERT ... ON CONFLICT DO UPDATE`.
- `discovery_set_feedback` (L630–678, 49 lines) — action validation, JSON metadata parsing, save/dismiss/remove dispatch, JSON response serialization.

### Proposed extraction
1. **`discovery/store.py` (existing):** Already owns `read_list` and `write_list`. Add:
   - `init_discovery_db(db_path)`
   - `read_feedback_rows(db_path)`
   - `save_feedback(db_path, scope, artist, album, status, metadata=None, *, music_key, now_fn=time.time)`
   - `delete_for_me_feedback(db_path, artist, album, *, music_key)`
   - `set_feedback(db_path, artist, album, action, metadata_json="{}", *, music_key, now_fn=time.time) -> dict`
2. **`navidrome_server.py`:** Reduce `_discovery_init`, `_discovery_feedback_rows`, `_discovery_save_feedback`, and `discovery_set_feedback` to 3–5 line compatibility wrappers forwarding to `discovery.store`. Keep the wrapper signatures intact because 10 production modules and 22 test files reference `_discovery_init`, `_discovery_feedback_rows`, `_discovery_read_list`, `_discovery_write_list`, or `discovery_set_feedback`.

### Callers & test impact
- **Production callers:** `app/api/discovery.py`, `discovery/lens_feedback.py`, `discovery/lens_service.py` (plus `_discovery_read_list`/`_discovery_write_list` callers).
- **Focused tests:** `tests/test_discovery_save_bookmark.py`, `tests/test_discovery_artist_block.py`, `tests/test_discovery_genre_block.py`, `tests/test_discovery_lens_feedback_api.py`, `tests/test_discovery_routes.py`, plus new direct-import tests in `tests/test_discovery_store_feedback.py`.
- **Docs to update:** `docs/ARCHITECTURE.md` (if a new module is added; no new module required if kept in `discovery/store.py`).

### Verification
```bash
pytest tests/test_discovery_store_feedback.py tests/test_discovery_save_bookmark.py tests/test_discovery_artist_block.py tests/test_discovery_genre_block.py tests/test_discovery_lens_feedback_api.py -v
python scripts/check_server_size.py
python scripts/check_lint_changed.py --base origin/main
```

---

## Slice S5 — Discovery List Read, Deep-Dive Bridge, & Refresh Dispatch (Low Risk)

### Current code in `navidrome_server.py`
- `discovery_get_list` (L1934–2012, 79 lines) — includes a 33-line `for_me` branch (L1955–1987) and acquired-job set lookup.
- `_bridge_deep_dives` (L2015–2020, 6 lines) — single internal caller (`discovery_get_list`); already queued in `docs/ACTIVE_WORK.md` §2n.
- `discovery_refresh_list` (L2023–2058, 36 lines) — input validation + background thread dispatch.

### Proposed extraction
1. **`discovery/list_payload.py` (existing):** Add `build_for_me_list_response(saved, count, *, library_snapshot_fn, music_key)` (or a unified `get_discovery_list(...)` orchestrator) to move the `for_me` branch and acquired-set lookup out of `discovery_get_list`.
2. **`discovery/deep_dive_bridge.py` (existing):** Add `bridge_from_stored_deep_dives(read_list_fn, shown, hidden, music_key)` and remove `_bridge_deep_dives` from `navidrome_server.py`.
3. **`discovery/refresh.py` (existing):** Add `start_refresh_list(list_name, count, *, refresh_personal_fn, refresh_other_fn, thread_factory=threading.Thread) -> dict` to own validation and background thread startup.
4. **`navidrome_server.py`:** Keep thin 5–12 line adapters for `discovery_get_list` and `discovery_refresh_list`.

### Callers & test impact
- **Production callers:** `app/api/discovery.py` (`discovery_get_list`, `discovery_refresh_list`), `app/services/discovery_schedule.py` (`_discovery_scheduler_refresh_one`).
- **Focused tests:** `tests/test_discovery_list_payload.py`, `tests/test_discovery_routes.py`, `tests/test_discovery_revalidate.py`, `tests/test_discovery_refresh_guard.py`, `tests/test_legacy_server_wiring.py`.
- **Docs to update:** `docs/ACTIVE_WORK.md` §2n (remove `_bridge_deep_dives`).

### Verification
```bash
pytest tests/test_discovery_list_payload.py tests/test_discovery_routes.py tests/test_discovery_revalidate.py tests/test_discovery_refresh_guard.py tests/test_legacy_server_wiring.py -v
python scripts/check_server_size.py
python scripts/check_lint_changed.py --base origin/main
```

---

## Slice S3 — `recommend_new_music` Diagnostics, Response Builder, & Pipeline (Low Risk, High Impact)

### Current code in `navidrome_server.py`
- `recommend_new_music` (L129–513, **385 lines**) — currently requires a 450-line `FUNCTION_EXCEPTIONS` override in `scripts/check_server_size.py`.
  - L164–197: Provider wiring & `gather_recommendation_candidates` (~34 lines)
  - L203–320: Familiarity bonus, popularity pass, allocation request, `found`/`possible_matches` payload building (~118 lines)
  - L321–423: `candidate_debug` decision classification & sorting (~103 lines)
  - L425–447: `record_recommendation_diagnostics` payload enrichment (~23 lines)
  - L449–513: Final `result` dict, `limitations` list, JSON encoding, replay capture write (~65 lines)

### Proposed extraction (can be split into S3a + S3b)
- **S3a — Diagnostics & response builder (~185 lines removed):**
  - Extract L321–447 into a new `discovery/recommendation_diagnostics.py` (`build_candidate_debug(...)` and `record_pool_diagnostics(...)`).
  - Extract L449–505 (`result` dict + `limitations` constant) into existing `discovery/recommendation_payload.py` (`build_recommendation_response(...)`).
  - Drops `recommend_new_music` from **385 lines → ~200 lines** (well below the 280-line ceiling), allowing removal of the `FUNCTION_EXCEPTIONS["recommend_new_music"]` entry in `scripts/check_server_size.py` (and updating `tests/test_server_size_guard.py`).
- **S3b — Scoring & allocation orchestration (~140 additional lines removed):**
  - Move L203–320 into a new `discovery/personal_pipeline.py` (`run_personal_recommendation_pipeline(...)`) taking `gathered`, settings/feedback callables, and provider hooks.
  - `recommend_new_music` becomes a ~45-line compatibility entry point that builds `RecommendationProviders`, calls the pipeline, and optionally writes replay capture.

### Callers & test impact
- **Production callers:** `app/api/discovery.py`, `recommendation/profile_comparison.py`, `recommendation/replay.py`, `scripts/discovery_mode_sweep.py`.
- **Important:** Preserve all keyword-only test/replay parameters (`_gathered_override`, `_lastfm_popularity_fn`, `_lastfm_available_override`, `_provider_tape`, `_record_diagnostics`, `_capture_path`, `_refresh_origin`, `_ranking_context_override`, `_cold_start`) on `recommend_new_music` verbatim.
- **Focused tests:** `tests/test_recommend_new_music_characterization.py`, `tests/test_recommendation_replay_capture.py`, `tests/test_api_discovery_injection.py`, `tests/test_server_size_guard.py`, plus new direct-import tests in `tests/test_recommendation_diagnostics.py`.
- **Docs to update:** `docs/ARCHITECTURE.md` (Discovery / Recommendation rows).

### Verification
```bash
pytest tests/test_recommendation_diagnostics.py tests/test_recommend_new_music_characterization.py tests/test_recommendation_replay_capture.py tests/test_server_size_guard.py -v
python scripts/check_server_size.py
python scripts/check_lint_changed.py --base origin/main
```

---

## Slice S1 — Album Acquisition Search & Queue Loop (Safety-Critical, Urgent for Ratchet)

### Current code in `navidrome_server.py`
- `_discovery_acquire_album_impl` (L1570–1848, **279 lines**) — 1 line below the 280-line limit in `scripts/check_server_size.py`. Handles input validation, slskd config/search polling, candidate extraction, `auto_queue=False` review response, dismissal-guarded peer queueing, HTTP error classification (`retry_source` / `fatal` / `queued_unconfirmed`), start-state verification, failed-source cleanup before fallback, and watcher startup.

### Proposed extraction
1. **`acquisition/album_acquire.py` (new):** Add `acquire_album_impl(artist, album, metadata_json="{}", auto_queue=True, *, services)` following the exact `services` dependency-injection pattern already used by `acquisition/watcher.py` and `acquisition/watcher_startup.py`:
   - `services` keys: `slskd_config`, `settings_defaults`, `http_client`, `monotonic`, `sleep`, `new_search_id`, `extract_candidates`, `path_match_diagnostics`, `queue_candidate_unless_dismissed`, `queue_failure_action`, `candidate_start_state`, `cancel_and_clean_source`, `start_import_watcher`, `update_status`.
   - Split internal helpers cleanly inside `acquisition/album_acquire.py` (e.g., `_handle_no_candidates`, `_attempt_queue_candidates`) so no function is monolithic.
2. **`navidrome_server.py`:** Reduce `_discovery_acquire_album_impl` to a ~20-line adapter that assembles `services` and delegates to `acquisition.album_acquire.acquire_album_impl`.

### Safety & test requirements
- **Safety invariants to preserve and test directly:**
  - Dismissed acquisition stops before queueing (`status="dismissed"`).
  - Uncertain HTTP error (`queued_unconfirmed`) or uncertain start state monitors the peer instead of queueing a second peer (prevents duplicate downloads).
  - When `start_state is False`, cleanup **must** succeed before trying the next peer; if cleanup fails, abort with `status="source_switch_failed"` and queue no further source.
  - Fatal HTTP errors (e.g., auth/permission rejection) abort immediately with `status="slskd_error"`.
- **Callers & tests:** `discovery_acquire_album` (internal), `tests/test_legacy_server_wiring.py`, `tests/test_acquisition_safety.py`, `tests/test_acquisition_routes.py`, plus new direct-import tests in `tests/test_acquisition_album_acquire.py`.
- **Docs to update:** `docs/ARCHITECTURE.md` (Acquisition row).

### Verification
```bash
pytest tests/test_acquisition_album_acquire.py tests/test_acquisition_safety.py tests/test_acquisition_routes.py tests/test_legacy_server_wiring.py -v
python scripts/check_server_size.py
python scripts/check_lint_changed.py --base origin/main
```

---

## Slice S6 — Acquisition Status, Live Progress, Dismissal, & Manual Queue (Safety-Critical)

### Current code in `navidrome_server.py`
- `_discovery_update_acquisition_status` (L1120–1154, 35 lines) — transition-locked status persistence + best-effort `for_me` feedback mirror.
- `_discovery_live_download_progress` (L1169–1229, 61 lines) — live slskd transfer progress + delta-based speed calculation.
- `discovery_get_acquisition_status` (L1232–1267, 36 lines) — lists jobs, resumes orphaned monitors, attaches `live_progress`.
- `discovery_dismiss_acquisition` (L1327–1393, 67 lines) — transition-locked dismissal, mandatory cleanup verification, refusal when file inventory is missing and cleanup is required.
- `discovery_queue_slskd_candidate` (L1888–1932, 45 lines) — reviewed candidate validation, slskd POST, optional watcher startup.

### Proposed extraction (split into 2 focused PRs: S6a read/status + S6b dismiss/manual-queue)
- **S6a — Status & progress (~105 lines removed):**
  - Move `_discovery_update_acquisition_status` logic into existing `acquisition/state.py` (`update_status(...)`).
  - Create `acquisition/status_service.py` with `live_download_progress(job, *, services)` and `get_acquisition_status(*, services)`.
- **S6b — Dismissal & manual queue (~90 lines removed):**
  - Create `acquisition/dismiss_service.py` with `dismiss_acquisition(artist, album, *, services)`.
  - Move `discovery_queue_slskd_candidate` logic into existing `acquisition/candidate_queue.py` (`queue_reviewed_candidate(...)`).
- Keep thin compatibility wrappers in `navidrome_server.py` for `app/api/acquisitions.py` and `acquisition/track_service.py`.

### Safety & test requirements
- **Safety invariants to test directly (safe success + unsafe refusal):**
  - `dismiss_acquisition` refuses dismissal when `cancel_and_clean_source` returns `False`.
  - `dismiss_acquisition` refuses dismissal when `files` is empty and `lifecycle.cleanup_required` is `True` (missing inventory guardrail).
  - `update_status` refuses overwriting a `dismissed` job with a non-dismissed status under `transition_lock`.
  - `update_status` returns `True` even if the secondary `for_me` feedback mirror fails.
- **Callers & tests:** `app/api/acquisitions.py`, `acquisition/track_service.py`, `tests/test_acquisition_safety.py`, `tests/test_acquisition_routes.py`, `tests/test_acquisition_track.py`, plus new direct-import tests (`tests/test_acquisition_status_service.py`, `tests/test_acquisition_dismiss_service.py`).
- **Docs to update:** `docs/ARCHITECTURE.md` (Acquisition row).

### Verification
```bash
pytest tests/test_acquisition_status_service.py tests/test_acquisition_dismiss_service.py tests/test_acquisition_safety.py tests/test_acquisition_routes.py tests/test_acquisition_track.py -v
python scripts/check_server_size.py
python scripts/check_lint_changed.py --base origin/main
```

---

## Slice S7 — Compatibility Wrapper Retirement & Settings Defaults (Cleanup)

### Current code in `navidrome_server.py`
- `_DISCOVERY_SETTINGS_DEFAULTS` (L964–985, 22 lines) — default settings dict built from env vars and `MUSIC_DIR`.
- `discovery_skip_acquisition_source` (L1403–1414, 12 lines) — 1 caller (`app/api/acquisitions.py`), tracked in `docs/ACTIVE_WORK.md` §2n.
- Thin acquisition/slskd wrappers (L1035–1567, ~150 lines across 16 functions): `_slskd_quality_tier`, `_slskd_track_identity`, `_slskd_album_path_match`, `_slskd_path_match_diagnostics`, `_slskd_extract_candidates`, `_slskd_download_transfer_files`, `_slskd_candidate_start_state`, `_discovery_safe_folder_name`, `_discovery_match_completed_album_files`, `_discovery_inspect_completed_album`, `_discovery_locate_completed_album`, `_discovery_import_matched_album_files`, `_discovery_cancel_and_clean_source`, `_discovery_switch_to_next_source(_locked)`, `_discovery_import_completed_source(_locked)`, `_discovery_reconcile_interrupted_import`, `_discovery_watch_and_import_album`, `_discovery_start_import_watcher`, `_discovery_queue_candidate_unless_dismissed`, `_slskd_queue_failure_action`.

### Proposed extraction
1. **Settings defaults:** Move `_DISCOVERY_SETTINGS_DEFAULTS` construction into `settings/service.py` (`build_default_settings(environ, music_dir)`); keep `_DISCOVERY_SETTINGS_DEFAULTS = build_default_settings(os.environ, MUSIC_DIR)` in `navidrome_server.py` while `app/api/settings.py` and `acquisition/track_service.py` still read it.
2. **Decouple `acquisition/track_service.py`:** Currently `acquisition/track_service.py` imports ~17 private helpers from `navidrome_server`. Migrate it to import directly from `acquisition/*`, `integrations/slskd/*`, and `discovery.recommendations.music_key`, receiving shared locks/config through a small runtime context or `acquisition/runtime.py`.
3. **Retire dead wrappers:** Once `acquisition/track_service.py` and `tests/test_acquisition_safety.py` (which patches `_discovery_import_completed_source`) no longer depend on private `_discovery_*` / `_slskd_*` wrappers on `navidrome_server`, delete the unreferenced wrappers and clear the remaining §2n entries from `docs/ACTIVE_WORK.md`.

### Verification
```bash
pytest tests/test_acquisition_safety.py tests/test_acquisition_track.py tests/test_acquisition_recovery.py tests/test_settings_routes.py tests/test_legacy_server_wiring.py -v
python scripts/check_server_size.py
python scripts/check_lint_changed.py --base origin/main
```

---

## Ratchet Tightening (Optional Follow-Up)

After each phase merges to `main`, lower `SERVER_LINE_LIMIT` in `scripts/check_server_size.py` (and remove `FUNCTION_EXCEPTIONS["recommend_new_music"]` after Slice S3a) so `navidrome_server.py` cannot grow back.
