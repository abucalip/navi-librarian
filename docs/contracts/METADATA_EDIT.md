# Metadata editing

All paths are relative to `/api/metadata-edit`.

- GET `/album/{id}/musicbrainz-diff?release_mbid=…` includes ordered `release_tracks` with release-track IDs, tag values and optional `length_ms`. Owned `track_diffs` include `mb_track_id`, `manual` and `excluded`.
- POST the same path with `{"release_mbid":"…","track_mapping":{"song-id":"release-track-id"},"excluded_song_ids":["other-song-id"]}` to preview overrides. Unspecified songs use automatic matching.
- POST `/album/{id}/musicbrainz-apply` accepts the same optional mapping and exclusions alongside `selected_album_fields`, `selected_track_fields` and `update_cover`. Exclusions skip all file tags. The cover is folder-wide. Unknown, conflicting, duplicate or unresolved included mappings return 409 before writes.
- GET `/{album|song}/{id}/history?limit=20&before=…` lists pre-edit revisions newest first. Omit the exclusive ID cursor initially. Each entry has `id`, Unix `created_at` and `file_count`. GET `…/history/{revision}` adds `files` with relative paths and tags.
- POST `…/history/{revision}/restore` backs up current tags, restores the listed files and requests a scan. Missing membership blocks restoration. Cover backups are separate.
