# Artists tab redesign (macOS, Cupertino)

Status: proposed by the owner 2026-12-07, not started. Mockup: [`docs/design/macos-artists/mockup.html`](../design/macos-artists/mockup.html) (open locally; initials stand in for artist portraits).

![Artists tab redesign mockup](../design/macos-artists/mockup.png)

## Goal

Redesign **Library › Artists** (today a plain A–Z text grid in `CupertinoArtistsIndex`, `discair-macos/Sources/DiscairUI/Themes/Cupertino/CupertinoArtists.swift`) so it is as rich and informative as the redesigned **Genres** tab (`docs/plans/genrestab.md`), while staying visually distinct from it:

- **Genres** = square album-cover mosaics in a 5-tile bento grid + single-column rows.
- **Artists** = **circular portraits** in a spotlight + ranked leaderboard ("On repeat"), a horizontal "Recently listened" portrait strip, a "Rediscover" shelf, and a dense two-column portrait index.

Cupertino only. Every artist item opens the existing Artist page (`Screen.artist`).

## What exists

| Need | Source | State |
|---|---|---|
| All artists + album counts | `GET /api/library/artists` (`q`, `sort`: `name` \| `album_count` \| `added`, `order`, `cursor`, `limit`) | Built; macOS calls `client.libraryArtists(...)`. |
| Artist portraits | `GET /api/library/artists/{artist_id}/portrait` | Built. |
| Artist page & radio | `Screen.artist` (`CupertinoArtist.swift`), `GET /api/artist-radio` | Built. |
| Listening-taste profiles | `GET /api/insights/taste` → `profiles.windows.{recent,mid,all_time}` | Built; currently tracks `genre`, `era`, `area`, `label`, `collaborator` — **not `artist`**. |
| Recent / last-played artists | None | Missing. |
| Sort artists by play count | None (`ARTIST_SORTS` = `name`, `album_count`, `added`) | Missing. |

## Gaps (server)

All new server logic goes in new modules (D-016: nothing added to `navidrome_server.py`). No new external provider calls; everything reads the saved ListenBrainz listens and owned library index.

**S1 — `artist` dimension on taste windows (required for *On repeat*).**
- Add `"artist"` to the taste window dimensions built during `POST /api/insights/taste/refresh` (from the ListenBrainz listens already loaded).
- Each window (`recent`, `mid`, `all_time`) exposes `dimensions.artist`: ranked `[{value, count, share}]`, plus `attributed.artist` and `dimension_low_sample.artist` using the existing sample thresholds.
- Update `SERVER_V2_CONTRACT.md`, `docs/ARCHITECTURE.md` (if a new helper module is added), taste fixtures, and direct-import tests.

**S2 — `GET /api/insights/artists/recent` (required for *Recently listened* and *Rediscover*).**
- New read-only route module `app/api/artist_insights.py` + body builder `intelligence/api/artist_insights.py` (D-016). Authenticated like every `/api` route.
- Reads saved listens / artist stats from the insights store (never fetches or computes on request).
- Response shape:
  ```json
  {
    "recent": [
      {"artist": "Adele", "artist_id": "ar-1", "last_listened_at": "2026-12-07T14:00:00Z", "listens_7d": 12}
    ],
    "rediscover": [
      {"artist": "Aïwa", "artist_id": "ar-9", "all_time_count": 84, "last_listened_at": "2026-04-12T19:30:00Z"}
    ],
    "data_version": "..."
  }
  ```
- `recent`: up to 20 distinct owned artists ordered by `last_listened_at` descending.
- `rediscover`: up to 8 owned artists with high `all_time` play count whose `last_listened_at` is older than 180 days.
- Missing taste/listens data → `{"recent": [], "rediscover": [], "data_version": null}` (200, never 502).
- Update `SERVER_V2_CONTRACT.md`, `docs/ARCHITECTURE.md`, fixture, and unit tests.

**S3 — `play_count` sort on `GET /api/library/artists` (required for *Most played*).**
- Add `"play_count": "desc"` to `ARTIST_SORTS` in `discovery/search/query.py` and expose optional `play_count` (int, default `0`) on artist index items joined from the saved `all_time` taste profile.
- Tie-break: `play_count` desc, then `name` asc.
- Update `SERVER_V2_CONTRACT.md` and `tests/test_library_artists.py` (or equivalent).

## Client ranking & fallback rules (`ArtistListRules`, pure model)

- **Period control:** **Recent / Mid / All time** maps 1:1 to the server's `recent` / `mid` / `all_time` taste windows (never hardcode "4 weeks / 6 months").
- **Matching:** match `dimensions.artist` entries to owned artists using the same case-insensitive / normalized key rule as `GenreListRules`. Keep only owned artists in the hero.
- **On repeat:** top 7 owned artists by `count` — #1 in the spotlight card, #2–#7 in the ranked bar list.
  - If the selected window has `low_sample` or `dimension_low_sample["artist"]`, still show the section with a muted caption `"Few listens in this period"` (contract honesty rule).
  - **Fallback (no taste data):** title becomes `"Most albums in your library"`, ranked by `album_count` (no play counts or percentages shown).
- **Recently listened:** show up to 12 artists in the horizontal strip with relative timestamps (`"2h ago"`, `"today"`, `"yesterday"`, `"3 days"`, `"last week"`). Hidden when `recent` is empty.
- **Rediscover:** show up to 6 artist chips. Hidden when `rediscover` is empty.
- **All artists:** sort options **A–Z / Most albums / Most played / Added** (`Most played` hidden when no taste data). Played-in-window dot (`●`) shown next to artists present in the selected taste window.
- **Filtering:** typing in the Library `Filter artists` field hides the top three sections (*On repeat*, *Recently listened*, *Rediscover*) and filters *All artists* live.

## Cupertino theme specs (`CupertinoTheme.swift` & `CupertinoPalette.swift`)

All views must use `CU.*` tokens only — **zero hardcoded colour literals**, so both **Day** and **Night** modes and custom accent hues work automatically.

### Palette reference

| Token | Day (`CUPalette.day`) | Night (`CUPalette.night`) | Use |
|---|---|---|---|
| `CU.content` | `#FFFFFF` | `#0B0B0D` | Main scroll view background |
| `CU.bgPanel` | `#F5F5F7` | `#151518` | Rediscover shelf background |
| `CU.bgFill` | `#ECECF0` | `#202025` | Segmented track, bar track, row hover ground |
| `CU.text` | `#1D1D1F` | `#F2F2F4` | Primary labels, artist names |
| `CU.textSecondary` | `#636368` | `#9E9EA7` | Counts, timestamps, subtitles |
| `CU.textTertiary` | `#8E8E93` | `#6E6E78` | Decorative icons/chevrons only |
| `CU.separator` | `#E5E5EA` | `#27272C` | Hairline row dividers |
| `CU.accent` | `#D61F4A` (default) | `#FF7A8F` (default) | Ranks, play bars, active A–Z letter, played dot, "See all" |
| `CU.onAccent` | `#FFFFFF` | `#0B0B0D` | Primary button label on accent fill |
| `CU.onMedia` | `#FFFFFF` | `#FFFFFF` | Text & buttons over spotlight portrait/wash |
| `CU.shadowInk` | `#000000` | `#000000` | Scrims & subtle portrait shadows (with opacity) |

### Typography (`CU.Font` roles) & spacing (`CU.Space`)

- **Spacing scale (strict):** `xs` 4 · `s` 8 · `m` 16 · `l` 24 · `xl` 32. Page horizontal padding: `CU.Space.xl` (32 pt). Bottom clearance: `.pageBottomClearance()` (32 pt or pipeline dock height).
- **Type roles:**
  - `CU.Font.title1` (24/32 bold, −0.3) — spotlight artist name (or `CU.title(30)` if short)
  - `CU.Font.title2` (20/24 bold, −0.2) — section headers ("On repeat", "Recently listened", "All artists") and A–Z section letters
  - `CU.Font.headline` (13/20 semibold, 0) — leaderboard artist names, Rediscover title
  - `CU.Font.body` (13/20 regular, 0) — index artist names, list counts
  - `CU.Font.callout` (12/18 regular, 0) — spotlight stat line, carousel artist names, Rediscover subtitle
  - `CU.Font.caption` (11/16 regular, 0) — relative timestamps, A–Z jump strip (`weighted(.semibold)`)
  - `CU.Font.eyebrow` (11/16 bold caps, +0.66) — `"#1 · ON REPEAT"`
- **Motion rule:** no looping SwiftUI animations (`TimelineView(.animation)`, `.repeatForever`, repeating symbol effects). Hover uses system highlight or static `CU.bgFill` ground only.

### Section-by-section layout spec

1. **Header:** unchanged (`CupertinoLibrary` header: `Library` large title, tab segmented control, `Filter artists` search field).
2. **On repeat (Hero):**
   - Section header: `"On repeat"` (`CU.Font.title2`, `CU.text`) + trailing `CUSegmented` (`Recent` / `Mid` / `All time`).
   - Two-column `HStack(alignment: .top, spacing: CU.Space.l)`:
     - **Spotlight card (#1):** width ~420 pt (or 40% of available width, min 340 pt), height 288 pt, corner radius `CU.Shell.rowRadius` (12 pt, continuous). Background: artist portrait hue wash via `CU.artwork(hue:saturation:brightness:)` + `CU.shadowInk.opacity(0.45)` scrim. Inside (`padding(CU.Space.l)`):
       - Circular portrait: 112 pt diameter, `Circle()` clip, 2 pt `CU.onMedia.opacity(0.35)` ring. Fallback when no portrait: `CU.artwork(hue:)` circle with initials.
       - Eyebrow `"#1 · ON REPEAT"` (`CU.Font.eyebrow`, `CU.onMedia.opacity(0.85)`).
       - Artist name (`CU.Font.title1`, `CU.onMedia`, lineLimit 1).
       - Stat line `"341 plays · 18% of your listening"` (`CU.Font.callout`, `CU.onMedia.opacity(0.85)`, `.monospacedDigit()`).
       - Action buttons (`HStack(spacing: CU.Space.s)`): `Play` (`CapsuleButtonStyle(small: true)`, `CU.onMedia` bg / dark ink or accent) and `Artist radio` (`CapsuleButtonStyle(small: true, outlined: true)` over media). Clicking card opens Artist page.
     - **Ranked leaderboard (#2–#7):** `VStack(spacing: CU.Space.s)` aligned to spotlight height. Each row (height 40 pt, hover `CU.bgFill`, radius `CU.Space.s`):
       - Rank number (`2`–`7`): width 18 pt, `CU.Font.headline`, `CU.accent`, `.monospacedDigit()`.
       - Circular portrait: 36 pt diameter.
       - Artist name: width 150 pt, `CU.Font.headline`, `CU.text`, lineLimit 1.
       - Play bar: flexible width, height 6 pt, capsule track `CU.bgFill`, fill `CU.accent` (width ∝ `count / maxRank2Count`).
       - Play count: width 68 pt trailing, `CU.Font.callout`, `CU.textSecondary`, `.monospacedDigit()`.
3. **Recently listened:**
   - Section header: `"Recently listened"` (`CU.Font.title2`) + trailing `"See all"` button (`CU.Font.callout`, `CU.accent`, expands inline grid or jumps to recent list).
   - Horizontal `ScrollView(.horizontal, showsIndicators: false)` with `LazyHStack(spacing: CU.Space.m)`:
     - Each item (width 84 pt): 72 pt circular portrait + 1-line artist name (`CU.Font.callout`, `CU.text`) + relative time (`CU.Font.caption`, `CU.textSecondary`).
4. **Rediscover strip:**
   - Rounded container (`CU.bgPanel`, corner radius `CU.Shell.rowRadius`, `padding(CU.Space.m)`).
   - Leading stack: `"Rediscover"` (`CU.Font.headline`, `CU.text`) + `"Loved all-time, quiet for 6+ months"` (`CU.Font.callout`, `CU.textSecondary`).
   - Trailing wrapping / horizontal row of chips (`CU.content` pill, `Circle` 28 pt portrait + name `CU.Font.body`, `padding(.trailing, CU.Space.m)`). Click opens Artist page.
5. **All artists:**
   - Section header: `"All artists"` (`CU.Font.title2`) + total count (`CU.Font.body`, `CU.textSecondary`, `.monospacedDigit()`) + trailing `CUSegmented` (`A–Z` / `Most albums` / `Most played` / `Added`).
   - A–Z jump strip: `CU.Font.caption.weighted(.semibold)`, `CU.textSecondary`, active letter `CU.accent`; clicking scrolls via `ScrollViewReader` (only shown when sorted A–Z).
   - Two-column `LazyVGrid` (`[GridItem(.flexible(), spacing: CU.Space.l), GridItem(.flexible(), spacing: CU.Space.l)]`):
     - Letter header (`CU.Font.title2`, `CU.accent`, `.accessibilityAddTraits(.isHeader)`).
     - Row (height 40 pt, bottom `CU.separator` hairline, hover `CU.bgFill`): 28 pt circular portrait, artist name (`CU.Font.body`, `CU.text`, lineLimit 1), optional 6 pt `CU.accent` dot if played in selected window, trailing album count (`"1 album"` / `"3 albums"`, `CU.Font.callout`, `CU.textSecondary`, `.monospacedDigit()`).
6. **States:** loading (`ProgressView` small), error (`CUErrorLine` + Try again), empty filter (`"No artists match."`), VoiceOver labels on every row/card (`"Thelonious Monk, #1 on repeat, 341 plays"`).

## Slices

1. **Server S1** (`navi-librarian` PR): add `artist` dimension to taste windows, contract, fixtures, tests.
2. **Server S2 + S3** (`navi-librarian` PR): `GET /api/insights/artists/recent` + `play_count` sort on `/api/library/artists`. Contract, ARCHITECTURE row, fixtures, tests.
3. **macOS client + model** (`discair-macos` PR): decode `artist` dimension & `/api/insights/artists/recent` in `DiscairLibrarian`; add `ArtistListRules.swift` (ranking, fallback, relative time, rediscover filtering) with unit tests.
4. **macOS Artists tab UI** (`discair-macos` PR): build `CupertinoArtistsTab.swift` (replacing `CupertinoArtistsIndex` in `CupertinoLibrary`), wire Play & Artist radio actions, add Day + Night screenshot tests (with and without taste data).
5. **Docs**: update `MACOS_CLIENT_CONTRACT.md` and `docs/ACTIVE_WORK.md`.

## Tests

- **Server:** `pytest tests/test_taste_artist_dimension.py`, `pytest tests/test_artist_insights.py`, and the `/api/library/artists` route tests.
- **macOS:** `swift test --filter 'ArtistListRulesTests|LibrarianClientArtistInsightsTests'` plus Cupertino screenshot tests for Day and Night modes.
- **Manual:** verify portrait lazy-loading on a 1,000+ artist library without scroll stutter, and verify fallback mode when ListenBrainz is not configured.

## Risks

- **Artist name matching:** ListenBrainz artist names may differ slightly from Navidrome tags (diacritics, `"feat."`). Normalize with the existing server/client music key helper and fall back cleanly to `album_count` when match rate is sparse.
- **Portrait loading:** 1,000+ rows with 28 pt portraits must load lazily through the existing image cache with cancellation on scroll-out.
