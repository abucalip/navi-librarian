# Radio Metadata Feeds & Live Track Cover Art (`RADIO_METADATA_FEED.md`)

**Status:** Draft plan, ready for owner review  
**Created:** 2026-12-03  
**Scope:** Server (`navi-librarian`: `integrations/radio/metadata_feed.py`, `store.py`, `now.py`, `app/api/radio.py`) and macOS client (`discair-macos`: `DiscairLibrarian`, Edit Station UI, `CupertinoPlayerBar`, On Air panel). Android and web can adopt the same contract later with zero server changes.

---

## 1. Goal & Contract Boundary

Many web radio stations (including Radio France / FIP channels) omit in-stream ICY metadata even though they publish real-time track info and cover art on the web.

This feature lets the server:
1. **Automatically resolve** live track metadata (and track cover art) from a station's stream URL for popular broadcasters and standard Icecast/SHOUTcast servers.
2. **Accept an optional user-supplied `metadata_url`** per station (configured in the client's Edit Station menu) for any station with an RSS/Atom feed, Radio France page URL, or JSON status endpoint.
3. **Feed all resolved titles into the existing `NowHolder` / `ListenTracker` pipeline**, automatically enabling live titles, 30-second Heard history, MusicBrainz matching, scrobbling, and Download on every client.
4. **Proxy live track cover art** safely through Librarian so clients never fetch third-party image URLs directly.

---

## 2. Source Priority & Auto-Detection

For a station being listened to, metadata is resolved in this order:
1. **In-stream ICY metadata** (if the stream sends `icy-metaint` and non-empty titles).
2. **User-configured `metadata_url`** (if set in Edit Station).
3. **Auto-detected from `stream_url`** (zero configuration).

### 2.1 Popular Auto-Detected Broadcasters (v1)

All adapters are pure-Python parsers with injected HTTP clients for zero-network unit tests, and every outbound URL is validated with `safe_fetch.check_url`.

| Broadcaster | Stream URL Match | Live Metadata Endpoint | Fields Extracted | Cover Art |
| --- | --- | --- | --- | --- |
| **Radio France / FIP** | `icecast.radiofrance.fr/{mount}*`, `stream.radiofrance.fr/{mount}*` (FIP, FIP Rock/Jazz/Groove/World/Nouveautés/Reggae/Electro/Metal/Pop/Hip-Hop/Sacré Français, France Inter, France Musique, Mouv') | `https://api.radiofrance.fr/livemeta/live/{station_id}/webrf_fip_player` | `now.firstLine` (title), `now.secondLine` (artist), `now.startTime`, `now.endTime` | `now.cover` UUID → proxied image |
| **Radio Paradise** | `stream.radioparadise.com/{channel}*` (`aac-320`, `mellow-*`, `rock-*`, `eclectic-*`, `global-*`, `flac*`) | `https://api.radioparadise.com/api/now_playing?chan={n}` | `artist`, `title`, `album`, `time` (next refresh) | `cover` URL → proxied image |
| **KEXP** | `kexp*.streamguys1.com/*` | `https://api.kexp.org/v2/plays/?limit=1` | `artist`, `song`, `album` (when `play_type == "trackplay"`) | `image_uri` / `thumbnail_uri` → proxied image |
| **SomaFM** | `ice*.somafm.com/{channel}*` | `https://somafm.com/songs/{channel}.json` | `songs[0].artist`, `songs[0].title`, `songs[0].album` | None (uses station logo) |
| **NTS Radio** | `stream-relay-geo.ntslive.net/stream` & `/stream2` | `https://www.nts.live/api/v2/live` | `results[0\|1].now.broadcast_title` | `media.picture_large` → proxied image |
| **Icecast / SHOUTcast (generic)** | Any other `http(s)` stream with no ICY | Same-origin `/status-json.xsl` (Icecast) or `/stats?json=1` (SHOUTcast), probed once per session | `icestats.source.title` / `songtitle` | None |

### 2.2 User-Supplied `metadata_url`

Validated via `safe_fetch.check_url` on save and on every redirect (max 3 hops, 512 KB response cap):
- **Radio France web URLs** (e.g. `https://www.radiofrance.fr/fip/radio-monde`): resolved to the corresponding `livemeta` station ID.
- **RSS 2.0 / Atom feeds**: extracts the newest `<item><title>` or `<entry><title>` (plus optional `<media:thumbnail>`, `<itunes:image>`, or `<enclosure type="image/...">` for cover art), using safe XML parsing with entity-expansion disabled.
- **Icecast / SHOUTcast JSON status URLs**: parsed with the same JSON status adapter.

---

## 3. Polling, Efficiency & Safety

- **Active-only polling:** Never poll idle stations. Polling runs only while a listener is connected to the relay or `/api/radio/stations/{id}/now` was requested within the last 30 s.
- **Smart intervals:**
  - When the upstream payload includes `endTime` / `time` (Radio France, Radio Paradise), schedule the next fetch at `endTime + 2 s` (clamped to `10–60 s`).
  - Otherwise poll every `20 s`, sending `If-None-Match` / `If-Modified-Since` when available.
  - On upstream errors, apply exponential backoff (`30 s → 60 s → 120 s → 300 s`) without affecting audio playback.
- **Pipeline integration:** Resolved `(artist, title)` feeds `ListenTracker` / `NowHolder` identically to ICY, preserving the 30-second Heard threshold, MusicBrainz lookup, scrobbling, and Download.

---

## 4. Live Track Cover Art

- **Never expose third-party image URLs to clients.**
- Extend `GET /api/radio/stations/{id}/now` with two optional fields:
  - `cover_url`: `"/api/radio/stations/{id}/now-cover?v={short_hash}"` when the active feed provides track/show artwork, else `null`.
  - `metadata_source`: `"icy" | "custom" | "auto" | null` (lets clients show a subtle hint in Edit Station).
- Add `GET /api/radio/stations/{id}/now-cover`:
  - Fetches the current track's upstream image through `safe_fetch.fetch_image` (SSRF-checked on every redirect, 2 MB cap, magic-byte validated, no SVG).
  - Caches decoded bytes in a bounded in-memory LRU (e.g. 16 entries, 10-minute TTL) keyed by `(station_id, short_hash)` so repeated client renders cost zero upstream traffic.
- **Client presentation (macOS):**
  - When `now.cover_url` is non-null, show the live track cover in **CupertinoPlayerBar** (50 pt) and the **On Air** panel, falling back cleanly to `StationLogo` while loading or when `cover_url` is `null`.
  - The station list continues to show `StationLogo` so stations remain visually recognizable.

---

## 5. Edit Station UI (`discair-macos`)

- Add an optional **Metadata URL** text field in the Edit Station sheet/inspector (`https://…`, placeholder `"Optional RSS or live metadata URL"`).
- When the field is empty and the server reports an auto-detected source, show a single caption line underneath: `"Auto-detected from stream URL"`.
- Clearing the field removes the custom override and falls back to ICY / auto-detection.

---

## 6. Scoped PR Implementation Slices

Each slice is one focused PR with targeted tests only.

| Slice | Repo | Scope | Focused Tests |
| --- | --- | --- | --- |
| **RM-1** | `navi-librarian` | Add `integrations/radio/metadata_feed.py`: broadcaster auto-detectors (Radio France/FIP, Radio Paradise, KEXP, SomaFM, NTS, Icecast/SHOUTcast), safe RSS/Atom parser, smart poller, and `docs/ARCHITECTURE.md` row. | `pytest tests/test_radio_metadata_feed.py` |
| **RM-2** | `navi-librarian` | Persist `metadata_url` in `store.py` / `stations.py`, wire poller into `now.py` / `relay.py`, add `cover_url` + `metadata_source` to `/now`, add `GET /api/radio/stations/{id}/now-cover`, and update `RADIO_PLAYBACK_CONTRACT.md`. | `pytest tests/test_api_radio_routes.py tests/test_radio_metadata_feed.py` |
| **RM-3** | `discair-macos` | Decode `cover_url` and `metadata_source` in `DiscairLibrarian`, add `metadata_url` to station update requests, and add the optional **Metadata URL** field + auto-detected caption to Edit Station. | `swift test --filter RadioClientTests` |
| **RM-4** | `discair-macos` | Render `now.cover_url` in `CupertinoPlayerBar` and the On Air panel with `StationLogo` fallback; add focused UI tests. | `swift test --filter RadioLiveUITests` |
