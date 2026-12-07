"""Artist credit attribution in saved taste windows."""

from intelligence.store import open_store
from intelligence.taste.loader import load_listens
from intelligence.taste.persistence import load_saved_profiles
from intelligence.taste.profiles import DAY, ProfileConfig
from intelligence.taste.refresh import refresh_taste

NOW = 1000 * DAY


def _listen(days_ago, artist):
    return {"listened_at": NOW - days_ago * DAY, "track_metadata": {"artist_name": artist}}


def test_loader_attributes_valid_credits_without_knowledge_matches():
    with open_store(":memory:") as db:
        result = load_listens(db, [
            _listen(1, "  Aïwa & Guests  "),
            _listen(2, " "),
            _listen(3, ["Aïwa"]),
            _listen(1001, "Invalid timestamp"),
        ])

    assert [listen.attrs for listen in result.listens] == [{"artist": ("Aïwa & Guests",)}, {}, {}]
    assert (result.attributed["artist"], result.unmatched, result.unusable) == (1, 3, 1)


def test_refresh_saves_ranked_artist_credits_and_sample_flags_for_each_window():
    raw = [
        _listen(1, "Aïwa"),
        _listen(2, " "),
        _listen(100, "Aïwa"),
        _listen(150, "Adele"),
        _listen(400, "Adele"),
        _listen(401, "Adele"),
        _listen(-1, "Future"),
    ]
    with open_store(":memory:") as db:
        result = refresh_taste(db, read_listens=lambda: raw, clock=lambda: NOW,
                               config=ProfileConfig(min_listens=2, min_attributed=3))
        assert result.state == "refreshed"
        windows = load_saved_profiles(db)["windows"]

    for window, counts in {
        "recent": [("Aïwa", 1)],
        "mid": [("Aïwa", 2), ("Adele", 1)],
        "all_time": [("Adele", 3), ("Aïwa", 2)],
    }.items():
        attributed = sum(count for _, count in counts)
        assert windows[window]["attributed"]["artist"] == attributed
        assert windows[window]["dimension_low_sample"]["artist"] is (window == "recent")
        assert windows[window]["dimensions"]["artist"] == [
            {"value": value, "count": count, "share": round(count / attributed, 6)}
            for value, count in counts
        ]
    assert windows["recent"]["low_sample"] is False
