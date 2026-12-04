"""Direct tests for the discovery store and its feedback actions."""

import sqlite3

import pytest

from discovery.store import init_discovery_db, read_feedback_rows, save_feedback, set_feedback


def music_key(value):
    return value.strip().casefold()


def test_init_preserves_existing_tables_and_feedback(tmp_path):
    database_path = tmp_path / "discovery.sqlite3"
    init_discovery_db(database_path)
    with sqlite3.connect(database_path) as db:
        db.execute(
            "INSERT INTO discovery_feedback "
            "(scope, artist_key, artist, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("artist", "björk", "Björk", "not_for_me_artist", 10, 10),
        )

    init_discovery_db(database_path)

    with sqlite3.connect(database_path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables == {"discovery_feedback", "discovery_lists", "discovery_acquisitions"}
    assert read_feedback_rows(database_path) == [{
        "scope": "artist", "artist_key": "björk", "album_key": "",
        "artist": "Björk", "album": "", "status": "not_for_me_artist",
        "metadata": {}, "created_at": 10, "updated_at": 10,
    }]


def test_save_feedback_updates_normalized_row_and_keeps_creation_time(tmp_path):
    database_path = tmp_path / "discovery.sqlite3"
    init_discovery_db(database_path)
    save_feedback(
        database_path, "album", " BJÖRK ", " Debut ", "for_me",
        music_key=music_key, now_fn=lambda: 10,
    )
    save_feedback(
        database_path, "album", "Björk", "Debut", "not_for_me", {"note": "écouté"},
        music_key=music_key, now_fn=lambda: 20,
    )

    assert read_feedback_rows(database_path) == [{
        "scope": "album", "artist_key": "björk", "album_key": "debut",
        "artist": "Björk", "album": "Debut", "status": "not_for_me",
        "metadata": {"note": "écouté"}, "created_at": 10, "updated_at": 20,
    }]


def test_feedback_actions_remove_only_bookmarks(tmp_path):
    database_path = tmp_path / "discovery.sqlite3"
    init_discovery_db(database_path)

    def apply_feedback(action, metadata_json="{}"):
        return set_feedback(
            database_path, " Björk ", " Debut ", action, metadata_json, music_key=music_key,
        )

    assert apply_feedback("save", '{"source": "test"}') == {
        "ok": True, "action": "save", "artist": "Björk", "album": "Debut",
    }
    assert read_feedback_rows(database_path)[0]["metadata"] == {"source": "test"}
    assert apply_feedback("remove_for_me")["ok"]
    assert read_feedback_rows(database_path) == []
    assert apply_feedback("dismiss", "invalid JSON")["ok"]
    assert apply_feedback("dismiss_artist", "[]")["ok"]
    assert apply_feedback("remove_for_me")["ok"]
    assert apply_feedback("remove_for_me")["ok"]
    assert {(row["scope"], row["status"]) for row in read_feedback_rows(database_path)} == {
        ("album", "not_for_me"), ("artist", "not_for_me_artist"),
    }
    assert all(row["metadata"] == {} for row in read_feedback_rows(database_path))


@pytest.mark.parametrize(
    ("artist", "album", "action", "expected_error"),
    [
        ("Björk", "Debut", "unknown", "action must be save, dismiss, dismiss_artist, or remove_for_me"),
        ("Björk", " ", "save", "artist and album are required"),
    ],
)
def test_invalid_feedback_request_creates_no_store(tmp_path, artist, album, action, expected_error):
    database_path = tmp_path / "discovery.sqlite3"
    assert set_feedback(database_path, artist, album, action, music_key=music_key) == {
        "ok": False, "error": expected_error,
    }
    assert not database_path.exists()
