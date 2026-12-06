# Plan: Move Client Library Browsing, Playlists, and Artist/Album Views to Librarian API

## Goal

Move all **read/browse** library flows in `discair-macos` and `discair-android` (Library lists, Songs table, Search, Genres, Playlists, Artist pages, Album pages, and owned artwork) onto Librarian's HTTP API, while keeping Navidrome strictly for **audio streaming (`stream.view`), transcoding/bitrate caps, scrobbling (`scrobble`), and connection health (`ping`)**.

## Target Architecture

| Responsibility | Before | After |
| --- | --- | --- |
| Library browsing (artists, albums, songs, genres) | Navidrome Subsonic API | Librarian API |
| Global search | Navidrome `search3` + Librarian | Librarian `GET /api/search` |
| Artist & Album pages | Navidrome `getArtist` / `getAlbum` + Librarian enrichment | Librarian fast local detail + async enrichment |
| Owned cover art | Navidrome `getCoverArt` | Librarian `GET /api/owned/artwork/{id}` |
| Playlists (list, detail, CRUD) | Navidrome `getPlaylists` / `getPlaylist` / mutations | Librarian `/api/playlists` (backed by Navidrome) |
| Audio playback & transcoding | Navidrome `stream.view` | Navidrome `stream.view` (unchanged) |
| Scrobbling | Navidrome `scrobble` | Navidrome `scrobble` (unchanged) |

---

## Live Benchmark Baseline (2026-12-06)

Measured on the live LAN host (13,524 tracks, 746 Navidrome artists / 727 Librarian canonical artists, 1,809 albums, 44 playlists):

| Operation | Navidrome (Subsonic) | Librarian | Takeaway |
| --- | --- | --- | --- |
| Artists list | `91.5 ms` (all 746, 295.1 KB) | **`12.8 ms`** (page of 60, 12.0 KB) | Librarian is **7x faster** and 24x smaller |
| Albums list (60) | `25.2 ms` (41.5 KB) | **`19.6 ms`** (16.7 KB) | Librarian is faster and 2.5x smaller |
| Album detail (1st hit) | **`9.6 ms`** (2.2 KB) | `6,078.0 ms` (4.9 KB) | **Blocker:** blocks on external providers |
| Album detail (2nd hit) | **`9.6 ms`** (2.2 KB) | `7,516.7 ms` (6.0 KB) | **Blocker:** still blocks on repeat hit |

### Hard Prerequisite: Fast Local-First Detail Endpoints

Migrating Artist and Album views to Librarian **must not** happen until detail endpoints serve local owned data in **< 20 ms** without blocking on external HTTP calls.

### Performance Recommendations (Faster Than Subsonic)

1. **Two-stage detail loading (local first, enrichment async):**
   - Serve local owned data (tracks, `navidrome_id`, duration, format/bitrate, artwork URL, and any already-cached bio/reviews in SQLite) in **< 20 ms** with zero outbound provider calls.
   - Expose external enrichment (uncached bios, reviews, Missing Essentials, Discogs/MBID lookups) via a separate non-blocking endpoint (e.g., `/api/albums/{artist_key}/{album_key}/enrichment` and `/api/artists/{key}/enrichment`) or a `?enrich=false` fast path followed by an async fill.
2. **Disk-cached artwork proxy + conditional caching:**
   - Cache fetched cover bytes on disk behind `/api/owned/artwork/{id}` with `ETag` and `Cache-Control: immutable` (keyed by cover ID/hash) so repeat requests never hop to Navidrome.
3. **Cursor pagination + slim list payloads:**
   - Keep list endpoints (`/api/library/artists`, `/api/library/albums`, `/api/library/songs`) cursor-paginated and slim (~10–20 KB/page) so initial screen render and scrolling beat Subsonic's full-list fetches.
4. **Client-side prefetch & local cache:**
   - Prefetch the next cursor page on scroll and cache Librarian detail/list responses in `URLCache` (macOS) and Room (Android) keyed by `snapshot_at` / `ETag` for instant back-navigation.
5. **Single HTTP/2 / keep-alive origin:**
   - Consolidating browsing, search, and artwork onto one Librarian origin reduces TLS/TCP handshakes over Tailscale compared to splitting requests across two servers.

---

## Principles & Constraints

- **Contract-first:** Update `SERVER_V2_CONTRACT.md`, `MACOS_CLIENT_CONTRACT.md`, and `ANDROID_CLIENT_CONTRACT.md` before or alongside each server slice.
- **Playback continuity:** Every track returned by Librarian (album detail, songs list, playlist detail) must carry `navidrome_id` plus `duration`, `bit_rate`, `suffix`, `track_number`, and `disc_number` so clients hand it directly to `stream.view` and `scrobble` with zero extra Subsonic lookups.
- **Canonical identity:** Clients navigate by Librarian's `artist_key` / `album_key` (respecting crosswalk merges), keeping `navidrome_id` strictly as a playback/artwork handle.
- **No additions to `navidrome_server.py` (D-016):** All new server code lives in dedicated modules under `app/api/`, `discovery/`, and `integrations/navidrome/` with focused `pytest` modules.
- **Incremental coexistence:** Each client screen migrates independently behind its repository/data-source boundary; Subsonic read methods are deleted only after all screens on that client have switched.

---

## Phase 1: Server API Prerequisites & Gaps (`navi-librarian`)

### Slice S0 (Prerequisite) — Local-first Artist & Album detail split
- **Scope:** Split `GET /api/artists/{key}` and `GET /api/albums/{artist_key}/{album_key}` so the primary response reads only local SQLite/owned-index state (target **< 20 ms**, zero outbound provider calls) and returns any already-cached enrichment. Move live external provider fetches to dedicated async enrichment endpoints (`/enrichment`) or `?enrich=true` opt-in.
- **Verification:** Re-run live latency probe; confirm cold and warm p95 < 25 ms.
- **Tests:** Focused `pytest tests/test_api_search_routes.py` asserting zero outbound provider calls on the fast path.

### Slice S1 — Playback-ready track fields + cached artwork headers
- **Scope:** Ensure every owned track in `GET /api/albums/{artist_key}/{album_key}` and `GET /api/artists/{key}` includes `navidrome_id`, `duration`, `bit_rate`, `suffix`, `sampling_rate`, `bit_depth`, `track_number`, `disc_number`, and `artwork_url`. Add disk caching and `ETag`/`Cache-Control` headers to `/api/owned/artwork/{id}`.
- **Tests:** Focused `pytest tests/test_api_search_routes.py` and `tests/test_api_artwork_routes.py`.
- **Done when:** A client can render an Album page in < 20 ms and immediately queue/stream every track via `navidrome_id` without calling `getAlbum` on Navidrome.

### Slice S2 — Paginated Songs endpoint (`GET /api/library/songs`)
- **Scope:** Add `GET /api/library/songs` in `app/api/library.py` (backed by `discovery/search/query.py`) with cursor pagination, sort (`title`, `artist`, `album`, `added`, `year`), and optional query filter. Return playback-ready track objects.
- **Docs:** Document in `docs/contracts/SERVER_V2_CONTRACT.md` and update `docs/ARCHITECTURE.md` if a new module is added.
- **Tests:** Focused `pytest tests/test_api_library_songs.py`.

### Slice S3 — General Playlists API (`/api/playlists`)
- **Scope:** Add `app/api/playlists.py` exposing:
  - `GET /api/playlists` (list all playlists with track count, duration, `changed`, `artwork_url`)
  - `GET /api/playlists/{id}` (metadata + playback-ready tracks)
  - `POST /api/playlists` (create)
  - `PATCH /api/playlists/{id}` (rename, add/remove/reorder tracks)
  - `DELETE /api/playlists/{id}` (delete)
  Delegate persistence to `integrations/navidrome/playlists.py` so existing Navidrome playlists remain the backing store with no data migration.
- **Docs:** Add route row to `docs/ARCHITECTURE.md` and contract spec.
- **Tests:** Focused `pytest tests/test_api_playlists.py`.

### Slice S4 — Genres list endpoint (`GET /api/library/genres`)
- **Scope:** Ensure `GET /api/library/genres` (or existing `GET /api/dashboard/genres`) returns the full genre list with album/song counts and canonical tag slugs matching `GET /api/genres/{tag}`.
- **Tests:** Focused `pytest tests/test_api_search_routes.py`.

---

## Phase 2: macOS Client Migration (`discair-macos`)

### Slice M1 — Librarian Library & Playlist DTOs + Client Methods
- **Scope:** Add Swift models and API client methods for `/api/library/artists`, `/api/library/albums`, `/api/library/songs`, `/api/library/genres`, `/api/search`, `/api/artists/{key}`, `/api/albums/{artist_key}/{album_key}`, `/enrichment`, and `/api/playlists`.
- **Tests:** Focused `swift test --filter <LibrarianClientTests>` with recorded JSON fixtures.

### Slice M2 — Library Screens (Artists, Albums, Songs, Genres)
- **Scope:** Switch Library tab data sources (Cupertino and Zine Spread themes) from Subsonic `getArtists`/`getAlbumList2`/`getGenres` to Librarian cursor-paginated endpoints with next-page prefetch. Route owned artwork to `/api/owned/artwork/{id}`.
- **Tests:** Focused `swift test` for library view models/pagination.

### Slice M3 — Artist & Album Detail Pages + Global Search
- **Scope:** Switch Artist page, Album page, and Search from Subsonic `getArtist`/`getAlbum`/`search3` to Librarian endpoints. Render fast local detail immediately, then stream/merge async enrichment. Map track `navidrome_id` directly into the `AVAudioEngine` queue/playback item.
- **Tests:** Focused `swift test` for detail view models and queue handoff.

### Slice M4 — Playlists + Subsonic Read Cleanup
- **Scope:** Switch Playlists list/detail/editing to Librarian `/api/playlists`. Remove unused Subsonic read methods from the macOS Navidrome client, leaving only `stream.view`, `scrobble`, and `ping`. Update `MACOS_CLIENT_CONTRACT.md`.
- **Tests:** Focused `swift test` for playlist client + playback regression check.

---

## Phase 3: Android Client Migration (`discair-android`)

### Slice A1 — Librarian Library & Playlist Retrofit Endpoints + DTOs
- **Scope:** Add Kotlin `kotlinx.serialization` DTOs and Retrofit methods for the Phase 1 endpoints, plus Room cache entities/migrations keyed by Librarian `artist_key` / `album_key`.
- **Tests:** Focused `./gradlew testDebugUnitTest --tests '<LibrarianApiTest>'`.

### Slice A2 — Library & Search Screens
- **Scope:** Switch Library (Artists, Albums, Genres) and Global Search from Subsonic `getArtists`/`getAlbumList2`/`getGenres`/`search3` to Librarian endpoints. Switch owned artwork loading (Coil) to `/api/owned/artwork/{id}` using the authenticated Librarian cookie jar.
- **Tests:** Focused unit tests for library/search repositories and ViewModels.

### Slice A3 — Artist & Album Detail Pages
- **Scope:** Switch Artist and Album screens from Subsonic `getArtist`/`getAlbum` to Librarian endpoints (fast local first, async enrichment second). Pass track `navidrome_id` to the player service for `stream.view` and `scrobble`.
- **Tests:** Focused unit tests for detail ViewModels and player queue mapping.

### Slice A4 — Playlists + Subsonic Read Cleanup
- **Scope:** Switch Playlists to Librarian `/api/playlists`. Remove unused Subsonic read endpoints from the Android Navidrome client, leaving only `stream.view`, `scrobble`, and `ping`. Update `ANDROID_CLIENT_CONTRACT.md`.
- **Tests:** Focused unit tests for playlist repository + player handoff.

---

## Verification & Rollout Order

1. **Server first (S0–S4):** Ship and deploy to the live host. Confirm detail latency < 25 ms before starting client detail slices. Existing clients are unaffected while Subsonic remains untouched.
2. **macOS second (M1–M4):** Verify live against the host (Cupertino + Zine Spread themes, Songs table pagination, merged artists, playback via `stream.view`, scrobbling).
3. **Android third (A1–A4):** Verify live over LAN and Tailscale (offline Room cache, Coil artwork with session cookie, playback + bitrate cap).

## Future Optionality

Once Phases 1–3 are complete, Navidrome is isolated behind a 3-method interface (`stream.view`, `scrobble`, `ping`) in both clients. If the owner ever decides to replace Navidrome completely later, no client UI, navigation, search, or caching code will need to change.
