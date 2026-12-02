"""Tests for saving Discair-generated local mix editions to the Inbox (LB-28)."""

from contextlib import closing
from datetime import datetime, timezone
from math import nan

import pytest

from app.services.playlist_reconcile import PlaylistReconciler
from discovery.local_mix_inbox import (
    LOCAL_CREATOR,
    REDISCOVER_RECIPE,
    REDISCOVER_TITLE,
    LocalMixRecipe,
    local_feed_key,
    save_local_mix_edition,
    save_rediscover_edition,
)
from discovery.playlist_inbox import edition_detail, list_items
from discovery.rediscover_library import build_rediscover_mix
from discovery.search.index import OwnedData
from intelligence.insights.forgotten_gems import DAY
from intelligence.store import ensure_store, open_readonly
from intelligence.store.playlist_editions import (
    get_edition,
    get_managed_copy,
    list_current_editions,
)
from test_playlist_sync import Navidrome

NOW = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc).timestamp()
NEXT_WEEK = NOW + 7 * DAY
MBID_1 = "00000000-0000-4000-8000-000000000101"
MBID_2 = "00000000-0000-4000-8000-000000000102"
MBID_3 = "00000000-0000-4000-8000-000000000103"


def _song(song_id, name, artist, album, *, mbid=None, plays=0, last_played=None, year=2001, duration=210):
    return {
        "id": song_id,
        "name": name,
        "artist": artist,
        "artist_id": f"artist-{artist.lower().replace(' ', '-')}",
        "album": album,
        "album_id": f"album-{album.lower().replace(' ', '-')}",
        "recording_mbid": mbid,
        "plays": plays,
        "last_played": last_played,
        "year": year,
        "duration": duration,
        "starred": False,
        "rating": None,
    }


def _library():
    return OwnedData(
        generation=1,
        built_at=NOW,
        artists=(),
        albums=(),
        songs=(
            _song("s-fav-1", "Dormant Anthem", "Artist A", "Album A", mbid=MBID_1, plays=12, last_played=NOW - 120 * DAY),
            _song("s-neg-1", "Untagged Gem", "Artist B", "Album B", mbid=None, plays=0, last_played=None, year=1998),
            _song("s-fav-2", "Old Classic", "Artist C", "Album C", mbid=MBID_2, plays=9, last_played=NOW - 90 * DAY),
            _song("s-recent", "Played Yesterday", "Artist D", "Album D", mbid=MBID_3, plays=10, last_played=NOW - 2 * DAY),
        ),
    )


def _nav_songs(owned):
    rows = []
    for song in owned.songs:
        row = {
            "id": song["id"],
            "title": song["name"],
            "artist": song["artist"],
            "album": song["album"],
            "duration": song["duration"],
        }
        if song.get("recording_mbid"):
            row["musicBrainzId"] = song["recording_mbid"]
        rows.append(row)
    return rows


@pytest.fixture
def store_path(tmp_path):
    path = tmp_path / "intelligence.sqlite3"
    ensure_store(path)
    return path


def _count_editions(path):
    with closing(open_readonly(path)) as db:
        return db.execute("SELECT COUNT(*) FROM playlist_editions").fetchone()[0]


def test_save_rediscover_edition_persists_discair_attribution_and_private_copy(store_path):
    owned = _library()
    nav = Navidrome()
    expected_ids = tuple(match.song_id for match in build_rediscover_mix(owned, now=NOW))
    assert expected_ids == ("s-fav-1", "s-neg-1", "s-fav-2")

    result = save_rediscover_edition(
        store_path,
        owned,
        edition_key="2026-11-24",
        now=NOW,
        navidrome=nav.client(),
    )

    assert result.state == "synced"
    assert result.edition_id is not None
    assert result.sync is not None and result.sync.playlist_id is not None

    with closing(open_readonly(store_path)) as db:
        current = list_current_editions(db)
        assert len(current) == 1
        edition = current[0]
        assert edition.id == result.edition_id
        assert edition.snapshot.source_kind == "local"
        assert edition.snapshot.source_key == REDISCOVER_RECIPE
        assert edition.snapshot.edition_key == "2026-11-24"
        assert edition.snapshot.metadata == {
            "title": REDISCOVER_TITLE,
            "creator": LOCAL_CREATOR,
            "source_patch": REDISCOVER_RECIPE,
            "generated_at": datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat(),
        }
        summaries = list_items(current, owned, {}, NOW)
        assert len(summaries) == 1
        assert summaries[0]["source_kind"] == "local"
        assert summaries[0]["creator"] == LOCAL_CREATOR
        assert summaries[0]["title"] == REDISCOVER_TITLE
        assert summaries[0]["total_count"] == summaries[0]["owned_count"] == 3

        detail = edition_detail(edition, owned, {}, lambda value: value.casefold(), NOW)
        assert [row["song_id"] for row in detail["tracks"]] == list(expected_ids)
        assert all(row["match_state"] == "owned" for row in detail["tracks"])

    playlist = nav.playlists[result.sync.playlist_id]
    assert playlist["name"] == REDISCOVER_TITLE
    assert playlist.get("public") is not True
    assert [entry["id"] for entry in playlist["entry"]] == list(expected_ids)


def test_retry_after_interrupted_create_reuses_edition_and_single_navidrome_copy(store_path):
    owned = _library()
    nav = Navidrome()
    nav.drop_create_reply = True

    first = save_rediscover_edition(
        store_path,
        owned,
        edition_key="2026-11-24",
        now=NOW,
        navidrome=nav.client(),
    )
    assert first.state == "pending"
    assert first.edition_id is not None
    assert _count_editions(store_path) == 1
    assert len(nav.playlists) == 1

    nav.drop_create_reply = False
    retry = save_rediscover_edition(
        store_path,
        owned,
        edition_key="2026-11-24",
        now=NOW + 300,
        navidrome=nav.client(),
    )
    assert retry.state == "synced"
    assert retry.edition_id == first.edition_id
    assert _count_editions(store_path) == 1
    assert len(nav.playlists) == 1

    with closing(open_readonly(store_path)) as db:
        edition = get_edition(db, first.edition_id)
        assert edition.fetched_at == NOW
        assert edition.snapshot.metadata["generated_at"] == datetime.fromtimestamp(NOW, tz=timezone.utc).isoformat()

    repeat = save_rediscover_edition(
        store_path,
        owned,
        edition_key="2026-11-24",
        now=NOW + 600,
        navidrome=nav.client(),
    )
    assert repeat.state == "synced"
    assert repeat.edition_id == first.edition_id
    assert repeat.sync.playlist_id == retry.sync.playlist_id
    assert len(nav.playlists) == 1


def test_next_scheduled_edition_reuses_same_navidrome_playlist(store_path):
    owned_week_1 = _library()
    nav = Navidrome()

    week_1 = save_rediscover_edition(
        store_path,
        owned_week_1,
        edition_key="2026-11-24",
        now=NOW,
        navidrome=nav.client(),
    )
    assert week_1.state == "synced"
    playlist_id = week_1.sync.playlist_id

    # Playing s-fav-1 recently drops it from the next scheduled edition.
    owned_week_2 = OwnedData(
        generation=2,
        built_at=NEXT_WEEK,
        artists=(),
        albums=(),
        songs=(
            _song("s-fav-1", "Dormant Anthem", "Artist A", "Album A", mbid=MBID_1, plays=13, last_played=NEXT_WEEK - DAY),
            _song("s-neg-1", "Untagged Gem", "Artist B", "Album B", mbid=None, plays=0, last_played=None, year=1998),
            _song("s-fav-2", "Old Classic", "Artist C", "Album C", mbid=MBID_2, plays=9, last_played=NOW - 90 * DAY),
        ),
    )
    week_2 = save_rediscover_edition(
        store_path,
        owned_week_2,
        edition_key="2026-12-01",
        now=NEXT_WEEK,
        navidrome=nav.client(),
    )
    assert week_2.state == "synced"
    assert week_2.edition_id != week_1.edition_id
    assert week_2.sync.playlist_id == playlist_id
    assert len(nav.playlists) == 1
    assert _count_editions(store_path) == 2

    playlist = nav.playlists[playlist_id]
    assert playlist["name"] == REDISCOVER_TITLE
    assert playlist.get("public") is not True
    assert [entry["id"] for entry in playlist["entry"]] == ["s-fav-2", "s-neg-1"]

    with closing(open_readonly(store_path)) as db:
        assert get_edition(db, week_1.edition_id).snapshot.edition_key == "2026-11-24"
        assert list_current_editions(db)[0].id == week_2.edition_id


def test_empty_generation_and_unavailable_index_retain_prior_edition_and_copy(store_path):
    owned = _library()
    nav = Navidrome()
    initial = save_rediscover_edition(
        store_path,
        owned,
        edition_key="2026-11-24",
        now=NOW,
        navidrome=nav.client(),
    )
    assert initial.state == "synced"
    playlist_id = initial.sync.playlist_id
    original_entries = list(nav.playlists[playlist_id]["entry"])

    recent_only = OwnedData(
        generation=2,
        built_at=NEXT_WEEK,
        artists=(),
        albums=(),
        songs=(_song("s-recent", "Played Yesterday", "Artist D", "Album D", mbid=MBID_3, plays=10, last_played=NEXT_WEEK - DAY),),
    )
    empty = save_rediscover_edition(
        store_path,
        recent_only,
        edition_key="2026-12-01",
        now=NEXT_WEEK,
        navidrome=nav.client(),
    )
    assert empty.state == "empty"
    assert empty.edition_id == initial.edition_id
    assert empty.sync is None
    assert nav.playlists[playlist_id]["entry"] == original_entries

    nav.requests.clear()
    unavailable = save_rediscover_edition(
        store_path,
        None,
        edition_key="2026-12-08",
        now=NEXT_WEEK + 7 * DAY,
        navidrome=nav.client(),
    )
    assert unavailable.state == "index_unavailable"
    assert unavailable.edition_id == initial.edition_id
    assert not nav.requests
    assert _count_editions(store_path) == 1


def test_reconciler_unlinks_deleted_local_copy_and_next_edition_respects_opt_out(store_path):
    owned = _library()
    nav = Navidrome()
    nav.songs = _nav_songs(owned)
    initial = save_rediscover_edition(
        store_path,
        owned,
        edition_key="2026-11-24",
        now=NOW,
        navidrome=nav.client(),
    )
    assert initial.state == "synced"
    del nav.playlists[initial.sync.playlist_id]

    assert PlaylistReconciler(store_path).run_once(nav.client()) is None
    with closing(open_readonly(store_path)) as db:
        link = get_managed_copy(db, local_feed_key(REDISCOVER_RECIPE))
        assert link is not None and link.unlinked is True

    next_run = save_rediscover_edition(
        store_path,
        owned,
        edition_key="2026-12-01",
        now=NEXT_WEEK,
        navidrome=nav.client(),
    )
    assert next_run.state == "unlinked"
    assert next_run.edition_id != initial.edition_id
    assert not nav.playlists


def test_snapshot_only_save_and_input_validation(store_path):
    owned = _library()
    saved = save_rediscover_edition(store_path, owned, edition_key="2026-11-24", now=NOW)
    assert saved.state == "saved"
    assert saved.edition_id is not None
    assert saved.sync is None

    blank_recipe = LocalMixRecipe(" ", REDISCOVER_TITLE, lambda _: ())
    with pytest.raises(ValueError, match="Recipe key"):
        save_local_mix_edition(store_path, blank_recipe, owned, edition_key="2026-11-24", now=NOW)
    with pytest.raises(ValueError, match="Scheduled edition key"):
        save_rediscover_edition(store_path, owned, edition_key=" ", now=NOW)
    with pytest.raises(ValueError, match="finite"):
        save_rediscover_edition(store_path, owned, edition_key="2026-11-24", now=nan)
