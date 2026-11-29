"""Pure Fresh Releases identity, ownership and calendar boundaries."""

from dataclasses import replace
from datetime import date
import json
from pathlib import Path

import pytest

from discovery.fresh_release_view import release_view
from discovery.search.index import OwnedData
from integrations.listenbrainz.fresh_releases import parse_releases

GROUP = "00000000-0000-4000-8000-000000000001"
RELEASE = "00000000-0000-4000-8000-000000000101"
TODAY = date(2026, 11, 29)
EMPTY = OwnedData(None, 1, (), (), ())


def row(**changes):
    return {"release_group_mbid": GROUP, "release_mbid": RELEASE, "artist": "Artist",
            "album": "Album", "release_date": "2026-11-29", "primary_type": "Album", **changes}


def project(rows, albums=(), **kwargs):
    return release_view(rows, replace(EMPTY, albums=albums), today=TODAY, **kwargs)


def test_fixture_deduplicates_filters_and_keeps_precision():
    fixture = Path(__file__).parent / "fixtures" / "listenbrainz_fresh_releases.json"
    rows = parse_releases(json.loads(fixture.read_text()))
    result = project(rows)
    assert result["total_count"] == 4
    assert [r["date_precision"] for r in result["items"]] == ["day", "month", "year", "day"]
    assert [r["label"] for r in result["items"]] == ["Out now", "Out now", "Upcoming", "Upcoming"]
    assert project(rows, view="upcoming")["total_count"] == 2
    for kind, expected in (("Album", 2), ("EP", 1), ("Single", 1)):
        result = project(rows, release_type=kind, count=1)
        assert result["total_count"] == expected
        assert len(result["items"]) == 1
        assert result["items"][0]["primary_type"] == kind


@pytest.mark.parametrize("released,upcoming,available", [
    ("2026-11-28", False, True), ("2026-11-29", False, True), ("2026-11-30", True, False),
    ("2026-11", False, False), ("2026-10", False, True), ("2026-12", True, False),
    ("2026", False, False), ("2025", False, True), ("2027", True, False),
])
def test_date_bounds(released, upcoming, available):
    item = project([row(release_date=released)])["items"][0]
    assert item["upcoming"] is upcoming
    assert item["acquisition_available"] is available


def test_all_duplicate_editions_join_even_when_more_precise_row_wins():
    rows = [row(release_date="2026"), row(release_mbid=None)]
    item = project(rows, ({"id": "owned", "release_mbid": RELEASE.upper()},))["items"][0]
    assert item["date_precision"] == "day" and item["album_id"] == "owned"
    assert item["owned"] is True and item["label"] == "Owned"
    assert item["acquisition_available"] is False


def test_ownership_group_unique_metadata_ambiguous_and_conflicting_tags():
    for album in ({"id": "a", "release_group_mbid": GROUP.upper()},
                  {"id": "a", "artist": "ARTIST", "name": "Álbum"}):
        assert project([row()], (album,))["items"][0]["album_id"] == "a"
    album = {"id": "a", "artist": "Artist", "name": "Album"}
    for albums in ((album, {**album, "id": "b"}),
                   ({**album, "release_group_mbid": RELEASE},)):
        assert project([row()], albums)["items"][0]["owned"] is False
    unknown = release_view([row()], None, today=TODAY)["items"][0]
    assert unknown["owned"] is None and unknown["album_id"] is None
    assert unknown["acquisition_available"] is False


def test_highest_precision_wins_before_upcoming_filter_and_bad_rows_are_omitted():
    rows = [row(release_date="2027"), row(release_date="2026-11-29")]
    assert project(rows, view="upcoming")["total_count"] == 0
    for change in ({"release_date": "2026-02-30"}, {"release_group_mbid": None},
                   {"primary_type": "Broadcast"}, {"artist": ""}, {"album": ""}):
        assert project([row(**change)])["total_count"] == 0


def test_month_and_year_rollover_and_leap_day():
    for released, before, after in (("2027-01-01", date(2026, 12, 31), date(2027, 1, 1)),
                                    ("2028-02-29", date(2028, 2, 28), date(2028, 2, 29))):
        assert release_view([row(release_date=released)], EMPTY, today=before)["items"][0]["upcoming"]
        assert release_view([row(release_date=released)], EMPTY, today=after)["items"][0]["acquisition_available"]
