# Arab — Arabic Music Metadata, Archive, Theory & Editorial Providers

Draft v1 · 2026-12-07 · Navi Librarian server

**Outcome:** Extend [`docs/plans/East.md`](East.md) with 7 verified Arabic-language providers across archival databases, encyclopedias, computational maqām theory, film/soundtrack credits, musicology journals, cultural press, and classical sung poetry. Each slice lands as its own small, reviewable PR behind `integrations/provider_gate.py`, cached in scoped SQLite stores, with zero additions to `navidrome_server.py` (D-016) and graceful offline degradation.

## Live probe results (2026-12-07)

Probed from a remote Linux VM using paced `httpx==0.28.1` clients (`scripts/arab_providers_probe.py`) against a 12-artist pan-Arab panel spanning Egypt, Lebanon, Syria, Iraq, Algeria (Chaabi & Raï), Saudi Arabia, and contemporary indie, plus 5 canonical sung poems and 6 core maqāmāt. Name matching was verified with `discovery/search/multilingual_norm.py` (`_lookup_key` + `optional_key`).

### Working providers (7)

| Provider | Category | Protocol | Verified coverage | Latency (min / p50 / p95 / max) | Errors |
| --- | --- | --- | --- | --- | --- |
| **AMAR Foundation (AR)** (`amar-foundation.org/ar/wp-json/wp/v2/`) | Nahda & classical archive | WP REST JSON | 6/12 pan-Arab (5/5 Nahda/Golden Age) | 1236 / 1426 / 1854 / 2076 ms | 0/15 |
| **Marefa** (`marefa.org/w/api.php`) | Arabic encyclopedia | MediaWiki JSON | 10/12 true artists (+ work catalogs) | 403 / 600 / 718 / 1106 ms | 0/14 |
| **ElCinema** (`elcinema.com`) | Film, soundtrack & credits DB | Structured HTML | 11/12 (with compact `عبدالوهاب`) | 557 / 1162 / 1469 / 1655 ms | 0/13 |
| **DiArMaqAr** (`diarmaqar.net/api/`) | Arabic maqām & theory DB | OpenAPI 3.1 REST | 145 maqāmāt, 44 ajnās, 193 suyūr, 29 tunings | 299 / 583–697 / 1638 / 1638 ms | 3/7* |
| **Arab Music Magazine** (`arabmusicmagazine.org`) | Arab Academy musicology journal | Joomla search HTML | 11/12 raw; strong title hits | 996 / 1392 / 2402 / 3150 ms | 0/12 |
| **7iber** (`7iber.com/wp-json/wp/v2/posts`) | Arabic cultural & music press | WP REST JSON | 2/6 title-matched (modern/indie) | 1937 / 2169 / 2512 / 2572 ms | 0/12 |
| **Arabic Wikisource** (`ar.wikisource.org/w/api.php`) | Classical sung poetry corpus | MediaWiki JSON | 4/5 canonical sung poems | 323 / 507 / 918 / 918 ms | 0/6 |

*\*DiArMaqAr returns HTTP `422` when a maqām is not realizable in the requested `(tuningSystem, startingNote)` pair. Querying `/api/maqamat/{id}/availability` first eliminates `422` errors.*

### Per-artist coverage matrix (12-artist panel)

| Artist (Region / Era) | AMAR AR | Marefa | ElCinema | Arab Music Mag (title-ranked) | 7iber (title-filtered) |
| --- | --- | --- | --- | --- | --- |
| أم كلثوم · Oum Kalthoum (Egypt, Golden Age) | Hit (`card:14981`, `Umm Kulthūm`) | Hit (`أم كلثوم (مطربة)` + `قائمة أعمال أم كلثوم`) | Hit (`person:1053248`, 14 works) | Hit (5 title hits) | Miss |
| محمد عبد الوهاب · Mohammed Abdel Wahab (Egypt) | Hit (`card:16481`, `Muḥammad ʿAbd al-Wahhāb`) | Hit | Hit via compact `محمد عبدالوهاب` (`person:1060077`) | Hit (3 title hits) | — |
| سيد درويش · Sayed Darwish (Egypt, Nahda) | Hit (`card:15626`, `Sayyid Darwīsh`) | Hit | Hit (`person:1981076`) | Hit (3 title hits) | Miss |
| صالح عبد الحي · Salih Abd al-Hayy (Egypt, Nahda) | Hit (`card:15701` + 78rpm CD post) | Hit | Miss | Hit | — |
| فيروز · Fairuz (Lebanon, Classic/Modern) | Hit (`card:14243`, `Fayrūz`) | Hit | Hit (`person:1032892`) | Hit | Miss |
| زياد الرحباني · Ziad Rahbani (Lebanon, Modern/Jazz) | Miss | Hit | Hit (`person:1100249`) | Hit | Hit (1 title match) |
| صباح فخري · Sabah Fakhri (Syria, Aleppo/Tarab) | Miss | Hit | Hit (`person:1084050`) | Hit | — |
| ناظم الغزالي · Nazem al-Ghazali (Iraq, Maqam) | Hit (`card:16724`, `Nāẓim al-Ghazālī`) | Hit | Hit (`person:2062572`) | Hit | — |
| الحاج محمد العنقى · El Hadj M'Hamed El Anka (Algeria, Chaabi) | Miss | Miss (false hit `محمد` filtered) | Hit (`person:2060743`) | Hit | Miss |
| الشاب خالد · Cheb Khaled (Algeria, Raï) | Miss | Hit (`شاب خالد`) | Hit (`person:2001272`) | Hit | Miss |
| طلال مداح · Talal Maddah (Saudi Arabia, Khaleeji) | Miss | Hit | Hit (`person:1078246`) | Hit (4 title hits) | — |
| كايروكي · Cairokee (Egypt, Indie/Rock) | Miss | Miss | Hit (`person:1977462`) | Miss | Hit (1 title match: *Supernova* review) |

**Canonical sung poems on Arabic Wikisource (4/5):** `الأطلال (إبراهيم ناجي)`, `أراك عصي الدمع`, `ولد الهدى`, `موطني` (miss: `نهج البردة`).

### Key technical findings from live payload inspection

1. **Bug in existing `integrations/context_links.py`:** `PROVIDER_URL_TEMPLATES["amar"]` currently probes `https://www.amar-foundation.org/ar/{slug}/` using a Latin slug. AMAR's 276 Arabic artist cards actually live at `/ar/artists/{arabic-slug}/` (e.g., `/ar/artists/%d8%a3%d9%85%d9%91-%d9%83%d9%84%d8%ab%d9%88%d9%85/`), so the current HEAD probe misses all of them.
2. **AMAR `acf` goldmine:** `/ar/wp-json/wp/v2/artist-cards` returns structured `acf` fields (`name_ar`, scholarly `name_latin`, `kind`, `birth: {year, circa, place}`, `death: {year, circa, place}`, `bio`) plus `artist_role` and `artist_instrument` taxonomies (e.g., `غناء`, `تلحين`, `العود`, `القانون`). `/ar/wp-json/wp/v2/posts` exposes 284 archival CD boxsets, essays, and 78rpm notes.
3. **Marefa disambiguation guard:** Bare artist names can land on disambiguation pages carrying `تصنيف:صفحات توضيح` (e.g., `أم كلثوم` vs `أم كلثوم (مطربة)`). Clients must skip disambiguation categories and prefer pages with music/singer categories.
4. **ElCinema normalization & bio parsing:** Compound Arabic names with `عبد` often appear without a space (`محمد عبدالوهاب`). Biography `<p>` tags embed `...اقرأ المزيد` inline, which must be stripped rather than discarding the paragraph.
5. **DiArMaqAr tuning-system compatibility:** `/api/maqamat/{idName}` requires valid `(tuningSystem, startingNote)` query parameters (`400` on invalid starting note, `422` when a maqām does not exist in that tuning). Always resolve compatible tunings via `/api/maqamat/{idName}/availability` (preferring `cairocongresstuningcommittee_1932a` or `ronzevalle_1904`) and cache the static archive locally.
6. **Editorial precision (7iber & Arab Music Magazine):** Raw WordPress `?search=` on 7iber returned 11/12 hits, but 9+ were unrelated political/cultural articles. Title-match filtering is mandatory before surfacing articles on artist or album pages.

### Evaluated and ruled out for live API integration

| Candidate | Observed behavior | Verdict |
| --- | --- | --- |
| **Ma3azef** (`ma3azef.com`) | Homepage `200 OK` (824 ms) & `sitemap.xml` `200 OK`, but `admin.ma3azef.com/wp-json/wp/v2/posts` and `/api/search` timed out (>8 s). | Do not use for live search; revisit only as an offline sitemap index if needed. |
| **Raseef22** (`raseef22.net`) | `403 Forbidden` on `/wp-json/wp/v2/posts`. | Excluded. |
| **Mada Masr** (`madamasr.com`) | `403 Forbidden` on `/wp-json/wp/v2/posts`. | Excluded. |
| **SceneNoise** (`scenenoise.com`) | `503 Service Unavailable`. | Excluded. |
| **Qatar Digital Library** (`qdl.qa`) | Search timed out (>8 s). | Keep as Tier 3 curated link only. |
| **AlDiwan** (`aldiwan.net`) | Timed out (>8 s). | Excluded; use Arabic Wikisource instead. |
| **Billboard Arabia** (`billboardarabia.com`) | Slow SSR HTML (4158 ms), `404` on standard chart routes, no public JSON API found. | Excluded. |

---

## Implementation slices (4 focused PRs)

All slices follow `docs/DEVELOPMENT_WORKFLOW.md`: branch from `origin/main`, keep `navidrome_server.py` untouched (D-016), register provider pacing in `integrations/provider_gate.py`, update `docs/ARCHITECTURE.md` when adding modules, and run focused `pytest` + `scripts/check_lint_changed.py --base origin/main`.

### A1 · AMAR Foundation WP-JSON upgrade & `context_links.py` fix (PR 1)

- **Goal:** Upgrade AMAR from a broken Tier 3 HEAD probe to a structured Nahda/classical Arab crosswalk and biography provider.
- **Files:**
  - New: `integrations/amar.py` (`AmarFoundationClient` using injected `httpx.Client` and `provider_gate.py` lane `amar` at `0.5 s` interval; caches `artist_role` and `artist_instrument` taxonomies in memory/SQLite).
  - Edit: `integrations/context_links.py` (remove or update the broken Latin-slug `amar` HEAD template so AMAR links come from verified WP-JSON `artist-cards` URLs).
  - Edit: `integrations/provider_gate.py` (add `"amar": 0.5` to `INTERVALS`).
  - Edit: `integrations/artist_crosswalk.py` & `app/services/artist_crosswalk_refresh.py` (query AMAR for artists with Arabic script spellings or Arab region tags; persist `name_latin` + `name_ar` aliases, `birth`/`death` years + places, roles/instruments, Arabic bio, and archival CD posts into scoped `artist_crosswalk` cache).
  - Edit: `docs/ARCHITECTURE.md` (add `integrations/amar.py` to the Artist crosswalk row).
  - New tests: `tests/test_amar_provider.py` (mocked WP-JSON responses, taxonomy resolution, `circa` birth dates, 404 vs transient timeout separation, offline cache read).
- **Librarian capabilities unlocked:**
  - Scholarly `name_latin` ↔ `name_ar` aliases feed `East.md` E1/E2 lookup and merge accuracy.
  - Structured `birth`/`death` years and places feed active-era merge vetoes and Atlas/Timeline views.
  - Authoritative footnoted Arabic biographies and 78rpm archival boxset links on Nahda/classical artist pages.
- **Exit criteria:** `pytest tests/test_amar_provider.py tests/test_artist_crosswalk.py -v` passes; `check_lint_changed.py` clean; zero impact on owned search when offline.

### A2 · Arabic MediaWiki pair: Marefa + Arabic Wikisource (PR 2)

- **Goal:** Add a shared, paced Arabic MediaWiki JSON client powering Marefa biographies/work catalogs and Arabic Wikisource classical sung poetry on `Work` pages.
- **Files:**
  - New: `integrations/arabic_mediawiki.py` (`MarefaClient` and `ArabicWikisourceClient` sharing a single MediaWiki `action=query` helper; `provider_gate.py` intervals `marefa: 0.4`, `ar_wikisource: 0.3`).
  - Edit: `integrations/provider_gate.py` (add `marefa` and `ar_wikisource` intervals).
  - Edit: `integrations/artist_crosswalk.py` (use Marefa as secondary Arabic bio fallback when `ar.wikipedia.org` is absent or stubbed; strictly reject pages in `تصنيف:صفحات توضيح` and require full normalized name + music-category verification; detect `قائمة أعمال {artist}` pages as linked work-catalog references).
  - Edit: `intelligence/knowledge/works.py` & `app/services/edition_identity_refresh.py` (optional background lookup on Arabic-script `Work` titles against `ar.wikisource.org` to attach verified public-domain poem URL, categories, and short poetic excerpt with attribution).
  - Edit: `docs/ARCHITECTURE.md` (register `integrations/arabic_mediawiki.py`).
  - New tests: `tests/test_arabic_mediawiki.py` (disambiguation rejection on `أم كلثوم`, valid selection of `أم كلثوم (مطربة)`, false-positive rejection of `محمد` for `الحاج محمد العنقى`, Wikisource poem match & excerpt truncation).
- **Librarian capabilities unlocked:**
  - Pan-Arab Arabic biography coverage (10/12 panel) with thumbnails and linked song catalogs (`قائمة أعمال ...`).
  - Verified public-domain classical Arabic poem texts (*qaṣāʾid*, *muwashshaḥāt*) on `Work` pages without commercial lyrics licensing conflicts.
- **Exit criteria:** Focused `pytest` passes; zero false positives on disambiguation or partial-name controls; offline reads unchanged.

### A3 · DiArMaqAr Maqām knowledge cards & modal neighbors (PR 3)

- **Goal:** Integrate the Digital Arabic Maqām Archive REST API (`diarmaqar.net/api`) to surface structured maqām theory cards and modal modulation neighbors on `Work` and `Genre` pages.
- **Files:**
  - New: `integrations/diarmaqar.py` (`DiArMaqArClient` with `/api/maqamat` index caching, `/api/maqamat/{id}/availability` pre-check so `422` errors never occur, preferred tuning fallback `cairocongresstuningcommittee_1932a` → `ronzevalle_1904` → first available, and `/api/modulation-routes` fetcher).
  - New: `intelligence/store/maqam_cache.py` (scoped SQLite cache keyed by `(maqam_id, tuning_system)` with long TTL—archive exposes `dataFingerprint` in `/api/statistics` for cheap cache invalidation).
  - Edit: `integrations/provider_gate.py` (add `"diarmaqar": 0.3`).
  - Edit: `intelligence/knowledge/works.py`, `discovery/search/genre_page.py`, `app/api/knowledge.py` (expose optional `maqam_info` payload when a work/genre matches a known Arabic maqām tag: Arabic/Latin name, ascending/descending ajnās, tuning system, primary scholarly citations, modulation neighbors).
  - Edit: `docs/contracts/SERVER_V2_CONTRACT.md` & `docs/ARCHITECTURE.md` (document optional `maqam_info` contract fields and new modules before clients consume them).
  - New tests: `tests/test_diarmaqar.py` (availability resolution, tuning fallback, `dataFingerprint` cache hit, graceful degradation when unreachable).
- **Librarian capabilities unlocked:**
  - Interactive Maqām Knowledge Cards on Arabic classical `Work` and `Genre` pages (component ajnās, 1932 Cairo Congress tuning context, scholarly citations).
  - Foundation for maqām-aware discovery and radio transitions via `/api/modulation-routes` (e.g., *Rast* → *Bayyāt* / *Suznak* / *Nahawand*).
- **Exit criteria:** Contract documented; focused `pytest` passes; zero `422`s on all 145 archived maqāmāt when resolved via `/availability`.

### A4 · Arabic editorial criticism & film/soundtrack credits: 7iber, Arab Music Magazine, ElCinema (PR 4)

- **Goal:** Add Arabic music criticism to album reviews, scholarly essays to artist dossiers, and pan-Arab film/soundtrack links.
- **Files:**
  - Edit: `app/services/album_review_sources.py` & `app/services/album_reviews.py` (add `("7iber", "https://www.7iber.com")` to Arabic-eligible review lookups with strict title-match requirement using `multilingual_norm` so political/general articles are never surfaced).
  - New: `integrations/arab_music_mag.py` (paced Joomla search client returning title-ranked Arabic musicology articles with `SOURCE_FAILURE_TTL` rest marks).
  - New: `integrations/elcinema.py` (staged: Phase 1 verified person-page link + compact `عبدالوهاب` fallback; Phase 2 optional paced Arabic bio + linked film/TV soundtrack work list with inline `اقرأ المزيد` stripping).
  - Edit: `discovery/context_links.py` & `integrations/provider_gate.py` (surface `arab_music_mag` under `editorial` and `elcinema` under `database`; pace both at `0.5 s`).
  - Edit: `docs/ARCHITECTURE.md` (register new modules).
  - New tests: `tests/test_arabic_editorial_providers.py` (7iber false-positive rejection on political articles, Arab Music Magazine title ranking, ElCinema compact-name fallback and bio cleanup).
- **Librarian capabilities unlocked:**
  - Arabic album reviews alongside Western outlets (`PopMatters`, `The Quietus`, etc.).
  - Peer-level Arab Academy of Music essays across Egyptian, Levantine, Gulf, Iraqi, and Maghrebi traditions.
  - Pan-Arab cinema/soundtrack cross-links filling Maghrebi (Chaabi/Raï), Khaleeji, and contemporary indie gaps.
- **Exit criteria:** Zero false-positive editorial matches on the 12-artist control set; HTML parser failures degrade to empty without affecting artist page rendering.

---

## Reusable probe script

The standalone, paced `httpx` probe and client prototype lives at [`scripts/arab_providers_probe.py`](../../scripts/arab_providers_probe.py). Run it against live endpoints to re-measure latency and coverage before or after any slice:

```bash
PYTHONPATH=. python3 scripts/arab_providers_probe.py --output /tmp/arab_probe.json
```
