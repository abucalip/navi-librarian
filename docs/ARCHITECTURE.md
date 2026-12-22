# Architecture

Paths are relative to the repository root. Use this map to jump directly to source files and their focused `pytest` modules.

## Server

| Area | Start here | Focused tests |
| --- | --- | --- |
| HTTP and authentication | `app/main.py`, `app/api/auth.py`, `app/security/` | `tests/test_app_auth.py`, `tests/test_app_login_middleware.py` |
| Worker and scheduled jobs | `app/worker.py`, `app/worker_schedule.py`, `app/services/` | `tests/test_worker*.py` |
| Discovery, lenses, and feedback | `discovery/refresh.py`, `discovery/lenses.py`, `discovery/lens_service.py`, `discovery/pick_why.py`, `discovery/new_count.py`, `app/api/discovery.py`, `app/api/feedback.py` | `tests/test_api_discovery_injection.py`, `tests/test_discovery_new_count.py`, `tests/test_api_feedback_routes.py` |
| Discovery SQLite schema and feedback persistence | `discovery/store.py` | `tests/test_discovery_store_feedback.py` |
| Discovery list reads, Deep Dives bridge, and refresh dispatch | `discovery/list_payload.py`, `discovery/deep_dive_bridge.py`, `discovery/refresh.py` | `tests/test_discovery_list_payload.py`, `tests/test_discovery_refresh_guard.py` |
| Owned library index, search, artist/album pages, songs browsing | `discovery/search/`, `app/api/search.py`, `app/api/library.py` | `tests/test_api_search_routes.py`, `tests/test_api_library_songs.py`, `tests/test_album_inventory_snapshot.py` |
| Multi-disc metadata and box-set sub-disc ownership | `discovery/search/box_sets.py`, `discovery/search/disc_layout.py` | `tests/test_box_sets.py` |
| Library summary counts | `app/api/library_summary.py`, `discovery/search/library_summary.py` | `tests/test_api_library_summary.py` |
| Library shuffle (random owned songs, all or of one genre) | `app/api/library_shuffle.py`, `discovery/search/library_shuffle.py` | `tests/test_api_library_shuffle.py` |
| Album marks (favourite, song ratings; live from Navidrome) | `app/api/album_marks.py` | `tests/test_api_album_marks.py` |
| One song's favourite (live from Navidrome) | `app/api/song_favourite.py` | `tests/test_api_song_favourite.py` |
| Genre artwork from the owned index | `app/services/genre_covers.py`, `discovery/search/genre_page.py` | `tests/test_genre_covers.py`, `tests/test_api_genre_routes.py` |
| Artist crosswalk, scoped refresh, and owner merge decisions | `integrations/artist_crosswalk.py`, `integrations/amar.py`, `integrations/arabic_mediawiki.py`, `integrations/apple_storefront.py`, `integrations/context_links.py`, `app/services/artist_crosswalk_refresh.py`, `intelligence/store/artist_crosswalk.py`, `discovery/search/artist_identity.py`, `discovery/context_links.py` | `tests/test_artist_crosswalk.py`, `tests/test_amar_provider.py`, `tests/test_arabic_mediawiki.py`, `tests/test_east_enrichment.py` |
| Arabic editorial and soundtrack context | `integrations/arab_music_mag.py`, `integrations/elcinema.py`, `app/services/album_review_sources.py` | `tests/test_arabic_editorial_providers.py` |
| Work, recording and edition identity | `discovery/edition_identity.py`, `integrations/musicbrainz/edition_identity.py`, `app/services/edition_identity_refresh.py`, `app/services/recording_audio.py`, `intelligence/store/edition_identity.py` | `tests/test_edition_identity.py` |
| Maqām cards and modal neighbors | `integrations/diarmaqar.py`, `intelligence/store/maqam_cache.py`, `app/api/knowledge.py`, `discovery/search/genre_page.py` | `tests/test_diarmaqar.py` |
| Offline multilingual artist lookup | `discovery/search/multilingual_norm.py`, `discovery/search/artist_lookup.py`, `intelligence/store/artist_aliases.py` | `tests/test_multilingual_artist_search.py` |
| LB Radio Discovery Mix | `app/api/lb_radio.py`, `discovery/lb_radio.py`, `integrations/listenbrainz/discovery_mix.py` | `tests/test_api_lb_radio.py`, `tests/test_listenbrainz_discovery_mix.py` |
| Personal Fresh Releases API and comparison | `app/api/fresh_releases.py`, `discovery/fresh_release_view.py`, `integrations/listenbrainz/fresh_releases.py`, `discovery/fresh_releases.py`, `scripts/compare_fresh_releases.py` | `tests/test_api_fresh_releases.py`, `tests/test_fresh_release_view.py`, `tests/test_listenbrainz_fresh_releases.py`, `tests/test_fresh_releases_comparison.py` |
| Cover Color discovery | `app/api/cover_color.py`, `discovery/cover_color.py`, `integrations/listenbrainz/cover_color.py` | `tests/test_api_cover_color.py`, `tests/test_listenbrainz_cover_color.py` |
| Owned-first Artist Radio | `app/api/artist_radio.py`, `discovery/artist_radio.py`, `integrations/listenbrainz/artist_radio.py` | `tests/test_api_artist_radio.py`, `tests/test_artist_radio.py`, `tests/test_listenbrainz_artist_radio.py` |
| Missing Essentials on artist pages | `discovery/missing_essentials.py`, `integrations/listenbrainz/artist_radio.py`, `discovery/search/artist_page.py`, `discovery/search/artist_sections.py` | `tests/test_missing_essentials.py`, `tests/test_api_search_routes.py`, `tests/test_listenbrainz_artist_radio.py` |
| Rediscover your library | `discovery/rediscover_library.py`, `discovery/local_mix_inbox.py`, `app/services/local_mix_refresh.py`, `intelligence/insights/forgotten_gems.py` | `tests/test_rediscover_library.py`, `tests/test_local_mix_inbox.py`, `tests/test_local_mix_refresh.py` |
| Explicit radio mix previews, saved mixes, deferred export and downloads | `app/api/radio_mixes.py`, `discovery/radio_mixes.py`, `intelligence/store/radio_mixes.py`, `app/services/radio_mix_finalize.py` | `tests/test_radio_mixes.py`, `tests/test_radio_mixes_ui.py` |
| General Navidrome playlists | `app/api/playlists.py`, `integrations/navidrome/playlists.py` | `tests/test_api_playlists.py` |
| Playlist Inbox and rolling copies | `app/api/playlist_inbox.py`, `discovery/playlist_inbox.py`, `discovery/recording_match.py`, `discovery/playlist_sync.py`, `intelligence/store/playlist_editions.py` | `tests/test_api_playlist_inbox.py`, `tests/test_playlist_*.py` |
| ListenBrainz feedback sync and recording exclusions | `integrations/listenbrainz/inbox.py`, `discovery/listenbrainz_feedback.py` | `tests/test_playlist_inbox_refresh.py`, `tests/test_api_lb_radio.py` |
| Scheduled Playlist Inbox import | `app/services/discovery_schedule.py`, `app/services/playlist_inbox_refresh.py` | `tests/test_playlist_inbox_refresh.py` |
| Playlist Inbox downloads | `discovery/playlist_download.py`, `acquisition/track_service.py` | `tests/test_acquisition_track.py` |
| Managed playlist reconciliation | `app/services/playlist_reconcile.py` | `tests/test_playlist_reconcile.py` |
| Recommendation scoring, selection, and response | `discovery/personal_pipeline.py`, `discovery/personal_allocator.py`, `discovery/selection_policy.py`, `discovery/recommendation_payload.py`, `discovery/recommendation_diagnostics.py`, `recommendation/listening_profile.py`, `recommendation/replay.py` | `tests/test_personal_recommendation_pipeline.py`, `tests/test_recommendation*.py` |
| Acquisition, recovery, and import | `acquisition/runtime.py`, `acquisition/album_acquire.py`, `acquisition/orchestration.py`, `acquisition/lifecycle.py`, `acquisition/cleanup.py`, `acquisition/retained_tracks.py`, `acquisition/import_service.py`, `app/api/acquisitions.py` | `tests/test_acquisition_runtime.py`, `tests/test_acquisition_album_acquire.py`, `tests/test_acquisition_safety.py`, `tests/test_acquisition_cleanup.py`, `tests/test_acquisition_routes.py` |
| Acquisition status, monitor recovery, and live progress | `acquisition/state.py`, `acquisition/status_service.py`, `acquisition/track_controls.py` | `tests/test_acquisition_status_service.py`, `tests/test_acquisition_track_controls.py` |
| Multi-peer acquisition, reputation, and staging | `acquisition/multi_peer.py`, `acquisition/peer_reputation.py`, `acquisition/multi_peer_staging.py` | `tests/test_acquisition_multi_peer.py`, `tests/test_acquisition_peer_reputation.py`, `tests/test_acquisition_multi_peer_staging.py` |
| Acquisition dismissal and reviewed queueing | `acquisition/dismiss_service.py`, `acquisition/candidate_queue.py` | `tests/test_acquisition_dismiss_service.py`, `tests/test_acquisition_candidate_queue.py` |
| Knowledge store and enrichment | `intelligence/store/`, `intelligence/jobs/`, `intelligence/ingest/`, `intelligence/knowledge/` (including `influences.py`), `app/api/knowledge.py` | `tests/test_api_knowledge_routes.py`, `tests/test_connections_graph.py`, `tests/test_artist_influences.py` |
| Paths, insights, and artwork | `intelligence/graph/` (including `album_curation.py`), `intelligence/insights/` (including `missing_roots.py`), `intelligence/artwork/`, `discovery/faded_favorites.py`, `app/api/insights.py`, `app/api/artwork.py` | `tests/test_api_insights_routes.py`, `tests/test_faded_favorites.py`, `tests/test_api_artwork_routes.py`, `tests/test_artist_influences.py` |
| Owned artist listening insights and play counts | `app/api/artist_insights.py`, `intelligence/api/artist_insights.py`, `intelligence/taste/artist_stats.py` | `tests/test_artist_insights.py`, `tests/test_library_artists.py` |
| TIDAL, MusicAtlas and TasteDive artist fallbacks | `integrations/keyed_artists.py`, `integrations/provider_gate.py` | `tests/test_keyed_artists.py` |
| YouTube Music artist fallback | `integrations/ytmusic/client.py`, `discovery/search/providers.py`, `discovery/popularity.py` | `tests/test_ytmusic.py` |
| Deezer switch, circuit breaker and artist fallback | `integrations/deezer/gate.py`, `integrations/deezer/artist.py` | `tests/test_deezer_gate.py`, `tests/test_deezer_artist.py` |
| Provider clients and request pacing | `integrations/provider_gate.py`, `integrations/navidrome/`, `integrations/listenbrainz/`, `integrations/musicbrainz/`, `integrations/slskd/` | `tests/test_provider_gate*.py` |
| Album tracklists, years and links | `app/services/album_catalog.py`, `app/services/album_links.py`, `app/services/album_page_sources.py`, `app/services/owned_prefetch.py` | `tests/test_album_catalog.py`, `tests/test_album_links.py`, `tests/test_album_page_sources.py`, `tests/test_owned_prefetch.py` |
| Artist photo and Discogs profile fallbacks | `integrations/artist_metadata.py`, `app/services/artist_photo_sources.py`, `app/api/metadata.py` | `tests/test_artist_metadata.py`, `tests/test_artist_photo_sources.py` |
| Metadata sources and caching | `app/api/metadata.py`, `app/services/album_review_sources.py`, `app/services/apple_artist_bio.py`, `app/services/deezer_artist_bio.py`, `app/services/layered_cache.py`, `discovery/search/cache.py` | `tests/test_album_review_sources.py`, `tests/test_apple_artist_bio.py`, `tests/test_deezer_artist_bio.py` |
| Server-side metadata & cover.jpg editor | `app/services/metadata_editor.py`, `app/services/metadata_health.py`, `app/api/metadata_edit.py` | `tests/test_metadata_editor.py`, `tests/test_metadata_health.py` |
| Radio | `app/api/radio.py`, `integrations/radio/` (directory discovery in `explore.py`, station actions in `explore_station.py`, external metadata feeds in `metadata_feed.py` and `feed_discovery.py`) | `tests/test_api_radio_routes.py`, `tests/test_api_radio_explore.py`, `tests/test_radio_metadata_feed.py` |
| Runtime diagnostics | `app/api/diagnostics.py`, `app/services/runtime_metrics.py`, `app/services/worker_heartbeat.py`, `app/services/worker_status.py` (live worker status) | `tests/test_runtime_metrics.py`, `tests/test_worker_status.py`, `tests/test_worker_heartbeat.py` |
| Settings | `settings/service.py`, `settings/persistence.py`, `settings/music_paths.py`, `app/api/settings.py` | `tests/test_settings*.py` |
| Docker updates | `app/api/docker_update.py`, `integrations/docker_release.py`, `scripts/docker_updater.py` | `tests/test_docker_update*.py` |
| Legacy orchestration (no additions, D-016) | `navidrome_server.py` | `tests/test_app_legacy_import_boundary.py` |

## Clients

| Area | Start here | Focused tests |
| --- | --- | --- |
| Web templates and UI | `app/templates/`, `static/app.js`, `static/radio.js`, `static/listening-room/` | `tests/test_*_ui_contract.py` |
| Web Fresh Releases | `static/fresh-releases.js` | `tests/test_fresh_releases_ui.py` |
| Web Cover Color | `static/cover-color.js` | `tests/test_cover_color_ui.py` |
| Web Playlist Inbox | `static/listening-room/playlist-inbox.js` | `tests/test_api_playlist_inbox.py` |
| Web Artist Radio and Discovery Mix | `static/listening-room/radio-mixes.js`, `static/listening-room/radio-mixes.css` | `tests/test_radio_mixes_ui.py` |
| Android app | Moved to [`abucalip/discair-android`](https://github.com/abucalip/discair-android) | — |
| macOS app | Moved to [`abucalip/discair-macos`](https://github.com/abucalip/discair-macos) | — |

## Tooling

| Area | Start here |
| --- | --- |
| Tests | `tests/` (always run focused `pytest <file>`, never full suite) |
| Affected test selector | `scripts/select_tests.py` | `tests/test_select_tests.py` |
| Store backup and sizing | `scripts/backup_stores.py`, `scripts/store_size_report.py` |
| Performance probes | `scripts/efficiency_inventory.py`, `scripts/efficiency_baseline.py`, `scripts/gate_spacing_check.py` |
| Deezer replacement benchmark | `scripts/deezer_benchmark.py` | `tests/test_deezer_benchmark.py` |
| East owned-search baseline | `scripts/east_probe.py`, `tests/fixtures/east_gold_v1.json` | `tests/test_east_probe.py` |
| Design sources | `docs/design/` |
