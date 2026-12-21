# D5 · Deezer cutoff benchmark · 21 December 2026

**Keep Deezer enabled while available.** The simulated YouTube Music-first replacement lost 34 of 52 owned-neighbor hits in aggregate. Test TIDAL first for related artists before cutover. It matched Deezer's total, with higher latency and one fewer confirmed seed. No provider order or settings changed.

| Provider | Confirmed seeds | Useful @15 | Owned hits | Seeds with songs | p95 ms | Wrong / judged |
|---|---:|---:|---:|---:|---:|---:|
| Deezer | 9/10 | 5.5 | 52 | 9/10 | 1,282 | 0/9 |
| YouTube Music | 8/10 | 1.5 | 18 | 8/10 | 2,880 | 0/8 |
| TIDAL | 8/10 | 4.9 | 52 | 8/10 | 2,348 | 0/8 |
| MusicAtlas | 1/10 | 0.3 | 2 | — | 4,098 | — |
| TasteDive | 3/10 | 1.0 | 8 | — | 1,085 | — |
| Simulated fallback | 8/10 | 1.6 | 18 | 8/10 | — | 0/8 |

Run `.venv/bin/python -m scripts.deezer_benchmark --env-file ../config.env` from the server checkout. One live pass used the production clients, shared quota gate and a read-only 803-artist Navidrome index. The JSON includes per-seed scores. The simulation takes the first nonempty result per facet in plan order after Deezer, excluding ListenBrainz and request deadlines.

- Western (Coldplay, The Beatles), Arabic (أم كلثوم, Cheb Mami), Amazigh (Idir, Tinariwen), locally MBID-less (Salim Halali, Radiohead), ambiguous (Khaled, Phoenix). Only Deezer resolved Khaled. Only TasteDive returned neighbors for أم كلثوم, with insufficient identity evidence.
- Confirmation requires a known song or two distinct curated peers. Utility averages distinct curated peer matches in the first 15 per seed. Lists were curated during this run, so both measures are exploratory. Wrong matches require a known conflicting song for Khaled or Phoenix. Unknowns stay outside that denominator. Zero detected conflicts gives limited assurance.
- Owned hits count unique unambiguous non-seed artists per list before queue caps, without checking playable tracks. Song coverage requires at least one track.
- Nearest-rank p95 is the maximum at this sample size, including pacing, all supported facets and failures. Local guards skipped Khaled for all replacements and three more mononyms for both name-only providers. MusicAtlas failed on three of six attempts.
