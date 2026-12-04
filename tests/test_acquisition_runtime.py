"""Exercise acquisition wiring with a real temporary state store and filesystem."""

from unittest.mock import Mock

import pytest

from acquisition.import_service import import_completed_source_locked
from acquisition.runtime import AcquisitionRuntime


@pytest.fixture
def runtime(tmp_path):
    return AcquisitionRuntime(
        db_path=lambda: tmp_path / "state.sqlite3",
        music_dir=lambda: tmp_path / "music",
        settings_read=dict,
        settings_defaults={},
    )


def test_queue_and_status_share_the_dismissal_guard(runtime, monkeypatch):
    post = Mock()
    monkeypatch.setattr("acquisition.runtime.httpx.post", post)
    files = [{"filename": "Album/01.flac", "size": 4}]
    runtime.save_job("Artist", "Album", "dismissed")

    assert runtime.queue_candidate_unless_dismissed(
        "Artist", "Album", "http://slskd", {}, "peer", files,
    ) is None
    post.assert_not_called()
    assert not runtime.update_status("Artist", "Album", "downloading")
    assert runtime.reactivate_dismissed("Artist", "Album")
    assert runtime.queue_candidate_unless_dismissed(
        "Artist", "Album", "http://slskd", {}, "peer", files,
    ) is post.return_value


def test_skip_is_visible_to_the_watcher_only_for_eligible_downloads(runtime):
    runtime.save_job("Artist", "Album", "downloading",
                     candidate={"fallback_candidates": [{"username": "second"}]})
    runtime.save_job("Artist", "Other Album", "downloading")

    assert runtime.request_skip("Artist", "Album")["status"] == "skip_requested"
    assert runtime.skip_requested("Artist", "Album")
    assert not runtime.request_skip("Artist", "Other Album")["ok"]
    assert not runtime.skip_requested("Artist", "Other Album")


@pytest.mark.parametrize("state, expected", [
    ("downloading", "imported"),
    ("dismissed", "dismissed"),
    ("unsafe_destination", "failed"),
])
def test_album_import_respects_dismissal_and_canonical_destination(runtime, tmp_path, monkeypatch, state, expected):
    source = tmp_path / "downloads" / "Album"
    source.mkdir(parents=True)
    downloaded = source / "01.flac"
    downloaded.write_bytes(b"test")
    runtime.music_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if state == "unsafe_destination":
        (runtime.music_dir / "Artist").symlink_to(outside, target_is_directory=True)
    else:
        runtime.save_job("Artist", "Album", state)
    candidate = {"username": "peer", "folder": "Album", "files": [{"filename": "Album/01.flac", "size": 4}]}
    monkeypatch.setattr("acquisition.import_service.notify_imported", Mock())
    import_locked = Mock(wraps=import_completed_source_locked)
    monkeypatch.setattr("acquisition.runtime.import_completed_source_locked", import_locked)

    assert runtime.import_completed_source("Artist", "Album", source, runtime.music_dir, candidate) == expected

    if state == "dismissed":
        import_locked.assert_not_called()
    if expected == "imported":
        assert (runtime.music_dir / "Artist" / "Album" / "01.flac").read_bytes() == b"test"
        assert not downloaded.exists()
        assert runtime.list_jobs()[0]["status"] == "imported"
    else:
        assert downloaded.read_bytes() == b"test"
        assert not list(outside.iterdir())
