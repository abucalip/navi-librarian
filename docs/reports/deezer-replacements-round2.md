# Deezer replacement candidates — round 2

Draft addition · 21 December 2026 · Server baseline `8c8c1812`

Independent second-round follow-up to `deezer-replacements.md`. The main report was extended after this review with Apple Music API, iTunes Search, Chartmetric, Discogs, Qobuz, SoundCloud and Viberate, so its candidate list now overlaps with Chartmetric, Viberate, Cyanite, Songstats, TiVo and AllMusic below. Everything else here was not in the report or already in use (MusicBrainz, ListenBrainz, Discogs, Apple Music/iTunes, Qobuz, Deezer, Cover Art Archive, AcoustID, Wikipedia/Wikidata, CritiqueBrainz, Navidrome, slskd and the radio/editorial feeds).

## Best new leads

| Provider | What it adds | Access and cost | Priority |
|---|---|---|---|
| [Chartmetric](https://apidocs.chartmetric.com/) | Scored similar artists (audience / mood / genre / musicality weights); artist top tracks (`cm`, `youtubeforartist`, `tiktok`); track and artist popularity; `/api/search` accepts Deezer, Apple Music and Spotify URLs | REST API + token. Prepaid: $0.01 per request, $5 free credit (500 requests), no monthly fee. Fixed plans from $350/month ([pricing](https://chartmetric.com/plans/api)). | High — test first |
| [MassiveMusic API](https://docs.massivemusic.com/reference/introduction) (ex-7digital) | Licensed catalogue: artist details and releases, complete track listings, release details in batch, artwork, previews; playlist and interactive radio endpoints | REST. `oauth_consumer_key` under a commercial agreement; prototype keys rate-limited (docs example 4,000 requests/day). | High for tracklists / artwork |
| [Boomplay Open API](https://developer.boomplay.com/) | Pan-African catalogue: search, album by UPC with tracklist / artwork / release date / genres, artist albums and tracks, tracks by ISRC, stream counts, weekly charts | `app_id` + OAuth token after app registration. Pricing not published. [TuneCore lists](https://support.tunecore.com/hc/en-ca/articles/115006509207-Boomplay) Algeria and Tunisia among Boomplay territories. No biography or similar-artist endpoint. | High for regional metadata |
| [Viberate](https://www.viberate.com/mcp-server/documentation/) | Bio and links; top tracks on Spotify, YouTube, YouTube Music, Shazam and SoundCloud; audience metrics; events. Its [REST listing](https://apis.apievangelist.com/store/viberate-viberate-api/) also has `/artist/{uuid}/viberate/similar-artists` | REST with `Access-Key`, or MCP. MCP free: 10 calls/month; paid from €25/month (yearly billing), 30 or 300 calls/day ([plans](https://www.viberate.com/mcp-server/)). The MCP tool list I read has no similar-artists tool. | Medium |
| [Songlink/Odesli](https://api.song.link/v1-alpha.1/links) | Cross-platform track and album links, including from Deezer URLs; fills the lost direct-link gap | Keyless access is gone. Our probe got HTTP 401 on 21 December 2026; third-party changelogs date the keyless retirement to 3 October 2026. Ask developers@song.link for a key. | Medium for links |
| [Cyanite](https://cyanite.ai/blog/music-analysis-api) | Audio similarity search and tagging (mood, genre, BPM) using uploaded audio or a link | GraphQL API; €290/month base, quoted by catalogue size. Works from audio, not artist names. | Medium, experimental |

## Other new options

| Provider | Potential use | Access / limitation |
|---|---|---|
| [TiVo Music Metadata](https://business.tivo.com/products-solutions/metadata/music-metadata) | Biographies, discographies, album reviews, artist images and album artwork, credits, standard IDs | Enterprise commercial licence; contact sales. |
| [Songstats Enterprise API](https://developers.stats.company/) | Artist / track statistics, top tracks, audience, charts across streaming services | API key; enterprise sales (api@songstats.com). No similar-artist endpoint seen. |
| [Musixmatch Pro API](https://docs.musixmatch.com/) | Artist, album and track metadata; country charts; lyrics | Commercial API. Current docs list `artist.albums.get`, `chart.tracks.get`, etc. but no related-artist endpoint (the legacy `artist.related.get` is gone). |
| [Bandsintown API](https://help.artists.bandsintown.com/en/articles/9186477-api-documentation) | Artist photo, follower count and events | Free `app_id`; event-oriented, not a metadata catalogue. |
| [Beatport API](https://marketing.beatport.com/media/Tutorial/BeatportAPI.pdf) | Electronic-only releases, charts and tracklists | Official partner API; niche. |
| [Jamendo API](https://developer.jamendo.com/v3.0/tracks/similar) | Creative Commons catalogue; similar tracks by track id | Independent catalogue only; not a replacement for mainstream or regional coverage. |
| [Audiomack](https://audiomack.com/data-api/docs) | Search, charts, artist uploads, artist bio | OAuth 1.0a; an unauthenticated probe returned 401 "Invalid consumer key". No similar-artist endpoint in its docs. |
| [Audius](https://docs.audius.co/api) | Free open API; `/users/{id}/related` and `/tracks/{track_id}/related`; open track search | Probe: weak artist identity (below). No OAuth needed. |
| [JioSaavn web API](https://www.jiosaavn.com/api.php) (unofficial) | Artist top songs, similar artists, biography, image | Unofficial internal API, no key. Probe: weak Arabic and Algerian results (below); South Asian catalogue. |
| [KKBOX Open API](https://developer.kkbox.com/) | Artist metadata, albums, top tracks | App token; Asia focus. Unauthenticated probe returned 403. |
| [NetEase Cloud Music API](https://github.com/Binaryify/NeteaseCloudMusicApi) (unofficial) | Similar artists and songs, search | Unofficial, China-focused. |
| [Shazam](https://github.com/LeMetadatarr/xazam/blob/dev/docs/api.md) (unofficial) | Similar tracks, top tracks, charts | No official server-side metadata API found; ShazamKit is an on-device SDK. Our public web probe returned 404. |
| [SecondHandSongs API](https://secondhandsongs.com/page/API) | Cover and original relationships, artist relations and pictures | API key. Useful for lineage, not a Deezer replacement. |
| [Setlist.fm API](https://api.setlist.fm/docs/1.0/index.html) | Setlists and tour history | Free API key for non-commercial use; adjacent, not a replacement. |
| [AcousticBrainz](https://acousticbrainz.org/) | Audio features, mood and genre per MusicBrainz recording | Collection stopped in 2022; the API and dumps are a frozen dataset, not a live replacement. |

## Live probes

Public queries only, no accounts or credentials. Counts are rows returned, not catalogue totals.

| Service | What was tested | Result |
|---|---|---|
| Audius | Artist search and track search for the eight sample artists | Weak identity. Coldplay's best user match was an unverified account with 4 tracks and 193 followers; Cheb Mami, Idir, Fairuz, Khaled, Warda and Lounès Matoub returned unrelated accounts; Oum Kalthoum / أم كلثوم had no user match. Track search mostly returned remixes or user uploads. The related-artist and related-track endpoints exist and are free, but regional coverage is unusable. |
| JioSaavn | `search.getArtistResults` + `artist.getArtistPageDetails` | Reachable and returns `topSongs`, `similarArtists`, bio and image. Exact-name regional matches worked for Cheb Mami, Khaled, Lounès Matoub and أم كلثوم / Oum Kalthoum; Idir, Fairuz and Warda did not resolve to the expected artist in the first results. Similar artists were often unrelated: Cheb Mami → The Romantics, Tata Young, Chris Norman; Khaled → Toto Cutugno, Neil Sedaka, Dan Seals. Top songs: 0 for Cheb Mami, Lounès Matoub and Oum Kalthoum, 10 for Khaled, 1 for Coldplay. |
| Songlink/Odesli | `GET /v1-alpha.1/links` with a valid Apple Music track URL | HTTP 401. The free/keyless API is no longer usable. |
| Audiomack | `GET /v1/search?q=Coldplay` | HTTP 401 "Invalid consumer key". |
| KKBOX | `GET /v1.1/search?q=Coldplay&type=artist` without a token | HTTP 403. |
| AcousticBrainz | Site and API | Online, but data collection stopped in 2022. |
| Shazam web | Search endpoint | HTTP 404. |
| Music-Map | Artist page | HTML responds; no official API. |

## Ruled out

- Songkick: public API retired; new API-key applications are suspended.
- AllMusic: its metadata comes from TiVo (listed above); no separate API.
- WhoSampled, RateYourMusic, Bandcamp: no public data API.
- Music-Map / Gnod: web pages only.
- Every Noise at Once: static genre map, no API.
