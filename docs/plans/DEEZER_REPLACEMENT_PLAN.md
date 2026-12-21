# Deezer Replacement & Fallback Implementation Plan

**Status:** Proposed plan · 21 December 2026 · Server baseline `8a44392f`  
**Sources consolidated:** [deezer-replacements.md](../reports/deezer-replacements.md), [deezer-replacements-round2.md](../reports/deezer-replacements-round2.md), and live probes run 21 Dec 2026 (`api.deezer.com` still HTTP 200 / 371 ms).  
**Scope:** Free public providers and free-account/auth providers only. Paid, commercial, enterprise, and closed APIs from the research reports (Chartmetric, MusicAPI, Apple MusicKit, Soundcharts, Music Story, Musicfetch, MassiveMusic, Viberate, SoundCloud Pro, Cyanite, Songstats, TiVo/AllMusic, Gracenote, Musixmatch Pro, Qobuz partner API, Boomplay partner API, Spotify, Amazon Music, Napster, Last.fm) are excluded.

---

## 1. Strategy: Fallback-First + Deezer Kill Switch

Deezer confirmed unauthenticated public API access ends in January 2027, without clarifying whether access will require registration (free or paid) or be removed entirely.

- **Fallback-first now:** Keep Deezer active while it responds cleanly, and wire free replacements as per-endpoint fallbacks behind every current Deezer call site.
- **Explicit Kill Switch (`DEEZER_ENABLED`):** Add a single config/settings flag (`DEEZER_ENABLED`, default `true`; override via env var or `settings/service.py`).
  - When `false`: zero outbound HTTP calls to `api.deezer.com`, `auth.deezer.com`, or `pipe.deezer.com`; `app/services/owned_prefetch.py` skips the `deezer` budget bucket; `app/services/album_page_sources.py` removes `"deezer"` from the `complete` album-links check so missing Deezer links never trigger retry loops.
  - Existing 30-day SQLite cache entries remain readable until natural expiry unless explicitly purged.
- **Automatic Circuit Breaker:** Inside a shared `integrations/deezer/gate.py` guard, trip a process-wide cooldown (e.g. 30 min, escalating to 6 h) on consecutive HTTP `401`/`403`/`410` or Deezer JSON quota/auth error payloads (`error.code` in auth/deprecated range). This eliminates dead-provider timeout latency overnight if Deezer cuts access before the owner flips `DEEZER_ENABLED=false`.

---

## 2. Live Probe Results & Credentials Matrix

Probed live on 21 Dec 2026 against Western (`Coldplay`) and regional (`Cheb Mami`, `Fairuz`, `Idir`, `Lounès Matoub`, `أم كلثوم`, `Khaled`, `Warda`) queries.

### A. Works Out of the Box (Free, No Account Required)

| Provider | Live Probe Result | Best Fit | Limitations / Guardrails |
|---|---|---|---|
| **YouTube Music** (public Innertube POST `/youtubei/v1/search` & `browse`, or `ytmusicapi`) | **200 OK (683 ms)** unauthenticated; 9–10 related artists & 5 songs across all 8 test artists (incl. Arabic & Amazigh) | Similar artists, top songs, artist photo/bio fallback | Unofficial interface; requires strict artist-channel verification and spam/remix filtering. Single `get_artist` browse returns related artists + top songs + thumbnail together. |
| **iTunes Search & Lookup API** (`itunes.apple.com`) | **200 OK (347–584 ms)**; `lookup?id=...&entity=song` returned all 10 ordered tracks; **batch** `lookup?id=id1,id2&entity=album` **200 OK (522 ms)** | Album tracklists, release years, album covers (already wired), album links | No similar artists or ranked top songs. Edition-suffix normalization required. |
| **TheAudioDB** (`theaudiodb.com/api/v1/json/123/...`) | **200 OK (164–235 ms)** with free key `123` (note: old key `2` returns **404**); returned `strArtistThumb` for Coldplay, Fairuz, Cheb Mami | Artist photo fallback only | Free tier truncates `track-top10.php` and `searchalbum.php` to **1 row** and returned no `strBiographyEN`; homonym risk (`Khaled` → `DJ Khaled`). Do **not** use for tracks, albums, or bios. |
| **ReccoBeats** (`api.reccobeats.com/v1`) | **200 OK (386–2246 ms)**; `/v1/artist?ids=...` supports **batch** lookup; `/v1/artist/{id}/track` returns tracks + Spotify IDs | Low-priority / experimental track & audio-feature fallback | Returns duplicate exact-name UUIDs (`Cheb Mami` ×2, `Fairuz` ×3) with no fan-count disambiguation; no direct artist-similarity endpoint. |
| **Already wired primaries** | Active in `navi-librarian` | ListenBrainz (similar, top songs, popularity), MusicBrainz (tracklists, years, links), Apple storefront + Wikipedia/Wikidata (bios, photos), Qobuz web (covers) | Remain primary wherever MBID or exact match exists. |

### B. Free Account / Token Required (Configured in Local `config.env`)

Keys are now present in workspace `config.env` for the high/medium-priority providers below (see Section 6 for deploying them to the production server):

| Provider | Live Probe (21 Dec 2026) | `config.env` Keys | Free Quota / Notes | Priority |
|---|---|---|---|---|
| **Discogs API** | **200 OK (323 ms)** with token | `DISCOGS_PERSONAL_ACCESS_TOKEN` (**verified**) | 60 req/min; ordered tracklists, master years, covers, bios, links. No similar artists/top songs. | **Ready now** |
| **TIDAL Open API** (`developer.tidal.com`) | OAuth token **200 OK (403 ms)** | `TIDAL_CLIENT_ID`, `TIDAL_CLIENT_SECRET` (**verified**) | Free developer app (`client_credentials` OAuth); official similar artists, top tracks, album tracklists. Verify caching & attribution rules. | **High** |
| **Fanart.tv** (`fanart.tv`) | **200 OK (412–539 ms)**; Coldplay: 7 thumbs / 16 BGs / 86 albums; Fairuz: 0 | `FANART_API_KEY` (**verified**) | Free project key; high-res artist portraits & album covers keyed by MBID (zero homonym risk, Western-heavy). | **High (photos)** |
| **TasteDive** (`tastedive.com/api/similar`) | **200 OK (668–726 ms)**; Coldplay & Cheb Mami both returned 5 similar artists | `TASTEDIVE_API_KEY` (**verified**) | 300 req/hr; similar artists by name. Broader pan-Arabic matches for Cheb Mami; use behind YouTube Music / TIDAL. | **Medium** |
| **MusicAtlas** (`musicatlas.ai/developer/docs`) | Docs **200 OK**; key added (verify exact REST path in Slice D4) | `MUSICATLAS_API_KEY` (**configured**) | 100 req/day free tier; ranked similar artists from name. Confirm storage/display terms before caching. | **Medium (budgeted)** |
| **Bandsintown** (`artists.bandsintown.com`) | **403 Forbidden** without registered `app_id` | `BANDSINTOWN_APP_ID` *(not yet created)* | Free registered `app_id`; artist photo fallback only. | **Low** |
| **Songlink / Odesli** (`developers@song.link`) | **401 Unauthorized** (keyless retired Oct 2026) | `SONGLINK_API_KEY` *(not yet created)* | Email request required; cross-platform album/track links. | **Low** |
| **Audiomack / KKBOX / SecondHandSongs / Setlist.fm** | **401 / 403** without key | Optional future keys | Niche or adjacent (no similar artists on Audiomack; Asia-only KKBOX; covers/setlists on SHS/Setlist.fm). Defer unless needed. | **Deferred** |

### C. Probed & Rejected Free Providers (Do Not Wire)

- **Audius** (free, no auth): Unverified accounts, fan remixes, and unusable regional coverage.
- **JioSaavn** (unofficial, no auth): Unrelated similar artists (`Cheb Mami` → `The Romantics`; `Khaled` → `Toto Cutugno`) and 0 top songs for tested Arabic/Algerian artists.
- **Jamendo** (free `client_id`): Creative Commons independent catalogue only; no mainstream or regional coverage.

---

## 3. Endpoint-by-Endpoint Fallback Mapping

| Current Deezer Usage & Module | Primary (Non-Deezer) | Fallback Order (Deezer Alive → Killed) |
|---|---|---|
| **Similar artists** (`/search/artist` + `/artist/{id}/related`) — `integrations/deezer/artist.py`, `discovery/popularity.py`, `discovery/search/providers.py`, `discovery/search/artist_sections.py`, `app/api/artist_radio.py` | ListenBrainz `lb-radio/artist` + MB tags + Discogs styles | `Deezer (if enabled)` → **YouTube Music** → **TIDAL** (if keyed) → **MusicAtlas** (paced, 100/day cap) → **TasteDive** (if keyed) |
| **Artist top songs** (`/search/artist` + `/artist/{id}/top`) — `integrations/deezer/artist.py`, `discovery/search/top_songs.py` | ListenBrainz `top-recordings-for-artist` | `Deezer (if enabled)` → **YouTube Music** → **TIDAL** (if keyed) |
| **Album tracklist & details** (`/search/album` + `/album/{id}`) — `app/services/album_page_sources.py`, `app/api/metadata.py`, `app/api/search.py`, `app/services/owned_prefetch.py` | MusicBrainz (full album page) | `Deezer (if enabled)` → **iTunes Search + `lookup?entity=song`** → **MusicBrainz** → **Discogs** (master/release tracklist) |
| **Album artwork** (`/search/album`) — `app/api/metadata.py`, `app/services/fallback_artwork.py` | Owned cover / Cover Art Archive | `Deezer (if enabled)` → **iTunes Search** (already wired) → **Qobuz web** (already wired) → **Fanart.tv** (if MBID + key) → **Discogs** |
| **Album release year** (`/search/album`) — `app/services/album_page_sources.py`, `app/api/metadata.py` | MusicBrainz release-group earliest year | `Deezer (if enabled)` → **iTunes** (`releaseDate`) → **Discogs** (master year only) |
| **Artist photo** (`/search/artist`) — `app/services/artist_photo_sources.py`, `app/api/metadata.py` | Owner photo choice | `Deezer (if enabled)` → **Apple Music** (wired) → **Fanart.tv** (if MBID + key) → **YouTube Music** → **TheAudioDB (`123`)** → **Wikipedia** (wired) |
| **Artist biography** (`auth.deezer.com` + `pipe.deezer.com`) — `app/services/deezer_artist_bio.py`, `app/api/metadata.py` | Apple Music (wired) | `Deezer (if enabled)` → **Wikidata-verified Wikipedia** (wired) → **Discogs** artist profile → **Navidrome** (wired) |
| **Album external links** (`www.deezer.com/album/{id}`) — `app/services/album_links.py`, `app/services/album_page_sources.py` | MusicBrainz + Apple Music (wired) | Include `deezer` only when `DEEZER_ENABLED=true`; add **Discogs** release URL (already available) and optional **Songlink** if keyed. |

---

## 4. Production Efficiency & Latency Design

1. **Single-Call Multi-Facet Extraction (Zero Redundant Requests):**
   - **YouTube Music:** One `get_artist` browse response yields **related artists + top songs + artist photo + bio snippet**. Persist all four under separate cache keys (`ytm:artist:related:{id}`, `ytm:artist:top:{id}`, `ytm:artist:photo:{id}`) in a single write so subsequent page sections hit cache immediately.
   - **iTunes:** One `lookup?id={collectionId}&entity=song` call returns **album metadata + release year + 600px artwork + full ordered tracklist**. Cache the album envelope once and serve tracklist, year, and cover from it.
2. **Batching Wherever Supported:**
   - **iTunes `lookup?id=id1,id2,...&entity=album`:** Batch up to 100–200 known `collectionId` values per request during `owned_prefetch.py` background enrichment instead of 1-by-1 calls.
   - **ListenBrainz batch endpoints remain primary:** Keep `POST /1/popularity/artist` and `POST /1/popularity/release-group` (50 MBIDs/call) ahead of all fallbacks so fallback traffic stays restricted to MBID-less or ListenBrainz-empty artists.
3. **Hedged Racing for Interactive Endpoints (Fastest Good Response):**
   - For interactive UI paths (album popup tracklist, artist photo, cold similar-artists): run a **hedged race** via `ThreadPoolExecutor` with strict per-provider timeouts (3.5–4.0 s):
     - Start the primary enabled provider immediately; if it has not returned a valid result within a **400 ms hedge window** (or immediately if `DEEZER_ENABLED=false`), launch the top 1–2 fast fallbacks in parallel and return the **first response that passes validation**.
     - Cancel/ignore losing futures on the request thread (optionally let fast valid results populate cache without blocking the response).
   - **Quota protection:** Never include tight-quota providers (`MusicAtlas` at 100 req/day) in speculative races; invoke them only when faster unlimited/high-quota providers miss, behind a daily counter in `provider_gate.py`.
4. **Caching, Pacing & Telemetry:**
   - Reuse `app/services/layered_cache.py` (30-day positive TTL; 1-hour negative no-match mark written **only** on definitive empty answers, never on timeouts/5xx/429/circuit-open).
   - Register every new host in `integrations/provider_gate.py` (per-provider spacing guard), `app/services/runtime_metrics.py` (latency/error counters), and `app/services/owned_prefetch.py` (per-run request caps).

---

## 5. Reliability, Identity Guards & Conflict Resolution

### A. Strict Identity & Quality Gates (Reject Rather Than Corrupt)

- **Exact / Crosswalked Name Matching:** Every name-based lookup (YouTube Music, TheAudioDB, TIDAL, MusicAtlas, TasteDive, iTunes) must match the requested artist via `discovery/search/multilingual_norm.py` and `integrations/artist_crosswalk.py` aliases (handling Arabic/Latin transliterations such as `أم كلثوم` ↔ `Oum Kalthoum` ↔ `Om Kolthoum` and `Lounès Matoub` ↔ `Matoub Lounes`).
- **Homonym Guard:** Reject ambiguous single-word matches when no disambiguating signal exists:
  - Example: TheAudioDB returning `DJ Khaled` for `Khaled` must fail exact normalized name check.
  - Require either an MBID/crosswalk match (Fanart.tv, MusicBrainz, Wikidata), verified artist page + album/track overlap with the owned library, or exact normalized name match with highest follower/fan signal. Never pick an arbitrary first result when multiple exact-name collisions exist without disambiguation (e.g. ReccoBeats duplicate UUIDs).
- **YouTube Music Hygiene:**
  - Accept only official artist browse pages (`channelId`/`browseId` from the Artists search filter), stripping ` - Topic` suffixes.
  - Drop karaoke, tribute, sped-up, cover, and generic "Various Artists" channels from related-artist lists; deduplicate related artists by normalized name + crosswalk canonical ID so Arabic and Latin spellings of the same artist never appear twice.
  - Treat YouTube Music top-song order as a ranked fallback, not a verified playcount; drop non-song video items (missing duration, duration > 15 min unless classical/tarab match, or non-music video types).
- **TheAudioDB Free-Tier Guard:** Hard-code free key `123` (or env override) strictly for `search.php` artist thumbnails; validate `https://` image URLs and ignore empty/broken fields. Never call `track-top10.php` or `searchalbum.php` on the free tier.
- **iTunes & Discogs Tracklist Hygiene:**
  - Reuse `app/services/fallback_artwork.py` edition-suffix stripping (`- Single`, `- EP`, `(Remastered)`), rejecting compilations (`Various Artists`) when matching a single-artist album.
  - On Discogs, strip non-track `heading` rows and validate ordered track positions; for release years, read **master release** `year` only (never reissue/pressing years).

### B. Deterministic Conflict Resolution (When Providers Disagree)

When racing or fusing multiple providers, resolve contradictions using fixed per-field authority rather than arrival order alone:

| Field | Authority & Tie-Breaking Rule |
|---|---|
| **Release Year** | `MusicBrainz earliest release-group year > Discogs master year > iTunes releaseDate > Deezer release_date`. Reject years outside `1900..current_year+1`; never overwrite an earlier credible original year with a later reissue year. |
| **Album Tracklist** | Prefer the candidate matching owned/MusicBrainz track count (when known); otherwise highest completeness (all tracks have title + duration + disc/track index), breaking ties by `MusicBrainz > Deezer > iTunes > Discogs`. |
| **Similar Artists** | Keep ListenBrainz primary. For fallbacks, preserve provider rank order into `discovery/deep_dive_candidates.py` scores (`Deezer > YouTube Music > TIDAL > MusicAtlas > TasteDive`). If two fallback providers are fused, use Reciprocal Rank Fusion (`1 / (k + rank)`) with crosswalk deduplication. |
| **Top Songs** | `ListenBrainz > Deezer > YouTube Music > TIDAL`; deduplicate live/remaster variants by normalized title. |
| **Artist Photo** | `Owner choice > Fanart.tv (MBID-exact) > Deezer > Apple Music > YouTube Music > TheAudioDB > Wikidata-verified Wikipedia`. |
| **Artist Bio** | `Apple Music > Deezer > Wikidata-verified Wikipedia > Discogs > Navidrome`. Ignore stubs (< 40 chars) or non-English text when English is requested (unless Arabic/local script fallback is explicitly enabled). |

---

## 6. Deploying API Keys to the Production Server

Both the web container (`discair`) and the background worker (`worker`) call fallback providers (`discair` serves interactive artist/album pages and Artist Radio; `worker` runs daily similar-artist precompute, Deep Dives, scheduled list refreshes, and K3 owned prefetch). Both containers share the `librarian_data:/data` volume (including `provider_gate.sqlite3` for shared daily quota enforcement such as MusicAtlas's 100 req/day cap).

### Option A — Host `.env` + `compose.yaml` (Recommended Primary Method)

Matches how `GUARDIAN_API_KEY` and `ACOUSTID_API_KEY` are already configured in [compose.yaml](../../compose.yaml) and [.env.example](../../.env.example).

1. **On the deployed host**, add the keys to the `.env` file next to your live `compose.yaml` (keep permissions `chmod 600 .env`; never commit real values):
   ```dotenv
   # Deezer kill switch (true while Deezer responds; set false if API access ends)
   DEEZER_ENABLED=true

   # Free fallback metadata providers
   TIDAL_CLIENT_ID=<your-tidal-client-id>
   TIDAL_CLIENT_SECRET=<your-tidal-client-secret>
   FANART_API_KEY=<your-fanart-api-key>
   MUSICATLAS_API_KEY=<your-musicatlas-api-key>
   TASTEDIVE_API_KEY=<your-tastedive-api-key>
   ```
2. **In `compose.yaml`**, pass these variables into **both** `services.discair.environment` and `services.worker.environment` (using a shared YAML anchor or matching entries) and document the blank keys in `.env.example`:
   ```yaml
   x-fallback-provider-env: &fallback-provider-env
     DEEZER_ENABLED: ${DEEZER_ENABLED:-true}
     TIDAL_CLIENT_ID: ${TIDAL_CLIENT_ID:-}
     TIDAL_CLIENT_SECRET: ${TIDAL_CLIENT_SECRET:-}
     FANART_API_KEY: ${FANART_API_KEY:-}
     MUSICATLAS_API_KEY: ${MUSICATLAS_API_KEY:-}
     TASTEDIVE_API_KEY: ${TASTEDIVE_API_KEY:-}
   ```
   Merge `<<: *fallback-provider-env` into `environment:` under both `discair` and `worker` (keep existing `OWNED_PREFETCH_BUDGETS` on `worker`; when `DEEZER_ENABLED=false`, the worker skips the `deezer` budget bucket automatically).
3. **Apply on the host** (from the Compose directory):
   ```sh
   docker compose config --quiet
   docker compose up -d discair worker
   ```

### Option B — Settings Store Override (Optional Runtime / No-Restart Path)

Matching `listenbrainz_token` in [DEPLOYMENT.md](../DEPLOYMENT.md), Slice D0/D4 can also expose optional secret fields in `settings/service.py` stored in `/data/navidrome_discovery.sqlite3` (mode `0600`, never returned in API responses, automatically included in `scripts/backup_stores.py` backups).

- **Lookup precedence:** `Settings DB (if non-empty) → process environment (compose.yaml / .env) → provider disabled`.
- Because both `discair` and `worker` mount `librarian_data:/data`, a key saved or rotated in Settings applies to both containers without a restart, while `.env` + `compose.yaml` works out of the box on headless deploys.

---

## 7. Ordered Implementation Slices

All new provider clients go into dedicated modules under `integrations/` and `app/services/` with direct-import unit tests (never adding to `navidrome_server.py` per D-016, updating `docs/ARCHITECTURE.md` in each slice).

1. **Slice D0 — Deezer Kill Switch & Circuit Breaker (`integrations/deezer/gate.py`):**
   - Add `DEEZER_ENABLED` setting + automatic 401/403/410 circuit breaker shared across all Deezer call sites (`integrations/deezer/artist.py`, `app/services/album_page_sources.py`, `app/services/artist_photo_sources.py`, `app/services/deezer_artist_bio.py`, `app/api/metadata.py`, `app/services/owned_prefetch.py`).
   - Wire `DEEZER_ENABLED` and the fallback provider env vars into `compose.yaml` (both `discair` and `worker`) and `.env.example`.
   - Update `album_page_sources.py` so `links` completeness does not require `"deezer"` when Deezer is disabled/tripped.
2. **Slice D1 — Album Tracklists, Years & Links Fallback (Zero-Auth + Already-Keyed):**
   - Wire **iTunes `search` + `lookup?entity=song`** (plus batch `lookup?id=...&entity=album` for prefetch) and **Discogs** master/release fallback behind Deezer in `app/services/album_page_sources.py` and `app/services/album_links.py`, with hedged racing and year/tracklist conflict resolution.
3. **Slice D2 — YouTube Music Fallback for Similar Artists, Top Songs & Photos (Zero-Auth):**
   - Add `integrations/ytmusic/client.py` (lightweight Innertube client or pinned `ytmusicapi`, paced and cached 30d/1h) with multi-facet caching (1 browse call → related + top songs + photo), strict artist-channel/homonym guards, and fallback wiring in `discovery/popularity.py`, `discovery/search/providers.py`, and `app/services/artist_photo_sources.py`.
4. **Slice D3 — Artist Photo & Bio Hardening (`TheAudioDB` + `Fanart.tv` + `Discogs` bio):**
   - Add TheAudioDB (`123`, photo-only with exact-name guard) and MBID-exact Fanart.tv (`FANART_API_KEY`) into `app/services/artist_photo_sources.py` with hedged parallel racing; add Discogs profile as bio fallback in `app/api/metadata.py`.
5. **Slice D4 — Keyed Free-Auth Similarity Providers (`TIDAL`, `MusicAtlas`, `TasteDive`):**
   - Wire `TIDAL_CLIENT_ID`/`TIDAL_CLIENT_SECRET`, `MUSICATLAS_API_KEY`, and `TASTEDIVE_API_KEY` (reading Settings DB override → env var); enforce shared daily quota caps (`MusicAtlas` 100/day) in `provider_gate.sqlite3`.
6. **Slice D5 — Pre-Cutoff A/B Decision Benchmark:**
   - Run a side-by-side comparison script (Deezer vs YouTube Music vs TIDAL/MusicAtlas/TasteDive) across Western, Arabic, Amazigh, MBID-less, and ambiguous-name artists measuring seed accuracy, top-15 neighbor utility, owned-radio hits, top-song coverage, p95 latency, and wrong-identity rate before flipping `DEEZER_ENABLED=false`.
