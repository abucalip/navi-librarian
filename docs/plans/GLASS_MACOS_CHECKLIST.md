# Glass checklist

Every feature of the Cupertino theme, taken from the code on 2026-12-22 (`discair-macos` `4cacd94`), and its place in Glass ([plan](GLASS_MACOS_REDESIGN.md)). The number (or F1, F2) is the slice. Tick a line only after seeing it work in the running app. If the code has something this list lacks, add the line.

## 1. Frame

- [ ] 1 Theme choice in Appearance; Day and Night; accent colour with reset (cover colour is the default)
- [ ] 1 Sidebar with compact mode; traffic lights; window drag areas; full screen
- [ ] 1 Radio Gems; active download count
- [ ] 1 Services status button; connection label; offline banner with Retry
- [ ] 1 Notices: Undo, Never suggest, Dismiss; Pipeline card; finished and failed Get notes
- [ ] 1 Page bottom clearance above the player and Pipeline card
- [ ] 1 Reduce Motion, Reduce Transparency, keyboard focus, VoiceOver labels

## 2. Player bar

- [ ] 1 Spinning disc (album's own image, else the cover); opens Now Playing
- [ ] 1 Title, artist and album links; loading, error and nothing-playing states
- [ ] 1 Shuffle, previous, play or pause, next, repeat modes; Space bar
- [ ] 1 Synced lyric line, or a fact with its source and link; the two switches
- [ ] 1 Seek, time, sound graph, volume, quality tag
- [ ] 1 Booklet button for the playing album, only when it has one
- [ ] 1 Up next button; sleep timer with minutes left
- [ ] 1 Radio: logo, LIVE, time on air, previous, stop, next station, favourite, Download and its states, Retry
- [ ] 1 Station preview: Stop Preview, Add to My Stations

## 3. Now Playing

- [ ] 2 Disc sliding out from the sleeve; still when paused
- [ ] 2 Cover flip to back, tray and spine; choose cover
- [ ] 2 Synced lyrics with Back to the current line; plain lyrics; saved copy, none, loading and error states
- [ ] 2 Session and booklet photos behind the lyrics, with their switch
- [ ] 2 Facts (About tab); artist and album links
- [ ] 2 Waveform seek, transport, shuffle, repeat, volume
- [ ] 2 Booklet, equaliser, crossfade, quality, sleep timer, Up next; close returns to the previous page
- [ ] 2 Radio version: song cover or logo, Download, Favourite, Sleep, Heard tonight, station controls

## 4. Booklet and Up next

- [ ] 2 Booklet reader: Page and Spread, turn arrows, editions, extras, filmstrip, captions, zoom, Fit, 1:1, pinch, drag, PDF booklets, arrow keys, zoom shortcuts
- [ ] 2 Up next: play now, move, drag to reorder, remove, clear, history
- [ ] 2 Autoplay; Similar artists, Sounds alike, Sonic path
- [ ] 2 Save queue; saved queues with play, add, delete
- [ ] 2 Track sheet pictures of the playing album
- [ ] 2 Sonic Path sheet: steps, Add to Queue, Play Now

## 5. Home

- [ ] 3 Today's picks as Cover Flow with reason: Play or Get, Open, Save, Not for me and its menu, suggested track, arrow keys and Space
- [ ] 3 New on the shelf, with Get stages and radio songs; Waiting longest, Re-roll
- [ ] 3 Liner note of the day with its reveal
- [ ] 3 Radio card: LIVE or Resume
- [ ] 3 Rediscover cards and album shelf; crate digger, gone quiet, Shuffle these
- [ ] 3 Artists you haven't visited, with mix play
- [ ] 3 Back catalog tracks with reasons, queue, Play all, Re-roll
- [ ] 3 Summary line to Insights; loading, empty, no picks and not connected states

## 6. Album

- [ ] 4 Shrinking header; disc behind the cover; cover flip; N covers picker
- [ ] 4 Play, Shuffle, Paths, back button; Get and Save for albums not owned
- [ ] 4 Tracks tab: disc groups, quality, duration, playing mark, missing songs with Get
- [ ] 4 Track menu: Play, Play Next, Add to Queue, add to playlist, Sounds Like This, Sonic Path, Edit Song Metadata
- [ ] 4 Album menu: Edit Metadata, Change Cover, Match on MusicBrainz, More like, Less like, Block genre
- [ ] 4 Details tab: liner notes, facts, links, edition, recordings, works and the Work sheet
- [ ] 4 Booklet tab: pages, extras, Open the booklet; empty state
- [ ] 4 Credits tab: extended credits, library credits, cut-short and error notes
- [ ] 4 Reviews tab: paging, rating, link, sign-in and error notes
- [ ] 4 Artists on this album, More by, Similar artists, similar albums not in the library (page or Where it leads)

## 7. Paths

- [ ] 4 Album paths: Crew, Guests, Covers, Scene, Room, Gaps, Sonic, with counts and summaries
- [ ] 4 Artist paths: Follow the Musician, Sideman, Label, Composition, Scene, Influences
- [ ] 4 Filter: All, Not in library, In library; groups on the rail; notes for hidden entries
- [ ] 4 Detail bar: story, source, Open Artist, Get, Open or Play Album; arrow keys and Return
- [ ] 4 Covers that cycle on hover; Same Room session photos; Your listening
- [ ] 4 Loading, empty, failed, Request update; resizable; menu shortcuts for both kinds

## 8. Artist

- [ ] 5 Shrinking header with the photo mosaic; ownership line; Not in your library state
- [ ] 5 Play, Shuffle, Artist Radio, Discovery Mix, Paths, Connections, Timeline
- [ ] 5 Biography with Read more and languages; alternate spellings
- [ ] 5 Top tracks with plays, owned mark and Get
- [ ] 5 Albums, with missing ones dashed and Get
- [ ] 5 Explore Further: Archive, Encyclopedia, Database, Editorial, with counts
- [ ] 5 Similar artists, owned and not owned
- [ ] 5 Change photo sheet; Identity and Sources sheet (merge, split, Discogs anchor, IDs, neighbours, attribution)
- [ ] 5 Mix sheet: mode, familiarity, tags, play owned, Download, saved mixes, refresh

## 9. Library

- [ ] 6 Overview: search, Recently Added, Recently played
- [ ] 6 Albums grid with load on scroll, size slider (new) and Quick Look (new; the Space bar still plays or pauses unless an album has focus)
- [ ] 6 Artists: A to Z jump, ranks, periods, Rediscover, play, artist radio
- [ ] 6 Songs: sortable columns, filters, No MBID, taste filter, paging, song menu
- [ ] 6 Columns view: Genre, Artist, Album, Tracks, inspector, arrow keys
- [ ] 6 Genres: A to Z, tiles, shuffle; genre page with Get, Save, Not for me, maqam card, neighbours
- [ ] 6 Playlists: Smart Playlists (rule builder, preview, save, delete) and Radio Gems (search, menu, More by)
- [ ] 6 History: 26-week heatmap, day lists, Play day
- [ ] 6 Per-source errors, empty and loading states; add to playlist everywhere it is offered today

## 10. Radio

- [ ] 7 On-air card: song, artist, Download, favourite, last heard, problem and Retry
- [ ] 7 Stations: favourites, recently heard, tags and overflow, sort, layout switch, Surprise me, arrow keys
- [ ] 7 Add, edit, delete station; edit tags
- [ ] 7 Explore: search, countries, genres, trending, quality, sort, relay-ready, details, preview, add, auto-tag, load more
- [ ] 7 Heard: by day, station filter, Download states, open artist and album, clear list

## 11. Discover

- [ ] 8 Widgets that open their page: Connections, Around the world (Atlas), Your years (Timeline), Mixes, New releases, Gaps, Insights
- [ ] 8 New: For you, Classics, New releases with type filter, Saved, Fresh Releases, Cover colours, covers peek, Get, Save, Not for me menu
- [ ] 8 Mixes page: Playlist Inbox shelf and editions (ownership, play owned, Download, Refresh status, Retry); saved mixes
- [ ] 8 Gap Radar page: Get one, Get all missing
- [ ] 8 Timeline page: rail, undated items, inspector, filmstrip
- [ ] 8 Atlas page: map, clusters, Discs, list, inspector
- [ ] 8 Insights page: lenses, why, Play, Get, Save, Dismiss with Undo; taste, morning against night, make a playlist, show in Library; collection over time, by decade, shelf life

## 12. Connections (current design kept)

- [ ] 8 Constellation, Credit explorer, Musical timeline, List; one selection shared by all
- [ ] 8 Start from picker, Reach, Credits only, kind filters, Info (key and coverage), Back
- [ ] 8 Zoom, Fit, pan, focus paging, Load more, Show more musicians, Request update
- [ ] 8 Selection bar, Details inspector or sheet, View credits, Re-centre, Open album or artist
- [ ] 8 Every keyboard path; owned and not-owned marks not shown by colour alone

## 13. Search, Downloads and Settings

- [ ] 9 ⌘K palette: scopes, albums, artists, tracks, playback commands, pages, keyboard hints
- [ ] 9 Downloads: filters, stages, Retry, next source, Swap Source, Auto-switch, Skip, Dismiss, Clear imported, edition covers
- [ ] 9 Settings › Services: status, edit, test, disconnect, how Discair is connected, server activity
- [ ] 9 Settings › Playback, Radio (scrobble, menu bar switches, logos), Blocklist, Appearance
- [ ] 9 Settings › Music folder, Profiles, Worker
- [ ] 9 Settings › Metadata Editor: queues, checks, Rescan, Auto-match, selection, keyboard review
- [ ] 9 Album and song editors: tracks, artwork, MusicBrainz match, tools, columns, review, restore backups, discard warning
- [ ] 9 Equaliser: switch, presets, ten bands, pre-gain, Reset

## 14. Outside the main window

- [ ] 9 Mini player (⌥⌘M), song and radio versions
- [ ] 9 Menu bar item and popover, favourites with their keys
- [ ] 9 Notification Center widget; Dock icon; Get notifications
- [ ] 9 Menus and shortcuts: Command Palette ⌘K, Stations ⌘1 to ⌘9, Sleep Timer, Album Paths ⌥⌘P, Artist Paths ⇧⌥⌘P, updates

## 15. Additions (accepted by the owner on 2026-12-22)

- [ ] 1 Pins: albums, artists, stations and playlists; pin, unpin, reorder; kept after a restart; missing targets
- [ ] 6 Quick Look from the menu and with Space; arrow keys, Escape; Play, Queue, Open album
- [ ] 6 Cover size slider, remembered
- [ ] F1 Server: set and clear a song's favourite; song rows return it; the index shows it at once; contract and fixture
- [ ] F2 Heart in the player bar, on Now Playing and in song menus; goes back on failure; hidden when unsupported
