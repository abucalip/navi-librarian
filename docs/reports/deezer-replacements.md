# Deezer replacement candidates and probe results

Draft · 21 December 2026 · Server baseline `8c8c1812`

[Deezer confirmed](https://en.deezercommunity.com/features-feedback-44/permission-to-use-deezer-30-second-previews-in-a-music-quiz-game-app-not-video-83699?postid=270089) that unauthenticated public API access ends in January 2027. No exact day was given.

**First trials** — Test MusicAtlas for name-based artist similarity and MusicAPI for artists with a known recording identifier. YouTube Music had the strongest regional results in this small live sample. Its unofficial interface needs a usage and reliability review. TheAudioDB is worth testing for photos.

## What Discair needs

- [Deep Dives](../../discovery/popularity.py) falls back to Deezer when ListenBrainz has no similar artists or the seed lacks a MusicBrainz artist ID (MBID). It requests 15 neighbors and converts their order into [candidate scores](../../discovery/deep_dive_candidates.py). A replacement must preserve ranking. Each suggested artist still needs an MBID and top albums from ListenBrainz to produce an album recommendation.
- [Supplementary picks](../../discovery/deep_dive_bridge.py) in Personal, Classics, New Releases and lenses draw from stored Deep Dives. Their primary ranking can run independently.
- [Similar Artists](../../discovery/search/artist_sections.py) supplies cached neighbors to [Artist Radio](../../app/api/artist_radio.py) outside Lineage mode. [Top Songs](../../discovery/search/top_songs.py) separately needs popular recordings when ListenBrainz has none.
- [Album details](../../app/services/album_page_sources.py) needs complete ordered tracklists for the web popup. Full album pages also use MusicBrainz. Other gaps include artist photos, biographies, cover art, years and links.

## Live probes

Public queries only, with Coldplay as a control. No private library snapshot or authenticated accounts. Counts describe returned rows, not catalogue totals or verified relevance.

| Artist | YouTube Music related artists / songs | First two related artists | TheAudioDB artist search |
|---|---:|---|---|
| Coldplay | 10 / 5 | Birdy, James Bay | Photo URL |
| Cheb Mami | 10 / 5 | Raïna Raï, Sahraoui & Fadela | Photo URL |
| Idir | 10 / 5 | Brahim Tayeb, Slimane Azem | Photo URL |
| Lounès Matoub | 10 / 5 via Matoub Lounes | Cherif Hamani, Lounès Kheloui | Photo URL |
| Fairuz | 9 / 5 | فرقة تكات, Georgette Sayegh | Photo URL |
| أم كلثوم | 10 / 5 via Om Kolthoum | Wadi Al-Safi, Sabah Fakhri | Photo URL |
| Khaled | 10 / 5 | Raïna Raï, Mohamed Lamine | DJ Khaled, rejected |
| Warda | 10 / 5 | Sabah, Fayza Ahmed | No match |

**[YouTube Music](https://ytmusicapi.readthedocs.io/en/latest/reference/browsing.html)** — Used an isolated `ytmusicapi==1.12.0` with English labels, artist-only search and `get_artist`. Counted the initial related and song sections. Checked the first result by name and retried alternate spellings separately. Both أم كلثوم and Oum Kalthoum led to Om Kolthoum. Cheb Khaled led to Khaled. Song order was not independently verified as popularity rank.

**[TheAudioDB](https://www.theaudiodb.com/free_music_api)** — Used the public v1 test key with `search.php` and `track-top10.php`. None of the regional name queries returned top songs. Repeating with `track-top10-mb.php` for the five regional matches gave the same result. Coldplay returned one song both ways. Cheb Khaled and Oum Kalthoum had no artist match. The five regional thumbnail URLs were distinct, but images were not visually checked. The example album lookup `track.php?m=2115888` returned one track. Paid coverage remains unknown. [Premium starts at €8/month](https://www.theaudiodb.com/pricing).

**[TasteDive](https://tastedive.com/read/api)** — An anonymous `/api/similar` request for Cheb Mami returned HTTP 403. Keyed access remains untested. The legacy API advertises 300 requests per hour with a key.

## Other candidates reviewed through documentation

| Provider | Potential use | Access and limitations |
|---|---|---|
| [MusicAtlas](https://musicatlas.ai/developer/docs) | Ranked similar artists from a name, including an audio-based endpoint | API key, 100 requests/day free. Confirm [storage and display rights](https://musicatlas.ai/terms) before caching. |
| [MusicAPI](https://www.musicapi.com/docs/recommendations/recommendations) | Scored artist and track neighbors from playlist co-occurrence | Requires a MusicAPI artist ID or recording ISRC for artist similarity. Local caching supported by model version. [€1 per 1,000 recommendation reads, no minimum](https://musicapi.com/pricing). |
| [TIDAL](https://tidal-music.github.io/tidal-api-reference/) | Similar artists by TIDAL ID | Registered app. Check [branding and attribution](https://developer.tidal.com/documentation/guidelines/guidelines-design-guidelines-3_0) and cache permissions. |
| [Soundcharts](https://developers.soundcharts.com/api/reference/artist/get-similar-artists) | Spotify audience overlap and [popular songs](https://developers.soundcharts.com/mcp/artist/get_artist_songs) | [Starts at $50/month](https://developers.soundcharts.com/pricing?highlight_plan=developer). Verify endpoint eligibility and display rights. |
| [Music Story](https://doc.music-story.com/dataset) | Related artists, recording popularity, biographies, credits and images | [Commercial API with trial](https://doc.music-story.com/api/reference). Confirm dataset access and price. |
| [Fanart.tv](https://api.fanart.tv/) | Artist images and album covers via existing identifiers | Project key. Test regional coverage and image quality. |
| [Musicfetch](https://musicfetch.io/services/anghami/api) | Anghami links and cross-service recording or release matching | [From $50/month](https://musicfetch.io/). No direct public Anghami API verified. |
| Apple Music API (MusicKit) | Ranked `similar-artists`, `top-songs`, album tracklists and artwork via catalog artist views | Requires paid Apple Developer Program ($99/year) for signed JWT tokens. Reuses storefront concepts already used in `integrations/apple_storefront.py`. |
| iTunes Search / Lookup API | Album tracklists, release years, artwork and artist/album IDs | Free, no auth. No similar artists or ranked top songs. |
| [Chartmetric](https://apidocs.chartmetric.com/) | Neighboring/similar artists from cross-platform overlap and playlist co-occurrence | Uses internal `cm_artist_id` (lookup required). Pay-as-you-go at $0.01/credit ($5 free starter credit, premium endpoints 2 credits) or fixed from $350/month. Exact endpoint schemas sit behind auth. |
| Discogs API | Complete ordered album tracklists, years, cover art, artist bios, aliases and links | Free with personal access token and custom `User-Agent` (60 req/min); CC0 monthly XML dumps available. No similar artists or top songs. |
| Qobuz API (v0.2) | Ordered album tracklists (`album/get` with duration and ISRC) and release metadata | Partner `app_id`/`app_secret` (`api@qobuz.com`) required. No native similar-artists or dedicated top-tracks endpoint. |
| [SoundCloud API](https://developers.soundcloud.com) | Public track/artist metadata and related track or artist nodes | OAuth 2.1 `client_credentials`; self-serve app registration requires a paid Artist Pro plan. Weaker fit for structured discographies and album tracklists. |
| Viberate | Similar artists, tracks and genre metadata | Commercial API starts around €300/month (~60 req/min). Expensive relative to MusicAPI or Chartmetric prepaid. |

Lower priority or ruled out: [Spotify](https://developer.spotify.com/personal/documentation/web-api/references/changes/february-2026) (development access restrictions), [Amazon Music](https://developer.amazon.com/docs/music/API_web_overview.html) (closed beta), ReccoBeats (free, no auth, but track-seed/audio-feature recommendations rather than artist similarity), Cyanite (audio/text similarity, B2B from ~€290/month, custom API quotes), Songstats (custom enterprise quotes, no native similar-artists endpoint), TiVo/AllMusic and Gracenote (enterprise licensing), and Napster (legacy music catalog API discontinued after its pivot to AI agents).

## Decision test

Before Deezer access ends, compare the same artists with and without MBIDs, including Arabic and Latin aliases and ambiguous names. Measure correct seed matches, useful neighbors among the first 15, neighbors yielding unowned albums, owned matches for radio, top-song coverage, latency and requests per artist. Review wrong identities separately. The live sample above did not measure end-to-end recommendation quality or compare against Deezer.
