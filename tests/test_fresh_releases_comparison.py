"""Aggregate evidence includes duplicates, partial dates, upcoming and invalid rows."""

from datetime import date
import json
from pathlib import Path
import subprocess
import sys

import pytest

from discovery.fresh_releases import compare_releases, date_precision
from integrations.listenbrainz.fresh_releases import parse_releases

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("value,precision", [("2026", "year"), ("2026-02", "month"),
    ("2024-02-29", "day"), ("2026-02-29", "unknown"), ("0000", "unknown"),
    ("2026-13", "unknown"), ("2026-2", "unknown"), (None, "unknown"), ("", "unknown")])
def test_date_precision(value, precision):
    assert date_precision(value) == precision


def test_captured_aggregate_evidence():
    lb = parse_releases(json.loads((FIXTURES / "listenbrainz_fresh_releases.json").read_text()))
    mb = json.loads((FIXTURES / "musicbrainz_new_releases_comparison.json").read_text())["items"]
    report = compare_releases(lb, mb, today=date(2026, 11, 29))
    assert report == json.loads((FIXTURES / "fresh_releases_comparison_report.json").read_text())
    assert report["overlap"] == 1
    assert report["personal_only"] == 3
    assert report["musicbrainz_only"] == 1
    assert report["personal"]["unique_eligible"] == 4
    assert report["personal"]["definitely_upcoming"] == 2


def test_comparison_never_guesses_missing_ids_and_uses_highest_precision():
    base = {"artist": "Artist", "album": "Album", "primary_type": "Album"}
    mbid = "00000000-0000-4000-8000-000000000001"
    lb = [{**base, "release_group_mbid": mbid, "release_date": "2026"},
          {**base, "release_group_mbid": mbid.upper(), "release_date": "2026-12-01"},
          {**base, "release_group_mbid": None, "release_date": "2026-12-01"}]
    mb = [{**base, "mbid": None, "first_release_date": "2026-12-01"}]
    assert compare_releases(lb, mb, today=date(2026, 12, 1))["personal"]["definitely_upcoming"] == 0
    report = compare_releases(lb, mb, today=date(2026, 11, 30))
    assert report["personal"]["definitely_upcoming"] == 1
    assert report["overlap"] == 0
    assert report["personal"]["ineligible_rows"] == 1


def test_cli_outputs_only_aggregates_and_sanitizes_invalid_inputs(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "compare_fresh_releases.py"
    args = [sys.executable, str(script), "--personal", str(FIXTURES / "listenbrainz_fresh_releases.json"),
            "--musicbrainz", str(FIXTURES / "musicbrainz_new_releases_comparison.json"), "--today", "2026-11-29"]
    result = subprocess.run(args, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["overlap"] == 1
    assert "Fixture Artist" not in result.stdout
    invalid = tmp_path / "bad.json"
    invalid.write_text('secret')
    args[args.index("--personal") + 1] = str(invalid)
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert "secret" not in result.stderr


def test_live_capture_path_uses_persistent_cache_without_storing_credentials(tmp_path, monkeypatch):
    import httpx
    from scripts import compare_fresh_releases as cli
    from integrations.listenbrainz.fresh_releases import fresh_releases

    calls = []
    raw = json.loads((FIXTURES / "listenbrainz_fresh_releases.json").read_text())
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json=raw)))
    monkeypatch.setenv("LISTENBRAINZ_USERNAME", "fixture-owner")
    monkeypatch.setenv("LISTENBRAINZ_TOKEN", "private-fixture-token")
    monkeypatch.setattr(cli, "fresh_releases", lambda *args, **kwargs: fresh_releases(*args, **kwargs, client=client))
    cache = tmp_path / "cache.json"
    first = cli.fetch_personal(cache)
    assert cli.fetch_personal(cache) == first
    assert len(calls) == 1
    assert "private-fixture-token" not in cache.read_text()
    assert "fixture-owner" not in cache.read_text()
    monkeypatch.delenv("LISTENBRAINZ_TOKEN")
    with pytest.raises(ValueError, match="unconfigured"):
        cli.fetch_personal(cache)


def test_oversized_snapshot_is_refused(tmp_path, monkeypatch):
    from scripts import compare_fresh_releases as cli

    snapshot = tmp_path / "oversized.json"
    snapshot.write_text(" " * 101)
    monkeypatch.setattr(cli, "MAX_RESPONSE_BYTES", 100)
    with pytest.raises(ValueError, match="too large"):
        cli.read_snapshot(snapshot)
