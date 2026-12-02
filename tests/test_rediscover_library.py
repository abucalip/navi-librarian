"""Fixed library and listen fixtures for LB-27."""

from dataclasses import replace
from datetime import datetime, timezone

from discovery.artist_radio import build_queue, radio_artists
from discovery.rediscover_library import build_rediscover_mix
from discovery.search.index import build_owned_data


DAY = 86_400
NOW = 1_800_000_000


def mbid(number):
    return f"91000000-0000-4000-8000-{number:012d}"


def timestamp(days_ago):
    return datetime.fromtimestamp(NOW - days_ago * DAY, timezone.utc).isoformat()


def song(song_id, *, artist=0, album="First", title=None, **fields):
    return {
        "id": song_id, "title": title or song_id, "artistId": str(artist),
        "artist": f"Artist {artist}", "album": album, "albumId": f"{artist}-{album}",
        "duration": 180, **fields,
    }


def library(songs, *, artists=1, albums=()):
    return build_owned_data(
        generation=1, built_at=NOW,
        artists=[{"id": str(a), "name": f"Artist {a}"} for a in range(artists)],
        identities={f"artist:{a}": {"mbid": mbid(a)} for a in range(artists)},
        albums=albums, songs=songs,
    )


def listen(days_ago, **meta):
    return {"listened_at": NOW - days_ago * DAY, "track_metadata": meta}


def test_uses_forgotten_gems_and_recent_listens_to_gate_selection():
    owned = library([
        song("favorite", playCount=10, played=timestamp(400)),
        song("starred", playCount=1, played=timestamp(400), starred=timestamp(600)),
        song("rated", playCount=1, played=timestamp(400), userRating=5),
        song("neglected", playCount=1, played=timestamp(100)),
        song("local-recent", playCount=12, played=timestamp(1)),
        song("boundary", playCount=1, played=timestamp(60)),
        song("unknown-last-play", playCount=2, played="0001-01-01T00:00:00Z"),
        song("history-recent", playCount=9, played=timestamp(400), musicBrainzId=mbid(101)),
        song("history-favorite", musicBrainzId=mbid(102)),
        song("history-neglected", musicBrainzId=mbid(103)),
        song("tag-match"),
        song("duration-match"),
    ])
    repeat = listen(150, additional_info={"recording_mbid": mbid(103)})
    listens = [
        listen(3, mbid_mapping={"recording_mbid": mbid(101)}),
        *(listen(d, additional_info={"recording_mbid": mbid(102)}) for d in (200, 210, 220)),
        repeat, repeat, repeat,
        listen(2, artist_name="Artist 0", track_name="tag-match", release_name="First"),
        listen(2, artist_name="Artist 0", track_name="duration-match", additional_info={"duration": 180}),
        listen(1, additional_info={"recording_mbid": mbid(999)}),
        listen(-1, additional_info={"recording_mbid": mbid(102)}),
        {"listened_at": "nan", "track_metadata": {"additional_info": {"recording_mbid": mbid(102)}}},
    ]
    mix = build_rediscover_mix(owned, listens, now=NOW)
    assert [item.song_id for item in mix] == [
        "favorite", "history-neglected", "starred", "neglected", "rated", "history-favorite",
    ]
    assert [item.track.position for item in mix] == list(range(len(mix)))
    assert all(item.state == "owned" and item.track.duration_ms == 180_000 for item in mix)
    reversed_index = replace(owned, songs=tuple(reversed(owned.songs)))
    assert build_rediscover_mix(reversed_index, reversed(listens), now=NOW) == mix


def test_recording_copies_share_recency_and_distinct_versions_stay_playable():
    owned = library([
        song("a-original", title="Cut", musicBrainzId=mbid(101), playCount=8, played=timestamp(300)),
        song("b-copy", title="Cut", musicBrainzId=mbid(101), playCount=1, played=timestamp(2)),
        song("c-live", title="Cut (Live)", musicBrainzId=mbid(102)),
        song("d-copy", title="Cut (Live)", musicBrainzId=mbid(102)),
        song("e-untagged", title="Another Cut"),
    ])
    listens = [
        # A tag-only listen shared by two local versions is ambiguous.
        listen(1, track_name="Cut", artist_name="Artist 0", release_name="First"),
        listen(1, additional_info={"recording_mbid": mbid(102)}, mbid_mapping={"recording_mbid": mbid(101)}),
    ]
    mix = build_rediscover_mix(owned, listens, now=NOW)
    assert [item.song_id for item in mix] == ["c-live", "e-untagged"]
    assert [item.track.recording_mbid for item in mix] == [mbid(102), None]


def test_tag_history_for_a_noncanonical_copy_affects_the_recording():
    owned = library([
        song("a-original", title="Original title", musicBrainzId=mbid(101)),
        song("b-copy", title="Alternate title", musicBrainzId=mbid(101)),
    ])
    tagged = listen(1, track_name="Alternate title", artist_name="Artist 0", release_name="First")
    assert build_rediscover_mix(owned, [tagged], now=NOW) == ()


def test_sparse_library_uses_older_release_ties_and_never_pads():
    owned = library([
        song("newer", year=2020, album="New"),
        song("older", album="Old"),
        song("unknown"),
    ], albums=[{"id": "0-Old", "artist": "Artist 0", "album": "Old", "year": 1970}])
    assert [item.song_id for item in build_rediscover_mix(owned, now=NOW)] == ["older", "newer", "unknown"]
    assert [item.song_id for item in build_rediscover_mix(owned, now=NOW, limit=1)] == ["older"]
    assert build_rediscover_mix(owned, now=NOW, limit=0) == ()
    assert build_rediscover_mix(library([]), now=NOW) == ()
    assert build_rediscover_mix(library([song("recent", playCount=1, played=timestamp(1))]), now=NOW) == ()


def test_coverage_and_variety_against_familiar_artist_radio():
    owned = library([
        row for a in range(8) for row in (
            song(f"favorite-{a}", artist=a, album="Favorite", playCount=10, played=timestamp(400)),
            song(f"neglected-{a}", artist=a, album="Neglected", year=1990),
            song(f"recent-{a}-1", artist=a, album="Recent", playCount=20, played=timestamp(1)),
            song(f"recent-{a}-2", artist=a, album="Recent", playCount=15, played=timestamp(1)),
        )
    ], artists=8)
    related = [{"mbid": artist["mbid"], "name": artist["name"]} for artist in owned.artists[1:]]
    radio = build_queue(owned, radio_artists(owned, mbid(0), related), {}, count=16)
    mix = build_rediscover_mix(owned, now=NOW, limit=16)
    index = {s["id"]: s for s in owned.songs}

    def metrics(ids):
        songs = [index[song_id] for song_id in ids]
        return (
            len(songs),
            len({s["artist_id"] for s in songs}),
            len({s["album_id"] for s in songs}),
            sum(s["album"] != "Recent" for s in songs),
        )

    assert metrics([item["song_id"] for item in radio]) == (16, 6, 10, 4)
    assert metrics([item.song_id for item in mix]) == (16, 8, 16, 16)
    assert all(
        item.song_id.startswith("favorite" if position % 2 == 0 else "neglected")
        for position, item in enumerate(mix)
    )


def test_hated_recording_excludes_all_copies_before_selection():
    data = library([
        song("favorite", playCount=8, played=timestamp(300), musicBrainzId=mbid(101)),
        song("copy", musicBrainzId=mbid(101)),
        song("other", musicBrainzId=mbid(102)),
    ])
    mix = build_rediscover_mix(data, now=NOW, limit=1, hated={mbid(101)})
    assert [row.song_id for row in mix] == ["other"]
