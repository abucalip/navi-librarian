# Genres tab and Genre page (macOS, Cupertino)

Status: proposed by the owner 2026-12-07, not started. Mockups: [`docs/design/macos-genres/mockups.html`](../design/macos-genres/mockups.html) (open locally; covers are sample art in `art/` for review only, never shipped or requested at runtime).

![Genres tab and Genre page mockups](../design/macos-genres/mockups.png)

## Goal

1. **Genres tab** (Library › Genres, today a plain unclickable list in `CupertinoLibraryGenres`, `discair-macos/Sources/DiscairUI/Themes/Cupertino/CupertinoLibraryBrowse.swift`): a "Your top genres" artwork section, then the full list. Every genre opens a Genre page.
2. **Genre page**: new Cupertino screen showing the genre's artists and albums from `GET /api/genres/{tag}` (the same payload the Android Index theme renders).

Cupertino only. Zine Spread keeps its current behaviour until its own slice.

## What exists

| Need | Source | State |
|---|---|---|
| All genres + counts | `GET /api/library/genres` → `{items:[{name, tag, album_count, song_count}]}` (SERVER_V2_CONTRACT) | Built; macOS calls it (`client.libraryGenres()`). |
| Genre page | `GET /api/genres/{tag}` (SEARCH_CONTRACT 3.4): `capabilities`, `sections.artists`, `sections.albums`, `done`; items carry `owned`, `id`, `key`, `name`, album `artist`, `artist_key`, `year`, `release_group_mbid`; owned first, ≤30 unowned per section | Built; Android uses it (`GenreScreen.kt`, `IndexGenre.kt`). Not in the macOS client. |
| Most-listened genres | `GET /api/insights/taste` → `profiles[].windows.{recent,mid,all_time}.dimensions.genre` = ranked `{value, count, share}`, with `low_sample` flags | Built; macOS reads it in `InsightsModel`. |
| Covers | `GET /api/owned/artwork/{cover_id}?size=` | Built. Genre list items have **no** cover ids. |

## Gaps (server)

**S1 — cover ids on the genre list (small, required for artwork).** Add `cover_ids` (up to 9 owned album ids, most played first, then newest) to each item of `GET /api/library/genres`. New module `app/services/genre_covers.py` (D-016: nothing added to `navidrome_server.py`), built from the owned index; no provider calls. Missing → `[]`. Update SERVER_V2_CONTRACT, ARCHITECTURE row, fixture, and a direct-import test (ordering, cap, empty genre, unknown tag).

**S2 — artwork on genre page items (optional).** Owned album items already carry `id` usable as `cover_id`. Owned artists need a cover: add `cover_id` (the artist's most played owned album in that tag) to owned artist items. Unowned items stay text-and-placeholder (no runtime third-party art; Cover Art Archive only if the server already proxies it).

Everything else (description, related genres) is **out of scope**: the mockup shows them as optional; drop them unless the server gains a source. Listed as dropped in the PR.

## Top-genre ranking (client rule, no new endpoint)

- Map the taste profile's genre dimension to library tags with the server's normalization rule (lower case, single spaces). Keep only values that exist in `/api/library/genres`.
- Period control: **Recent / Mid / All time** = `recent` / `mid` / `all_time` windows. Use the server's window names, not "4 weeks / 6 months" (the mockup labels are illustrative).
- Show the top 5 by `count`. Stat line: "N plays · M albums". A `low_sample` window shows the tiles with a caption "Few listens in this period" (honest state, contract rule).
- No taste data (no ListenBrainz, empty profile): fall back to top 5 by `album_count`, section title "Biggest genres". Never invent play counts.

## Design spec (Cupertino tokens, `CupertinoTheme.swift`)

Use only `CU.*` tokens: spacing `CU.Space` (4/8/16/24/32), fonts `CU.Font` roles, colours `CU.text`, `CU.textSecondary`, `CU.accent`, `CU.separator`, `CU.bgFill`. Light and night palettes both apply. No looping motion (workflow rule).

### Genres tab

- Header unchanged (Library large title, segmented control, filter field).
- **Section header** "Your top genres": `CU.Font.title2` (20/24 bold, −0.2). Period control trailing: Cupertino segmented control (`segmentHeight` 24, `trackRadius` 8).
- **Hero grid**: 3 columns 2:1:1, two rows of 168 pt, gap `CU.Space.m` (16). Tile #1 spans both rows. Tile corner radius 12 (`CU.Shell.rowRadius`), continuous. Inner covers have no radius (clipped by the tile).
  - Mosaic: tile #1 3×3 covers, others 2×2, from `cover_ids` via `/api/owned/artwork/{id}?size=thumb` (tile #1 uses display size). Fewer covers than cells → repeat; none → `CU.artwork(hue:)` gradient from the genre name hue (`LibraryModel.hue(for:)`).
  - Scrim: linear gradient `CU.shadowInk` 0 → 0.75 from 35 % height to bottom.
  - Text in `CU.onMedia`, leading/bottom inset `CU.Space.m`: eyebrow "#1 · 1,284 PLAYS" (`CU.Font.eyebrow`, 11 bold caps, +0.66), name `CU.title(34)` on tile #1 / `CU.Font.title1` (24) on others, stat line `CU.Font.callout` at 0.85 opacity.
  - Hover: a 32 pt white circular Play button bottom-trailing that shuffles the genre's owned songs through the existing queue actions. Click anywhere else → Genre page. No hover animation beyond the system highlight.
- **All genres** header: `CU.Font.title2` + count in `CU.Font.body` `textSecondary`; sort segmented control trailing: **A–Z / Most albums / Most played** (Most played hidden without taste data).
- A–Z jump strip: `CU.Font.caption` semibold, `textSecondary`, current letter `CU.accent`; click scrolls (`ScrollViewReader`).
- **Row** (height 40, padding vertical `CU.Space.s`, separator `CU.separator` hairline): three stacked 28 pt covers (radius 4 = `chipRadius`, −8 pt overlap, 2 pt `CU.content` ring), name `CU.Font.body` medium, size bar 88×4 (`CU.bgFill` track, `CU.accent` at 0.6 fill, width ∝ album_count / max), counts `CU.Font.body` `textSecondary` ("1 album" singular fix: today it says "1 albums"), chevron `CU.Icon.small` `textTertiary`. Hover ground `CU.bgFill`; whole row is a button with a VoiceOver label "Jazz, 48 albums, 612 songs".
- **Junk tags**: tags whose name has no letter, or is wrapped in brackets/leading punctuation, go into a closed "Other tags (N)" disclosure at the end. Pure function `GenreListRules.isJunk(_:)` with tests.
- Filter field filters both the hero (hidden while filtering) and the list.
- States: loading (`ProgressView` small), failure (`CUErrorLine` + Try again), not connected (existing text), empty filter ("No genres match.").

### Genre page (`Screen.genre`, tag in `AppState.selectedGenre`)

- **Hero banner**: full width under the toolbar like the Artist banner, height 260, shrinking with scroll the same way (`CupertinoArtist` banner rules). Mosaic 6×2 of owned album covers from the page's albums; scrim leading → trailing `shadowInk` 0.85 → 0.15.
  - Eyebrow "GENRE" (`CU.Font.eyebrow`), name `CU.title(60)` bold (Artist page size), stat line "48 albums · 612 songs · 31 artists" `CU.Font.callout`.
  - Buttons: Play (accent capsule) and Shuffle (translucent white capsule), same components as the Artist page; both queue the owned albums' songs. Radio is dropped (no genre radio source).
  - Back: existing navigation back; breadcrumb not needed.
- **Top artists**: `CU.Font.title2` header, "See all N" trailing in `CU.accent` (expands in place). Horizontal row of up to 7 circles, 120 pt, gap `CU.Space.m`; name `CU.Font.headline`, caption "9 albums" or "Not in library" `CU.Font.caption` `textSecondary`. Unowned: cover desaturated at 0.45 opacity plus the text label (state differs by more than colour). Owned click → Artist page; unowned → existing discovery artist preview if present, else not clickable.
- **Albums**: header with two segmented controls: **In library / All** and **Popular / Year / A–Z** (Popular = server order). Adaptive grid, min 160 pt tiles, gap `CU.Space.m`; cover radius 8, title `CU.Font.headline`, "Artist · Year" `CU.Font.callout` `textSecondary`. Unowned: dimmed cover + "Not in library" chip (`CUChip` style, `onMediaBackgroundOpacity`), and Get / Save / Not for me as text buttons on hover/context menu (existing actions keyed by `release_group_mbid`). Discogs-sourced items show their `attribution` caption.
- **Partial pages**: if `done.partial`, a one-line caption under the albums header "Some sources did not answer in time" with Retry. `source_disabled` is silent.
- SSE not needed: use the JSON form.

## Slices

1. **Server S1** (navi-librarian PR): `cover_ids` on `/api/library/genres` (+ S2 artist `cover_id`). Contract, ARCHITECTURE row, fixture, tests.
2. **macOS client + model** (discair-macos PR): `LibrarianClient.genre(tag:)` decoding the 3.4 envelope against a recorded fixture; `GenreModel` (load, filters, sort, partial); `GenreListRules` (junk tags, top-genre mapping, fallback). Unit tests only.
3. **Genre page UI**: `Screen.genre`, `CupertinoGenre.swift`, navigation from the existing list rows (rows become clickable first, so the page is usable before the redesign). Screenshot test day + night.
4. **Genres tab redesign**: hero grid + new rows + A–Z + Other tags in `CupertinoLibraryGenres` (split into `CupertinoGenresTab.swift` if it passes ~300 lines). Screenshot test day + night, with and without taste data.
5. Docs: `DESIGN.md` slice notes, MACOS_CLIENT_CONTRACT row; list dropped mockup elements (description, related chips, period labels).

## Tests

- Server: `pytest tests/test_genre_covers.py` (new) and the library genres route test.
- macOS: `swift test --filter 'GenreModelTests|GenreListRulesTests|LibrarianClientGenreTests'` plus the Cupertino screenshot tests for the two screens (`scripts/select-tests.sh`).
- Manual: live library check that tags with slashes and brackets open the right page (URL-encoding), and that a 400-genre list scrolls without stutter (lazy stacks).

## Risks

- Taste genre values are ListenBrainz/MusicBrainz tags, library genres are Navidrome tags; matching may be sparse. The fallback keeps the hero filled; report the match rate in the slice 4 PR.
- 9 covers × 5 tiles + 3 per row: load thumbs lazily through the existing artwork cache only.
