# Explore Radios (`ER.md`)

**Status:** Approved design ([`docs/design/macos-radio-explore/mockups.html`](../design/macos-radio-explore/mockups.html)), ready for implementation  
**Created:** 2026-12-03  
**Scope:** Server (`navi-librarian`: `integrations/radio/explore.py`, `app/api/radio.py`, contract fixtures) and macOS client (`discair-macos`: `DiscairLibrarian`, `DiscairUI`, `CupertinoStations` / `CupertinoRadioExplore`). Web and Android are out of scope for v1; the server contract is client-agnostic so they can adopt it later.

---

## 1. Goal & Contract Boundary

Add an **Explore** pane to the macOS Radio page (`Stations | Explore | Heard`) so the owner can discover web radio stations worldwide by genre, country, language, quality, and search query, inspect full station details, audition streams live before adding, and add stations to Navidrome (optionally with Librarian relay and auto-tagging enabled) in one click.

- Lifts the "browsing Radio Browser or adding stations to Navidrome (idea 9)" out-of-scope line in [`docs/contracts/RADIO_PLAYBACK_CONTRACT.md`](../contracts/RADIO_PLAYBACK_CONTRACT.md#L11) once ER-1 begins.
- Keeps all domain logic, third-party directory calls, logo proxying, and stream URL validation **server-side** in `navi-librarian`. The macOS client never calls Radio Browser directly, never fetches third-party favicons, and never displays or logs raw stream URLs.

---

## 2. Provider Research & Live Probe (2026-12-03)

### 2.1 Provider Selection

| Provider | Coverage & License | API & Auth | Decision |
| --- | --- | --- | --- |
| **Radio Browser** (`all.api.radio-browser.info`) | 66,861 stations, CC0 / public domain, open-source | Free JSON REST API, no key, mirror pool | **Primary provider.** Already approved and used in `integrations/radio/logos.py`. |
| **Xiph Icecast (`dir.xiph.org/yp.xml`)** | ~5k–10k Icecast mounts, open-source | Single multi-MB XML feed, no search API | **Deferred.** Most active Icecast mounts are already indexed in Radio Browser. |
| **SomaFM (`channels.json`)** | ~35 ad-free listener-supported channels | Public JSON feed, no key | **Not needed as separate backend.** SomaFM channels are already in Radio Browser. |
| **TuneIn / Radio Garden / SHOUTcast / RapidAPI** | Commercial catalogs | Closed/partner-only, no public API, ToS restrictions, or paid tiers | **Rejected.** |

### 2.2 Live Probe Results (`https://all.api.radio-browser.info`)

Probed on 2026-12-03 with `User-Agent: Discair-radio/1.0` (matching `integrations/radio/safe_fetch.py`):

- **DNS & TLS:** `all.api.radio-browser.info` resolved to `91.98.4.78` and answered HTTP 200 directly over HTTPS.
- **`GET /json/stats`:** `software_version: 0.7.51`, `stations: 66861`, `stations_broken: 2675`, `tags: 11932`, `languages: 626`, `countries: 234`.
- **Verified facet endpoints:**
  - `GET /json/countries?order=stationcount&reverse=true&hidebroken=true` → `[{name, iso_3166_1, stationcount}]` (e.g., US `12005`, DE `6603`, FR `3033`).
  - `GET /json/languages?order=stationcount&reverse=true&hidebroken=true` → `[{name, iso_639, stationcount}]` (e.g., `english` `17626`, `spanish` `7189`, `german` `5427`).
  - `GET /json/tags?order=stationcount&reverse=true&hidebroken=true` → `[{name, stationcount}]`.
- **Verified search & lookup endpoints:**
  - `GET /json/stations/search` supports `name`, `tag`, `countrycode`, `language`, `bitrateMin`, `codec`, `order` (`clicktrend`, `votes`, `clickcount`, `bitrate`, `name`, `random`), `reverse=true`, `hidebroken=true`, `limit`, `offset`.
  - `GET /json/stations/byuuid/{stationuuid}` returns a 1-element list for exact server-side resolution on preview/add.

### 2.3 Real-World Data Quirks Caught by the Probe (Must Handle Server-Side)

1. **Tag pollution & spam:** Top `/json/tags` entries include country names (`usa`: 4,962; `united states`: 4,482), and individual stations can carry 60+ comma-separated tags or space-separated tag strings (`"club dance electronic house trance"`).
   - **Rule:** The Browse Hub's **Browse by Genre** shelf uses a fixed curated genre list (Jazz, Electronic, Indie, Ambient, Classical, World, Rock, Hip-Hop, Pop, Folk, Soul, News) hydrated with live counts from `/json/tags`. Per-station `tags` are normalized (split on `,`, trimmed, deduplicated case-insensitively, capped at 6 tags, max 24 chars each).
2. **`has_extended_info` does NOT mean ICY song titles:** SomaFM Groove Salad, Radio Paradise 320k AAC, and FIP Jazz all returned `has_extended_info: false` despite broadcasting ICY metadata.
   - **Rule:** Never label `has_extended_info` as "Supports song titles". Instead, compute **`relay_ready`** truthfully from `hls == 0` and codec in `{"MP3", "AAC", "AAC+", "FLAC"}` (formats both `relay.py` and macOS `AVPlayer` handle reliably). During live preview, the server reports whether `icy-metaint` was actually present via a response header (`X-Discair-Icy-Metaint: 1|0`).
3. **Empty strings & unresolved playlists:** `country`, `countrycode`, `state`, `favicon`, and `homepage` can be `""`.
   - **Rule:** Normalize empty strings to `null`. Always prefer `url_resolved` over `url` for preview/add, and refuse non-`http(s)` or private/loopback/link-local targets via `safe_fetch.check_url`.

---

## 3. Server Design (`navi-librarian`)

No additions to `navidrome_server.py` (D-016). New logic lives in `integrations/radio/explore.py`; routes are thin adapters in `app/api/radio.py`. Update `docs/ARCHITECTURE.md` in PR ER-1.

### 3.1 Provider Client & Caching (`integrations/radio/explore.py`)

- Pure HTTP `client` injection for unit tests (zero network in `pytest`).
- Register `all.api.radio-browser.info` in `app/services/runtime_metrics.py` under `radio`.
- **In-memory TTL caches** (bounded, thread-safe):
  - Facets (`/countries`, `/languages`, `/tags`): **24 hours** (stale-while-error fallback if Radio Browser is down).
  - Browse Hub (`/hub` shelves): **15 minutes**.
  - Search queries (normalized query tuple): **2 minutes** (LRU cap: 128 entries).
  - Station lookup by UUID (`/byuuid/{uuid}`): **30 minutes** (LRU cap: 512 entries; populated automatically from hub/search results so preview & add rarely need an extra upstream call).
  - Upstream failure cooldown: **60 seconds** for hub/facets so repeated opens do not hammer a down mirror.

### 3.2 Normalized Station DTO

Returned inside `/hub` shelves and `/search` `items`:

```json
{
  "stationuuid": "962cc6df-0601-11e8-ae97-52543be04c81",
  "name": "SomaFM: Groove Salad",
  "country": "United States",
  "country_code": "US",
  "state": "California",
  "language": "English",
  "tags": ["ambient", "downtempo", "electronic"],
  "codec": "AAC",
  "bitrate": 256,
  "hls": false,
  "relay_ready": true,
  "votes": 6150,
  "click_count": 1420,
  "click_trend": 29,
  "homepage_url": "https://somafm.com/groovesalad/",
  "logo_url": "/api/radio/explore/logo/962cc6df-0601-11e8-ae97-52543be04c81",
  "preview_url": "/api/radio/explore/preview/962cc6df-0601-11e8-ae97-52543be04c81",
  "already_added": false,
  "owned_station_id": null
}
```

- `already_added` and `owned_station_id` are computed server-side against `stations.list_stations(...)` by matching normalized `url_resolved` against each owned station's original `stream_url` (or exact case-folded name when URLs differ only by trailing slash/scheme).
- Raw `url` / `url_resolved` / `favicon` are **omitted** from client responses.

### 3.3 HTTP Endpoints (`app/api/radio.py`)

All routes require the existing Librarian session except `/preview/{stationuuid}`? No: macOS `AVPlayer` can either pass the session cookie (or use a short-lived opaque preview token returned in `preview_url`, matching `/radio/stream/{token}` since `AVURLAsset` does not automatically share `URLSession` ephemeral cookies). **Decision:** `GET /api/radio/explore/preview/{stationuuid}` uses a short-lived signed/random in-memory `preview_token` issued by `POST /api/radio/explore/preview` (TTL 15 min, bound to `stationuuid`), so `AVPlayer` streams cleanly without exposing credentials or making `/preview` an open proxy!

| Endpoint | Purpose & Rules |
| --- | --- |
| `GET /api/radio/explore/hub` | Returns `{stats: {stations}, genres: [...], countries: [...], trending: [...], high_bitrate: [...]}`. `genres` = curated genres with cached station counts; `countries` = top 16 countries by working station count; `trending` = top 12 by `clicktrend`; `high_bitrate` = top 8 with `bitrateMin=192`, `hls=0`. |
| `GET /api/radio/explore/facets` | Returns `{genres, countries, languages}` for dropdown pickers (cached 24 h). |
| `GET /api/radio/explore/search` | Query params: `q`, `tag`, `country_code`, `language`, `bitrate_min` (`0`, `128`, `192`), `relay_ready` (bool, default `true`), `sort` (`trend` \| `votes` \| `clicks` \| `bitrate` \| `name` \| `random`), `limit` (1–50, default 30), `offset` (≥ 0). Returns `{items, total_returned, has_more}`. |
| `GET /api/radio/explore/logo/{stationuuid}` | Proxies the station's Radio Browser `favicon` through `safe_fetch.fetch_image` (SSRF-checked on every redirect, 2 MB cap, magic-byte validated, no SVG), cached on disk under `DATA_DIR/radio-explore-logos/` (7-day TTL, max 500 files). Falls back to `tile_png(name, 128)`. |
| `POST /api/radio/explore/preview` | Body: `{stationuuid}`. Resolves `url_resolved`, checks SSRF via `safe_fetch.check_url`, mints a 15-minute in-memory preview token (max 32 active tokens, FIFO eviction), returns `{preview_url: "/radio/preview/{token}", stationuuid}`. Fires an asynchronous Radio Browser click (`GET /json/url/{stationuuid}`, best-effort). |
| `GET /radio/preview/{token}` | Streams audio from the token's `url_resolved` with `safe_fetch.check_url` on every redirect (`follow_redirects=False` loop, max 3 hops), `stream_is_audio` check, `Cache-Control: no-store`. Sets `X-Discair-Icy-Metaint: 1|0`. Does **not** log to `radio.sqlite3` and does **not** scrobble. |
| `POST /api/radio/explore/add` | Body: `{stationuuid, enable_relay: bool = true, auto_tag: bool = true, tags: list[str] = []}`. Validates `url_resolved` with `safe_fetch.check_url`, creates the station in Navidrome (`createInternetRadioStation`), resolves the created `id`, applies cleaned tags (if `auto_tag` and/or `tags`), and enables Librarian relay (`stations.enable`) when `enable_relay` is true, stream is not HLS, and `app_url` is configured. Returns `{station, relay_enabled, relay_note}` (honest message if `app_url` is unset or stream is HLS). |

---

## 4. macOS Visual & Interaction Spec (`discair-macos`)

Reference mockup: [`docs/design/macos-radio-explore/mockups.html`](../design/macos-radio-explore/mockups.html) (hybrid of Browse Hub + fixed Station Details inspector).

### 4.1 Layout & Navigation

- **Segmented control:** Extend `StationsModel.Pane` in `CupertinoStations.swift` from `Stations | Heard` to **`Stations | Explore | Heard`** (`CUSegmented`).
- **Header:**
  - Title: `Radio` (`CU.Font.largeTitle`, `CU.text`).
  - Subtitle: `Explore N+ working stations · Radio Browser` (`CU.Font.body`, `CU.textSecondary`, omitted while loading).
  - Trailing controls: `Surprise me` button (`CapsuleButtonStyle(small: true, outlined: true)`, SF Symbol `dice`) + `CUSegmented`.
- **Unified Filter Bar** (horizontal wrap / single row on ≥ 960 pt, `CU.Space.s` spacing):
  - Search field: capsule (`CU.bgFill`, focus stroke `CU.accent`, placeholder `"Search stations, genres, countries, or languages…"`), 300 ms debounce.
  - Pickers (`Menu` with capsule pill styling): Country (flag + name), Genre (curated list), Quality (`Any quality`, `≥ 128 kbps`, `≥ 192 kbps`), Sort (`Trending`, `Top Voted`, `Bitrate`, `A–Z`).
  - Toggle chip: `Relay-ready` (inverted filter chip style from `CupertinoStations.chips`: `CU.text` ground + `CU.content` label when on; `CU.bgFill` + `CU.textSecondary` when off).
  - `Clear` chip shown only when any filter or search query is active.
- **Two-Column Body** (uses `CupertinoStations.sideBySideWidth = 880` and `panelWidth = 330`, matching the *Stations* tab so switching segments never shifts geometry; below 880 pt the inspector stacks beneath the main column):
  - **Left column — Browse Hub (default, no active search/filter):**
    1. *Browse by Genre* (`CU.Font.eyebrow`): 3-column grid of 6–12 curated genre cards (`64 pt` height, `12 pt` continuous corner radius, white `CU.onMedia` text over accessible dark gradient). Clicking sets the genre filter.
    2. *Browse by Country* (`CU.Font.eyebrow`): wrapped row of country chips (`flag + name + count`). Clicking sets the country filter.
    3. *Trending Worldwide* (`CU.Font.eyebrow`): 2-column grid of station cards (`CU.bgPanel`, `14 pt` radius, `CU.accentTint` + `1.5 pt CU.accent` stroke when selected). Each card has 40 pt logo, name, `LIVE` badge when auditioning, flag + country + codec/bitrate, first 2 tags, `▶`/`■` audition button, and `+ Add`/`✓ Added` button.
    4. *High Bitrate (≥ 192 kbps)* (`CU.Font.eyebrow`): same 2-column card grid.
  - **Left column — Filtered Results (when search, genre, country, or quality filter is active):**
    - Top bar: `← Browse Hub` chip + `N stations` eyebrow.
    - Vertical list (`LazyVStack`, `CU.separator` hairlines, `10 pt` row radius, `CU.accentTint` when selected): 36 pt logo, station name + `PREVIEW` badge, flag + country + tags, right-aligned codec/bitrate + `Relay-ready` / `HLS`, `▶`/`■` audition button, `+ Add`/`✓ Added` button.
    - `Load more` outlined button at bottom when `has_more` is true.
  - **Right column — Fixed Station Details Inspector (`330 pt`, `CUPanel` with `24 pt` radius, `CU.Space.m` padding, `CU.bgPanel`):**
    - Header row: `STATION DETAILS` (`CU.Font.eyebrow`) + `● Online` (`CU.success`).
    - Identity: 56 pt rounded-square logo (`22%` corner ratio), station name (`CU.Font.title3`), flag + country + language (`CU.Font.callout`, `CU.textSecondary`).
    - Clickable `#tag` pills (`CU.bgFillOnPanel`, `CU.textSecondary`); clicking a tag filters by that tag.
    - 2×2 metadata grid (`CU.separator` top rule): Stream (`AAC · 256 kbps`), Community (`▲ 6,150 (+29)`), Relay (`Compatible` in `CU.success` vs `HLS (direct only)` in `CU.textSecondary`), Homepage (opens in default browser via `NSWorkspace.shared.open`).
    - Add options (`CU.separator` top rule):
      - `Enable Librarian relay` toggle (caption: `"Song titles & Download when supported"`, disabled with explanation if station is HLS).
      - `Auto-tag as #<firstTag>` toggle (shown when station has ≥ 1 tag).
    - Action row (equal width): `Audition` / `Stop Preview` (`CapsuleButtonStyle()`) and `+ Add Station` / `✓ Added` (`CapsuleButtonStyle(primary: true)` when not added; `CU.successTint` fill + `CU.success` label when added).
- **Live Preview Bar (`CupertinoPlayerBar`):**
  - Auditioning an Explore station uses `LiveOutput` with a distinct `preview` mode:
    - Shows `PREVIEW` badge (same style as `LIVE`), station logo, station name, `"<flag> <country> · <codec> <bitrate> kbps · Auditioning"`, an inline `+ Add to My Stations` button, and a Stop button.
    - Does **not** modify the library queue, does **not** poll `/api/radio/stations/{id}/now`, and does **not** show a Download button.
    - Starting any library song or owned station stops the preview cleanly.

### 4.2 Color Tokens (Cupertino Day & Night)

Views **only** reference `CU.*` roles from `CupertinoPalette.swift` (zero hex literals in SwiftUI views).

| Role | Swift Token | Day Hex | Night Hex | Usage in Explore |
| --- | --- | --- | --- | --- |
| Content ground | `CU.content` | `#FFFFFF` | `#0B0B0D` | Page background, inverted chip text |
| Panel ground | `CU.bgPanel` | `#F5F5F7` | `#151518` | Station Details inspector, hub station cards |
| Neutral fill | `CU.bgFill` | `#ECECF0` | `#202025` | Search capsule, pickers, inactive filter chips |
| Fill on panel | `CU.bgFillOnPanel` | `#E6E6EB` | `#26262B` | `#tag` pills and secondary buttons inside inspector |
| Primary text | `CU.text` | `#1D1D1F` | `#F2F2F4` | Titles, station names, active filter chip ground |
| Secondary text | `CU.textSecondary` | `#636368` | `#9E9EA7` | Subtitles, metadata values, inactive chips |
| Tertiary text | `CU.textTertiary` | `#8E8E93` | `#6E6E78` | Metadata field captions, decorative icons |
| Separator | `CU.separator` | `#E5E5EA` | `#27272C` | Row dividers, inspector section rules |
| Strong separator | `CU.separatorStrong` | `#D1D1D6` | `#3A3A41` | Outlined capsule button strokes (`Surprise me`) |
| Accent | `CU.accent` | `#D61F4A` | `#FF7A8F` | `+ Add Station` primary button, selected card stroke, `LIVE`/`PREVIEW` badge |
| Accent tint | `CU.accentTint` | `#FCE8EC` | `#33202A` | Selected row / selected card background |
| On accent | `CU.onAccent` | `#FFFFFF` | `#0B0B0D` | Primary button label |
| Success / tint | `CU.success` / `CU.successTint` | `#187A48` / `#E6F4EC` | `#47C285` / `#16291F` | `✓ Added` state, `● Online`, `Compatible` relay status |
| Danger | `CU.danger` | `#B3261E` | `#FF7B72` | Honest error banners |

Genre cards use curated dark gradients with `CU.onMedia` (`#FFFFFF`) text, verified at ≥ 4.5:1 contrast in both Day and Night modes.

### 4.3 Typography (`CU.Font.*`, SF Pro)

| Element | Token | Size / Line / Weight | Tracking |
| --- | --- | --- | --- |
| Page title (`Radio`) | `CU.Font.largeTitle` | 34 / 40 / Bold | -0.4 |
| Inspector station name | `CU.Font.title3` | 17 / 24 / Semibold | -0.1 |
| Station row / card name | `CU.Font.headline` | 13 / 20 / Semibold | 0 |
| Subtitle, empty/error states | `CU.Font.body` | 13 / 20 / Regular | 0 |
| Filter chips, metadata, secondary lines | `CU.Font.callout` | 12 / 18 / Regular | 0 |
| Bitrate/codec tags, helper captions | `CU.Font.caption` | 11 / 16 / Regular | 0 |
| Section headers (`BROWSE BY GENRE`, `STATION DETAILS`) | `CU.Font.eyebrow` | 11 / 16 / Bold (uppercase) | +0.66 |

### 4.4 Icons (SF Symbols)

Use `CU.Icon.row()` (16 pt) in rows/headers and `CU.Icon.small()` (12 pt) in capsule buttons and chips.

| Control | SF Symbol |
| --- | --- |
| Search field | `magnifyingglass` |
| Surprise me | `dice` |
| Audition / Play | `play.fill` |
| Stop preview | `stop.fill` |
| Add station | `plus` |
| Added confirmation | `checkmark` |
| Relay-ready chip | `antenna.radiowaves.left.and.right` |
| Clear / Dismiss filter | `xmark` |
| Back to Browse Hub | `chevron.left` |
| Open station homepage | `arrow.up.right.square` |
| Error / Unreachable state | `exclamationmark.triangle` |

### 4.5 Spacing, Accessibility & Motion

- **Spacing scale:** `CU.Space` only (`xs = 4`, `s = 8`, `m = 16`, `l = 24`, `xl = 32`).
- **Motion:** Zero continuous or looping SwiftUI animations (hard rule). Transitions respect `accessibilityReduceMotion`.
- **Keyboard & VoiceOver:** Every card, row, filter chip, toggle, and button has a spoken label and state; arrow keys move selection in the filtered list and `Return` auditions the selected station.
- **Honest states:** Distinct text + icon states for loading (`"Loading radio directory…"`), empty search (`"No stations match these filters."` + `Clear`), directory unreachable (`"Could not reach Radio Browser."` + `Try again`), preview failure (`"Could not connect to this stream."`), and partial add (`"Added to Navidrome. Relay was not enabled because the app address is not set."`).

---

## 5. Scoped PR Implementation Steps

Each slice is one focused PR with targeted tests only (never the full suite).

| Slice | Repo | Scope | Focused Tests |
| --- | --- | --- | --- |
| **ER-1** | `navi-librarian` | Add `integrations/radio/explore.py` (Radio Browser client, curated genres, tag normalization, `relay_ready` rule, bounded TTL caches, `runtime_metrics.py` registration) and update `docs/ARCHITECTURE.md`. | `pytest tests/test_radio_explore.py` |
| **ER-2** | `navi-librarian` | Add Explore routes to `app/api/radio.py` (`/hub`, `/facets`, `/search`, `/logo/{uuid}`, `POST /explore/preview`, `GET /radio/preview/{token}`, `POST /explore/add`), SSRF redirect tests, and contract JSON fixtures. | `pytest tests/test_api_radio_explore.py` |
| **ER-3** | `discair-macos` | Add Swift DTOs and `LibrarianClient` Explore methods (`Sources/DiscairLibrarian/RadioExplore.swift`), vendor the ER-2 fixtures in `Tests/Fixtures/`. | `swift test --filter RadioExploreClientTests` |
| **ER-4** | `discair-macos` | Add `RadioExploreModel` (`Sources/DiscairUI/Model/RadioExploreModel.swift`): hub loading, debounced search, filter state, Surprise me, optimistic `already_added` sync with `StationsModel`, request cancellation. | `swift test --filter RadioExploreModelTests` |
| **ER-5** | `discair-macos` | Build `CupertinoRadioExplore.swift` (Browse Hub shelves, Filtered Results list, fixed 330 pt Station Details inspector, filter bar) and add the `Explore` segment to `CupertinoStations.swift`. Day & Night screenshot tests. | `swift test --filter RadioExploreUITests` |
| **ER-6** | `discair-macos` + docs | Wire live Preview auditioning through `PlayerModel` / `CupertinoPlayerBar` (`PREVIEW` badge, `+ Add to My Stations` action, clean stop on switch, honest failure text). Update `RADIO_PLAYBACK_CONTRACT.md` to mark idea 9 implemented. | `swift test --filter RadioExplorePlaybackTests` |

---

## 6. Owner Verification Checklist (Post-Deployment)

- Browse Hub loads in Cupertino Day and Night with genre counts, country chips, trending cards, and high-bitrate cards.
- Clicking a genre card, country chip, or `#tag` switches cleanly to Filtered Results while keeping the 330 pt Station Details inspector anchored on the right.
- `Audition` plays a station in the bottom `PREVIEW` bar without modifying the queue, logging to Heard, or scrobbling.
- `+ Add Station` with relay enabled creates the station in Navidrome, switches it to `✓ Added`, and makes it playable with live titles on the `Stations` tab.
- A simulated Radio Browser outage shows an honest retryable message without affecting owned stations.
