# Glass: the macOS redesign

Status: design and the three additions accepted by the owner on 2026-12-22. No code yet. **Next: slice 1** (in `discair-macos`) in a new session. Server slice F1 can run at any time before F2.

This is the only maintained copy of the plan and checklist. The code is in [`abucalip/discair-macos`](https://github.com/abucalip/discair-macos), except F1, which is in this repository. File paths below are in `discair-macos` unless marked **server**.

The owner asked for native macOS material (tinted glass), different from and more polished than Cupertino, with **every current feature kept**. Neobrutalist looks (flat colour blocks, edge-to-edge tiles, heavy condensed type) were rejected.

- Mockups: [`../design/macos-glass/`](../design/macos-glass/). They set composition and emphasis. Names, counts, credits and covers in them are samples.
- Feature list: [`GLASS_MACOS_CHECKLIST.md`](GLASS_MACOS_CHECKLIST.md). **A slice is finished only when every line with its number is ticked.**

## Rules

1. **A second theme, not a rewrite.** Add `ThemeID.glass` beside Cupertino, chosen in Settings › Appearance. Cupertino stays the default and stays working until the owner accepts slice 10.
2. **Models do not change**, except for the three additions below. Otherwise only views and theme tokens; a slice that needs another model or request stops and asks the owner.
3. **Shared views.** The views in `Chrome/` read `CU` tokens directly. Slice 1 makes those tokens follow the active theme, so shared sheets are restyled and not copied. Copy a view only when its layout differs.
4. **Glass is for controls.** Sidebar, toolbar, player, inspectors, sheets and widgets. Long text and track lists sit on a plain tinted ground. Neighbouring glass goes in one `GlassEffectContainer`; do not stack glass on glass.
5. **Colour comes from the cover.** The page's cover, else the playing cover. Text contrast is at least 4.5:1 over the lightest and darkest covers, with tests. Reduce Transparency gives an opaque ground.
6. **Motion.** No looping SwiftUI motion. The disc turns with the existing Core Animation layer. Blurred backdrops are rendered once per cover, never blurred live. Reduce Motion holds the disc still and cross-fades Cover Flow.
7. **Nothing appears without data.** No Booklet button without a booklet, no Paths button without paths, no disc image that is not the album's.
8. **Keyboard and VoiceOver** stay at least as good as today. Every icon button has a label and a tooltip.

## The frame

- **Sidebar** (212 pt, collapses to icons): Search, Home, Library, Radio, Discover, then Pinned, then the download row and Settings. The download row is always there and opens Downloads.
- **Pinned**: Radio Gems first. Everything else there is added by the owner (see Additions).
- **Player** (68 pt capsule, floating): disc, song, shuffle, previous, play, next, repeat, the lyric or fact line, time, favourite, Booklet, Up next, volume, More. The cover's colour fills it to show progress; click or drag the fill to seek. More holds the sleep timer, equaliser, quality, crossfade and the lyric and fact switches. When an inspector narrows it, the lyric or fact line goes first, then shuffle and repeat move into More.
- **Toolbar**: Back and Forward, page controls in the middle, page actions and the services status at the end.

## Slices, one PR each

| # | Slice | Mockup |
| --- | --- | --- |
| 1 | Theme switch, tokens, backdrop, sidebar, toolbar, player capsule, notices. **CPU gate below.** Pages show their Cupertino content inside the new frame. | Home |
| 2 | Now Playing for songs and radio, disc, lyrics, booklet reader, Up next | Now, Booklet |
| 3 | Home: Cover Flow, shelves and every current Home section | Home, HomeLight |
| 4 | Album page with its five tabs, Where it leads, Paths sheet (album and artist) | Album, Paths, PathsArtist |
| 5 | Artist page, Explore Further, identity and photo sheets, artist radio and mixes | Artist |
| 6 | Library: albums, artists, songs, genres, playlists, history, Quick Look, Columns | Library |
| 7 | Radio: stations, Explore, Heard | Radio |
| 8 | Discover widgets and the pages behind them, then the Connections polish | Discover, Connections, Credits |
| 9 | Search, Settings, Downloads, metadata tools, equaliser, mini player, menu bar, widget | Search, Settings |
| 10 | Checklist audit on the running app, then the owner decides on the default theme and on removing Cupertino | all |

| F1 | **Server:** song favourites. No interface. | none |
| F2 | Song favourites on the Mac. Needs F1 merged and running on the server. | Home, Now |

Slices 2 to 9 depend only on slice 1, so their order can change. Pins ship in slice 1, Quick Look and the size slider in slice 6. F2 can follow F1 once slices 1 and 2 are in; until then the heart is left out, not drawn disabled.

### CPU gate (slice 1)

Measure with `scripts/perf/macos_cheap.sh`, playing music, on at least Home, Album and Library, Cupertino against Glass on the same build and window size. Record both sets of figures in the PR. If Glass costs clearly more, reduce blur area and glass layers first. The owner decides whether to go on.

### Connections

Keep the current design: same four views, layouts, spacing, selection behaviour and keyboard paths ([`Connections.md`](https://github.com/abucalip/discair-macos/blob/main/docs/plans/Connections.md)). Change only the material: toolbar pieces, filter rail, selection bar and inspector become glass, the accent follows the centre artist's cover, and the cover's blurred ground replaces the flat one. The Musical timeline and List have no new mockup and follow the same rule. Discover's Connections widget is a preview that opens this page.

## Additions

### Pins (slice 1, no server work)

- Albums, artists, stations and playlists can be pinned from their context menus and More menus, unpinned the same way, and reordered by dragging or with Move up and Move down.
- Kept on this Mac like saved queues (`SavedQueueStore` in `QueueWorkspace.swift` is the pattern): a versioned `UserDefaults` value holding kind, id, name, artist and position. No covers and no credentials are stored. Unreadable data gives an empty list, never a crash.
- Clicking an album, artist or playlist opens it; clicking a station plays it. A pin whose target is gone stays, dimmed, with Remove. Radio Gems stays first and is not a stored pin.
- Pins do not sync between devices. Syncing would need a server store and is not planned.
- Tests: add, no duplicates, reorder, remove, limit, bad data, missing target.

### Quick Look and cover size (slice 6, no server work)

- Quick Look opens from an album's context menu or with Space while that album has keyboard focus. Everywhere else Space still plays or pauses. Escape or a second Space closes it; arrow keys move to the next album.
- It reads the songs through the album detail call the album page already uses, only when opened, and cancels the request when closed or moved on.
- The slider sets the grid's minimum cover width in a few fixed steps, remembered on this Mac. Ask for covers in the sizes already cached, so that sliding does not start new downloads for each step.

### Song favourites (F1 server, F2 Mac)

What exists (checked on `main`, 2026-12-22): Navidrome stores stars. The server's song index already reads them (**server** `discovery/search/index.py`, `song_entry`, `starred`), and gem and rediscovery ranking use them. No route sets a song's star, song rows do not return it, and the index would show the old value until its next refresh. Station favourites (`PUT /api/radio/stations/{id}/favourite`) are separate and do not change.

**Built so far (2026-12-22, for the heart of the Android Crate player):** item 1, with a `GET` of the same path that reads one song's star, in `app/api/song_favourite.py`. Items 2 and 3 (song rows, the index at once) are open.

**F1, server, one PR:**

1. `PUT /api/library/songs/{song_id}/favourite` with `{"favourite": true|false}`, answering `{"id", "favourite"}`. Same authentication as the other library writes. It calls Navidrome's `star` or `unstar`; repeating a call is safe. Errors: 400 for a body that is not a boolean, 404 for an unknown song, 502 when Navidrome does not confirm. Never report success that Navidrome did not confirm.
2. Song rows return `favourite`: `GET /api/library/songs`, and the search, album and playlist song rows built from the same index fields. Additive, so older clients are unaffected.
3. After a confirmed write, the owned index shows the new value at once, without a full library rescan. How to do that safely with the index's snapshot and cursors is the first thing to settle in the slice.
4. New code goes in a new module (D-016: nothing in `navidrome_server.py`), with its row in `docs/ARCHITECTURE.md`. Add the route to [`SERVER_V2_CONTRACT.md`](../contracts/SERVER_V2_CONTRACT.md), and a recorded fixture for the Mac.
5. Focused tests: set, clear, repeat, unknown song, bad body, Navidrome failure leaving the index unchanged, sign-in required, rows showing the value.

Effect to know about: a starred song counts in the existing gem and rediscovery ranking. Star seeds read only starred artists and albums, so song favourites do not change them. F1 changes no ranking rule.

Deployment is separate and needs the owner's authorization. F2 cannot be checked live until then.

**F2, Mac, one PR:** a heart in the player bar and on Now Playing, and Favourite or Remove Favourite in song menus. It changes at once and goes back with a notice if the server refuses. Hidden when the server does not return `favourite`, for stations (which keep their star) and for songs not in the library. Decoder tests use the F1 fixture.

A Favourites list or filter in Library is not part of this plan.

## Checks per slice

- Tests for the code touched only, chosen with `scripts/select-tests.sh`; add Glass render tests beside the Cupertino ones and keep the Cupertino tests passing.
- Update CI test selection, as `AGENTS.md` requires.
- Compare with the mockup in dark and light, at the smallest window and with an inspector open.
- The owner looks at the running app before the next slice. Then tick the checklist here, as a documentation change to `main`.
