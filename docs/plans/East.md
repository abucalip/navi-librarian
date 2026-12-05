# East — Multilingual music identity and metadata

Draft v3 · 2026-12-05 · Navi Librarian server

**Outcome:** an artist whose name has several spellings or scripts has exactly one page in the library and every client, with as much verified metadata as possible. The background matching method is free to change as long as it serves this outcome without false joins.

## What stays

- One Discair artist identity across many Navidrome spellings; works, recordings, editions, and credited spellings keep their own identity.
- Read-only baseline probe before any change; negative controls; zero false joins; reversible merges.
- Owned search works with providers offline. Corrections live in server metadata, never in audio tags.
- Mulatu Astatke and Oum Kalthoum are illustrative seed examples only; the design, normalization rules, crosswalk, and gold set must cover and generalize across all multilingual and multi-script artists in the library, without special-casing or overfitting to those two.

## What changes (core improvements)

| # | Original approach | Improved approach | Why |
| --- | --- | --- | --- |
| 1 | MusicBrainz and Wikidata as two of many sources | **Wikidata as bidirectional crosswalk hub.** Batch SPARQL `VALUES` for `MBID → QID`, then `wbgetentities` (50 QIDs/req) for MBID (P434), Discogs (P1953), VIAF (P214), BnF (P268), LoC (P244), ISNI (P213), Apple Music (P2850), Deezer (P2722), portrait (P18), and ensemble links (P527/P361/P463). Fall back to `MBID` or `Discogs Artist ID` as a provisional anchor when no QID exists yet. | One resolved ID unlocks every provider without SPARQL timeouts or separate fuzzy searches, handles vintage artists missing QIDs, and keeps soloists linked to ensembles instead of merged. |
| 2 | Aliases as "attested spellings" | **Credited-as names as first-class evidence.** MusicBrainz artist-credit names and Discogs ANVs (artist name variations) record the exact spelling printed on each release. | This is the source for "this edition says *Mulatu Astatqé*". It links a spelling to an edition, which a flat alias list can't do. |
| 3 | Fold case, punctuation, diacritics | **A defined, versioned normalization key for each script** (below). | Ad-hoc folding is where Arabic and Amharic search fail silently. A versioned key lets you rebuild the index safely. |
| 4 | Transliteration and fuzzy matching produce candidates | **Offline candidate generation** with ICU transliterators (Arabic-Latin, Amharic-Latin) plus an explicit French/English consonant-skeleton key (min length ≥ 5 for fallback). Runs in a background job, never at query time. | Keeps search latency flat. `Oum/Umm/Om Kalthoum/Kulthum` share a skeleton without short names flooding search. Candidates still need ID or owner confirmation. |
| 5 | Recording identity from tracklist and durations | **Guarded AcoustID (`fpcalc`) + ISRC + album-level matching.** Require AcoustID score ≥ threshold, duration tolerance, and album/artist corroboration; prefer whole-release tracklist matching over isolated per-track hits. | `fpcalc` defaults to 120s (risky on long Arab *muqaddima* intros or split LPs) and one AcoustID often maps to multiple MB recordings. Guardrails keep distinct performances separate. |
| 6 | Artist → Edition → Recording only | **Add `Work` as a 4th identity layer** (`Artist → Work → Recording → Edition`) via MusicBrainz `work-rels` (composers, lyricists, ISWC). | One Arab classical or traditional work (e.g. *Enta Omri*) has dozens of distinct live/studio recordings. Works attach composer/lyricist credits and group performances without merging recordings. |
| 7 | Paced API lookups | **Scoped local cache, never whole dumps.** Store provider data only for owned artists and their neighbors (group members, collaborators, credited session players, labels). A background worker extends the cache on acquisition and refreshes stale entries. | Respects provider pacing, works offline, bounded disk use, and makes the sample cheap to rerun. |
| 8 | Edition matching by label/cat#/format/tracklist | Same signals, **scored with explicit weights** and a confirm threshold, plus MB `release-group` `first-release-date`. Barcode is near-exact, cat# + label strong, tracklist + durations corroborating. | Turns `confirmed / ambiguous` into a reproducible score and separates original recording/release dates from reissue dates. |
| 9 | Implicit merge safety | **Hard negative evidence (vetoes) and reversible merges.** Never auto-merge across conflicting verified IDs (QID/ISNI/VIAF), incompatible active eras, or owner "not same" tombstones. Keep original Navidrome artist IDs as reversible links. | Guarantees zero false joins and makes undoing any bad merge a single metadata operation. |

### Normalization key v1 (lookup only; display keeps credited text)

- Unicode NFKC, then casefold; strip zero-width and bidi controls (`\u200c`, `\u200d`, `\u200e`, `\u200f`).
- **Arabic:** strip harakat, tatweel, and shadda (`أمّ` = `أم`); unify alef forms `أ إ آ ٱ → ا`; `ى / ی → ي`; `ک → ك`; `ؤ → و`; `ئ → ي`; `ة → ه`; treat the `ال` prefix as an optional token.
- **Latin:** strip combining marks (`Astatqé → astatqe`); unify apostrophes and hyphens; treat particles and honorifics (`el/al/ul/el-/al-`, `cheikh/sheikh/shaykh`, `cheb`, `hadj/hajj`, `ustad`) as optional/down-weighted tokens in candidate generation.
- **Consonant skeleton (French/English transliteration):** map `ou/oo/u`, `kh/ch`, `dj/j/g`, `q/k/c`, `ph/f`, collapse doubled consonants. Used in background candidates, post-confirmation matching, and zero-hit fallback only when skeleton length ≥ 5; search ranks exact and alias hits first.
- **Ethiopic:** preserve fidel for display; in lookup keys only, fold the four Amharic homophonous consonant series (`ሀ/ሐ/ኀ`, `ሰ/ሠ`, `አ/ዐ`, `ጸ/ፀ`). Index an ICU Latin transliteration as a secondary key.
- Store `norm_version` with each key; a version bump triggers a background reindex.

## Providers

**Tier 1 — identity (automated)**

| Provider | Use |
| --- | --- |
| Wikidata (`wbgetentities` + batched SPARQL) | Crosswalk hub, multilingual labels/aliases, ensemble links (`P527`/`P361`/`P463`), sitelinks, portrait (`P18`). |
| Wikimedia REST API + Commons | CDN-cached localized bios (`/api/rest_v1/page/summary/{title}` in `ar`/`fr`/`en`/`am`) and archival portraits from Wikidata sitelinks and `P18`. |
| MusicBrainz | Aliases with locale, artist-credit names, `work` + `work-rels` (composers/lyricists/ISWC), `artist-rels`, `release-group` first-release dates, recording IDs, ISRCs, barcodes. |
| Discogs (dump + API) | ANVs, label/cat#, format, barcode, credits with roles. Strongest for African and Arab vinyl/cassette reissues. |
| AcoustID | Recording identity from fingerprints (`fpcalc`) with duration + album corroboration; maps to MB recording IDs. |
| VIAF JSON (`/viaf/{id}/viaf.json`) | Single-fetch cross-library variants pulling **EGAXA** (Bibliotheca Alexandrina, Arabic), **BnF** (French), and **LoC** (ALA-LC romanization) together, plus ISNI. Read-only evidence. |

**Tier 2 — enrichment (measured, then automated where terms allow)**

| Provider | Use |
| --- | --- |
| Apple Music | Storefront + `l=` locale (e.g. `eg`, `ma`, `fr` with `ar`/`fr`) for localized names and bios; extends the current US-only resolver. |
| Deezer | Keep as baseline; good coverage for North African and French catalog. |
| Muziekweb LOD (`data.muziekweb.nl`, SPARQL) | Curated Dutch national music library with strong World music and Jazz discographies, performer/instrument credits, and Wikidata/MBID links. |
| Internet Archive Metadata API | Free JSON API (`archive.org/metadata/{id}`, `advancedsearch.php`) for The Great 78 Project and AMAR/78rpm collections: historical recording dates, matrix numbers, labels. |
| Europeana Search/Record API | Free-key API aggregating *Europeana Sounds*, BnF, and British Library archival recordings. |
| Cover Art Archive | Edition-specific sleeve art by MBID (distinguishes original pressings from reissues). |
| Bandcamp (label pages) | Liner notes and credits for reissue labels. Link only, no scraping at scale. |
| BnF / Gallica | French issues and digitized period material; linked evidence. |

**Tier 3 — curated context links (no ingestion)**

- **Arab:** AMAR, MaqamWorld, Qatar Digital Library (QDL), Arab Music Archive collections on Internet Archive.
- **African:** ILAM, Music In Africa, British Library World and Traditional Music, Radio France / Ocora, Internet Archive 78rpm collections.
- **Reissue labels:** Buda Musique (Éthiopiques), Habibi Funk, Analog Africa, Sahel Sounds, Ostinato, Sublime Frequencies, Strut, Awesome Tapes From Africa, Teranga Beat, Bongo Joe, Smithsonian Folkways.

**Not recommended:** Spotify (restricted metadata API and terms), AllMusic and RateYourMusic (no public API), Anghami and Boomplay (no public metadata API; revisit if one appears), Genius (lyrics licensing), legacy `labs.api.listenbrainz.org` mapper endpoints (retired; use official ListenBrainz `/1/metadata/recording/` and MusicBrainz endpoints).

## Probe (tightened)

1. **Baseline:** inventory artists via `/api/library/artists`, then run owned search for each variant. Record IDs, MBIDs, and p50/p95 latency.
2. **Label a gold set:** about 40 artists and 50 releases with expected QID/MBID, release ID, work ID, and recording IDs. Include: an ensemble credit, a near-name control (e.g. another Kalthoum), a **same-work / two-performances** live/studio pair, a **long-track / split-LP** `fpcalc` case, and a **short-name / homophone** skeleton control.
3. **Score each source:** precision and recall for artist, work, edition, and recording identity, plus new verified fields. Count timeouts separately.
4. **Acceptance:** recall at 1 ≥ 0.95 for confirmed full-name variants; **zero** false joins on controls; distinct performances keep distinct recording IDs while sharing a work ID; warm owned-search p95 within 10% of baseline; search unchanged with providers offline.

## Implementation slices

All new server code lives in focused modules (no additions to `navidrome_server.py`, D-016); each slice lands as its own small PR with focused `pytest` coverage and updates `docs/ARCHITECTURE.md` when adding modules.

### E0 · Read-only baseline probe & gold set

See the [E0 baseline and replay instructions](../reports/east-e0.md).
- **Scope:** Measure current owned search, artist fragmentation, and provider coverage before changing any runtime behavior.
- **Deliverables:**
  - Read-only probe script (`scripts/east_probe.py`) querying `/api/library/artists` and owned search for spelling variants, recording IDs, MBIDs, p50/p95 latency, and per-provider timeout/coverage counts.
  - Versioned gold-set fixture (~40 artists, ~50 releases) with expected QID/MBID, work ID, release ID, and recording IDs, including Mulatu Astatke, Oum Kalthoum, ensemble credit, near-name control, same-work live/studio pair, long-track/split-LP `fpcalc` case, and short-name/homophone control.
- **Out of scope:** Schema changes, search behavior changes, background workers.
- **Exit criteria:** Baseline report saved; gold set validates cleanly; zero production code touched.

### E1 · Versioned normalization & alias index (offline)
- **Scope:** Deterministic multilingual lookup keys and alias-backed owned search with zero external network calls.
- **Deliverables:**
  - Normalization module (`discovery/search/multilingual_norm.py`) implementing key v1: NFKC + casefold + bidi/ZW strip; Arabic diacritic/alef/yeh/kaf/hamza/`ة` folding + optional `ال`; Latin diacritic/punctuation + optional honorifics/particles; French/English consonant skeleton (fallback only when length ≥ 5); Amharic 4-series homophone folding (lookup only) + ICU Latin secondary key.
  - SQLite alias table `(artist_id, text, norm_key, skeleton_key, norm_version, script, lang, source, credited_release_id?)` in `intelligence/store/` with version-bump reindex trigger.
  - Owned-search integration in `discovery/search/` ranking exact > alias > consonant-skeleton fallback; display text remains untouched.
- **Out of scope:** Provider API calls, artist merging, recording/edition matching.
- **Exit criteria:** Focused unit tests pass for Arabic marks, French accents, Amharic homophones, ensembles, near-name and short-name controls; warm owned-search p95 within 10% of E0 baseline; identical results offline.

### E2 · Bidirectional crosswalk, scoped cache & unified artist page
- **Scope:** Resolve one Discair artist identity across Navidrome spellings, populate the scoped local cache, and serve unified artist pages with redirects and owner overrides.
- **Deliverables:**
  - Crosswalk client (`integrations/wikidata/`, `integrations/viaf/`, `integrations/discogs/` or focused modules behind `integrations/provider_gate.py`): batched SPARQL `VALUES` (`MBID → QID`) + `wbgetentities` (50/req) with `MBID`/`Discogs` provisional fallback; Wikimedia REST localized bios (`/api/rest_v1/page/summary/{title}`) + Commons `P18` portraits; VIAF JSON (`EGAXA`/`BnF`/`LoC`); MB aliases, artist-credit names, and `artist-rels`; Discogs ANVs.
  - Scoped cache tables for owned artists and 1-hop neighbors (members, collaborators, session players, labels), updated by a background worker job (`app/worker.py` / `app/services/`) and triggered on acquisition completion.
  - Reversible Navidrome-to-Discair artist merge table with hard vetoes (conflicting verified QID/ISNI/VIAF, incompatible active eras) and owner-correction + "not same artist" tombstone API (`app/api/library.py` / `app/api/metadata.py`) that overrides automated merges.
  - Unified artist page payload (`discovery/search/artist_page.py`) returning canonical ID, merged Navidrome IDs, credited spellings, localized bio/portrait, and `301`/canonical-ID redirect semantics for old artist IDs across server and clients.
- **Out of scope:** `fpcalc` fingerprinting, `Work` entity, edition scoring.
- **Exit criteria:** Probe recall@1 ≥ 0.95 on confirmed variants; **zero** false joins on E0 controls; owner correction and un-merge restore prior state cleanly; offline search and artist page rendering work from cache.

### E3 · Work, guarded recording & weighted edition identity
- **Scope:** Separate musical works, distinct performances (recordings), and physical/digital pressings (editions) with verified dates and artwork.
- **Deliverables:**
  - `Work` identity table and MusicBrainz `work-rels` ingestion (composers, lyricists, poets, ISWC) linking distinct recordings to a shared work without merging recordings.
  - Read-only, paced background `fpcalc` worker (`app/services/`) + guarded AcoustID resolver requiring `score ≥ threshold` + duration tolerance + album/artist corroboration, preferring whole-release collective matching over isolated per-track hits, combined with ISRC.
  - Weighted edition scorer (barcode > cat# + label > tracklist + durations) with explicit `confirmed / ambiguous` threshold, MB `release-group` `first-release-date` (original vs. reissue date), Cover Art Archive sleeve lookup, and per-field provenance links.
- **Out of scope:** Tier 2 enrichment providers beyond MB/Discogs/AcoustID/CAA, audio tag writes.
- **Exit criteria:** E0 same-work live/studio pair keeps distinct recording IDs under one work ID; long-track/split-LP `fpcalc` control does not mis-assign; audio files remain read-only; edition scorer reproduces expected `confirmed / ambiguous` decisions on the gold set.

- Worker configuration: set `ACOUSTID_API_KEY` to enable fingerprint lookups. The Compose worker mounts the local music library read-only and includes `fpcalc`.

### E4 · Measured enrichment & curated context links
- **Scope:** Add the highest-gain Tier 2 enrichment source validated by E0/E3 metrics, plus static Tier 3 archival links.
- **Deliverables:**
  - Select and integrate the top measured Tier 2 source (from Discogs credits, localized Apple Music storefront bios, Muziekweb LOD SPARQL, Internet Archive Metadata API, or Europeana API) behind `integrations/provider_gate.py`, cached in the scoped store and failure-isolated.
  - Per-artist Tier 3 curated context links (AMAR, MaqamWorld, QDL, ILAM, Music In Africa, British Library, Radio France/Ocora, reissue label pages) stored as static/external links without scraping.
- **Out of scope:** Unmeasured providers, bulk dumps, scraping Tier 3 sites.
- **Exit criteria:** Measurable gain in verified metadata fields on the E0 gold set; provider outages degrade gracefully with zero impact on owned search or artist page availability.

## Owner decisions · 2026-12-05

- `fpcalc` fingerprinting over the library: approved.
- Local provider data: approved for owned artists and neighbors only, kept current by the worker; no whole dumps.
- Matching method is flexible; the required outcome is one page per artist across spellings, with maximal verified metadata.
