# East — Multilingual music identity and metadata

Draft v2 · 2026-12-05 · Navi Librarian server

**Outcome:** an artist whose name has several spellings or scripts has exactly one page in the library and every client, with as much verified metadata as possible. The background matching method is free to change as long as it serves this outcome without false joins.

## What stays

- One Discair artist identity across many Navidrome spellings; recordings, editions, and credited spellings keep their own identity.
- Read-only baseline probe before any change; negative controls; zero false joins.
- Owned search works with providers offline. Corrections live in server metadata, never in audio tags.
- Mulatu Astatke and Oum Kalthoum stay as the seed cases.

## What changes (core improvements)

| # | Original approach | Improved approach | Why |
| --- | --- | --- | --- |
| 1 | MusicBrainz and Wikidata as two of many sources | **Wikidata as the crosswalk hub.** One QID fans out to MBID (P434), Discogs (P1953), VIAF (P214), BnF (P268), LoC (P244), ISNI (P213), Apple Music (P2850), Deezer (P2722). | One resolved ID unlocks every provider without separate fuzzy searches. Fewer requests and fewer wrong joins. |
| 2 | Aliases as "attested spellings" | **Credited-as names as first-class evidence.** MusicBrainz artist-credit names and Discogs ANVs (artist name variations) record the exact spelling printed on each release. | This is the source for "this edition says *Mulatu Astatqé*". It links a spelling to an edition, which a flat alias list can't do. |
| 3 | Fold case, punctuation, diacritics | **A defined, versioned normalization key for each script** (below). | Ad-hoc folding is where Arabic search fails silently. A versioned key lets you rebuild the index safely. |
| 4 | Transliteration and fuzzy matching produce candidates | **Offline candidate generation** with ICU transliterators (Arabic-Latin, Amharic-Latin) plus a small consonant-skeleton key. Runs in a background job, never at query time. | Keeps search latency flat. `Oum/Umm/Om Kalthoum/Kulthum` share a skeleton. Candidates still need ID or owner confirmation. |
| 5 | Recording identity from tracklist and durations | **AcoustID fingerprints and ISRC** confirm recording identity. Duration is a tiebreaker only. | Two Umm Kulthum performances of the same song have different fingerprints. This is the strongest guard against merging distinct recordings. |
| 6 | Paced API lookups | **Scoped local cache, never whole dumps.** Store provider data only for owned artists and their neighbors (group members, collaborators, credited session players, labels). A background worker extends the cache when new artists or albums are acquired and refreshes stale entries. Use paced APIs or streamed dump filtering, whichever is cheaper. | Respects provider pacing, works offline, bounded disk use, and makes the sample cheap to rerun. |
| 7 | Edition matching by label/cat#/format/tracklist | Same signals, **scored with explicit weights** and a confirm threshold. Barcode is a near-exact signal, cat# + label strong, tracklist + durations corroborating. | Turns `confirmed / ambiguous` into a reproducible number you can test. |

### Normalization key v1 (lookup only; display keeps credited text)

- Unicode NFKC, then casefold.
- **Arabic:** strip harakat and tatweel; unify alef forms `أ إ آ ٱ → ا`; `ى → ي`; `ة → ه`; drop shadda (so `أمّ` = `أم`); normalize the `ال` prefix as an optional token.
- **Latin:** strip combining marks (`Astatqé → astatqe`); unify apostrophes and hyphens; treat `el/al/el-/al-` as an optional token.
- **Ethiopic:** no folding of fidel. Index an ICU Latin transliteration as a secondary key.
- Store `norm_version` with each key; a version bump triggers a background reindex.
- Transliteration skeletons are used in every stage: background candidates, merging after confirmation, and low-confidence search fallback. Search ranks exact and alias hits first.

## Providers

**Tier 1 — identity (automated)**

| Provider | Use |
| --- | --- |
| Wikidata | Crosswalk hub, multilingual labels, sitelinks for bios in the chosen language. |
| MusicBrainz | Aliases with locale, artist-credit names, release/recording IDs, ISRCs, barcodes. |
| Discogs (dump + API) | ANVs, label/cat#, format, barcode, credits with roles. Strongest for African and Arab vinyl/cassette reissues. |
| AcoustID | Recording identity from fingerprints (`fpcalc`); maps to MB recording IDs. |
| VIAF / ISNI / LoC Name Authority | Cross-library variant forms (LoC records romanize with ALA-LC; useful for Arabic and Amharic). Read-only evidence. |

**Tier 2 — enrichment (measured, then automated where terms allow)**

| Provider | Use |
| --- | --- |
| Apple Music | Storefront + `l=` locale (e.g. `eg`, `ma`, `fr` with `ar`/`fr`) for localized names and bios; extends the current US-only resolver. |
| Deezer | Keep as baseline; good coverage for North African and French catalog. |
| Bandcamp (label pages) | Liner notes and credits for reissue labels. Link only, no scraping at scale. |
| BnF / Gallica | French issues and digitized period material; linked evidence. |

**Tier 3 — curated context links (no ingestion)**

- **Arab:** AMAR, MaqamWorld, Arab Music Archive and Research collections on Internet Archive.
- **African:** ILAM, Music In Africa, British Library World and Traditional Music, Internet Archive 78rpm collections.
- **Reissue labels:** Buda Musique (Éthiopiques), Habibi Funk, Analog Africa, Sahel Sounds, Ostinato, Sublime Frequencies, Strut, Awesome Tapes From Africa, Smithsonian Folkways.

**Not recommended:** Spotify (restricted metadata API and terms), AllMusic and RateYourMusic (no public API), Anghami and Boomplay (no public metadata API; revisit if one appears), Genius (lyrics licensing).

## Probe (tightened)

1. **Baseline:** inventory artists via `/api/library/artists`, then run owned search for each variant. Record IDs, MBIDs, and p50/p95 latency.
2. **Label a gold set:** about 40 artists and 50 releases with expected QID/MBID, release ID, and recording IDs. Include an ensemble credit, a near-name control (for example another Kalthoum), and a live/studio pair.
3. **Score each source:** precision and recall for artist, edition, and recording identity, plus new verified fields. Count timeouts separately.
4. **Acceptance:** recall at 1 ≥ 0.95 for confirmed full-name variants; **zero** false joins on controls; distinct performances keep their IDs; warm owned-search p95 within 10% of baseline; search unchanged with providers offline.

## Slices

- **E1 · Normalization + alias index.** Versioned key v1, alias table `(artist_id, text, script, lang, source, credited_release_id?)`, owned-index integration, fixtures for Arabic marks, French accents, Amharic, ensembles, near-name controls. No provider calls.
- **E2 · Wikidata crosswalk + credited names + one artist page.** Resolve QID from existing MBIDs, fan out to the provider IDs, import MB aliases/credits and Discogs ANVs into the scoped cache. Merge confirmed Navidrome artist entries into one Discair artist; old IDs redirect to it in server and clients. Owner-correction API wins over everything. Acquisition hook queues new artists/albums for the cache worker.
- **E3 · Recording and edition identity.** AcoustID (`fpcalc` over the library, approved, read-only, background, paced) and ISRC for recordings; weighted edition scorer; per-field source links; release vs. recording dates.
- **E4 · Strongest enrichment source.** Pick from measured gains (likely Discogs credits or Apple localized bios); cached, paced, failure-isolated. Tier 3 as static links per artist.

## Owner decisions · 2026-12-05

- `fpcalc` fingerprinting over the library: approved.
- Local provider data: approved for owned artists and neighbors only, kept current by the worker; no whole dumps.
- Matching method is flexible; the required outcome is one page per artist across spellings, with maximal verified metadata.
