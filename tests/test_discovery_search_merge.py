"""Ownership, dedupe and result shaping for provider candidates (contract sections 3.8 and 4.2)."""

import unittest

from discovery.search.index import build_owned_data
from discovery.search.merge import OwnedKeys, fresh_candidates, same_entity, shape_result
from discovery.search.providers import album_candidate, artist_candidate


def owned(artists=(), albums=()):
    return OwnedKeys(build_owned_data(
        generation=1,
        built_at=0,
        artists=[{"id": f"ar{i}", "name": name, "album_count": 1} for i, name in enumerate(artists)],
        albums=[{"id": f"al{i}", "artist": artist, "artist_id": "ar0", "album": title, "year": year, "song_count": 1}
                for i, (artist, title, year) in enumerate(albums)],
        songs=[],
    ))


class OwnershipTests(unittest.TestCase):
    def test_provider_artist_matching_an_owned_artist_name_is_owned_and_not_emitted(self):
        emitted = []
        fresh = fresh_candidates(
            [artist_candidate("musicbrainz", "Ash", "mb-1")],
            query="ash", owned=owned(artists=["Ash"]), emitted=emitted,
        )
        self.assertEqual(fresh, [])

    def test_album_with_the_same_key_and_year_is_owned(self):
        keys = owned(albums=[("Radiohead", "Kid A", 2000)])
        same = album_candidate("musicbrainz", "Kid A", "Radiohead", 2000, "rg-1")
        other_year = album_candidate("musicbrainz", "Kid A", "Radiohead", 2011, "rg-2")
        self.assertTrue(keys.owns(same))
        self.assertFalse(keys.owns(other_year))

    def test_unknown_year_on_either_side_still_matches_by_key(self):
        keys = owned(albums=[("Radiohead", "Kid A", None)])
        self.assertTrue(keys.owns(album_candidate("lastfm", "Kid A", "Radiohead", None, None)))


class DedupeTests(unittest.TestCase):
    def test_same_mbid_is_one_entity(self):
        first = artist_candidate("musicbrainz", "Ash", "mb-1")
        second = artist_candidate("lastfm", "Ash Band", "mb-1")
        self.assertTrue(same_entity(first, second))

    def test_homonyms_with_different_known_mbids_stay_separate(self):
        first = artist_candidate("musicbrainz", "Ash", "mb-1")
        second = artist_candidate("musicbrainz", "Ash", "mb-2")
        self.assertFalse(same_entity(first, second))

    def test_key_and_year_decide_albums_without_mbids(self):
        first = album_candidate("musicbrainz", "Kid A", "Radiohead", 2000, None)
        same_year = album_candidate("lastfm", "Kid A", "Radiohead", 2000, None)
        other_year = album_candidate("lastfm", "Kid A", "Radiohead", 2011, None)
        self.assertTrue(same_entity(first, same_year))
        self.assertFalse(same_entity(first, other_year))

    def test_second_source_for_an_emitted_entity_is_dropped_in_the_same_request(self):
        emitted = []
        first = fresh_candidates(
            [artist_candidate("musicbrainz", "Ash", "mb-1")], query="ash", owned=owned(), emitted=emitted,
        )
        second = fresh_candidates(
            [artist_candidate("lastfm", "Ash", None)], query="ash", owned=owned(), emitted=emitted,
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])


class RankingAndShapeTests(unittest.TestCase):
    def test_exact_then_prefix_then_contains_then_name(self):
        emitted = []
        fresh = fresh_candidates(
            [
                artist_candidate("musicbrainz", "Crash Test", "mb-3"),
                artist_candidate("musicbrainz", "Ashes", "mb-2"),
                artist_candidate("musicbrainz", "Ash", "mb-1"),
            ],
            query="ash", owned=owned(), emitted=emitted,
        )
        self.assertEqual([c["name"] for c in fresh], ["Ash", "Ashes", "Crash Test"])

    def test_non_matching_candidates_are_dropped(self):
        fresh = fresh_candidates(
            [artist_candidate("musicbrainz", "Radiohead", "mb-9")], query="ash", owned=owned(), emitted=[],
        )
        self.assertEqual(fresh, [])

    def test_artist_result_has_null_album_count_and_genre_because_search_does_not_report_them(self):
        result = shape_result(artist_candidate("musicbrainz", "Ash", "mb-1"))
        self.assertEqual(result["type"], "artist")
        self.assertFalse(result["owned"])
        self.assertEqual(result["sources"], ["musicbrainz"])
        self.assertIsNone(result["album_count"])
        self.assertIsNone(result["genre"])
        self.assertIsNone(result["artwork_url"])

    def test_album_result_carries_artist_year_and_release_group(self):
        result = shape_result(album_candidate("musicbrainz", "Kid A", "Radiohead", 2000, "rg-1"))
        self.assertEqual(result["key"], "radiohead/kid a")
        self.assertEqual(result["artist_key"], "radiohead")
        self.assertEqual(result["year"], 2000)
        self.assertEqual(result["release_group_mbid"], "rg-1")
        self.assertEqual(result["id"], "rg-1")

    def test_source_specific_id_when_no_mbid_is_known(self):
        result = shape_result(artist_candidate("lastfm", "Ash", None))
        self.assertEqual(result["id"], "lastfm:ash")


if __name__ == "__main__":
    unittest.main()


class StoredMbidOwnershipTests(unittest.TestCase):
    def owned_with_mbids(self):
        return OwnedKeys(build_owned_data(
            generation=1, built_at=0,
            artists=[{"id": "ar1", "name": "Ash", "album_count": 1, "mbid": None}],
            albums=[{"id": "al1", "artist": "Ash", "artist_id": "ar1", "album": "1977", "year": 1977, "song_count": 1}],
            songs=[],
            identities={
                "artist:ar1": {"mbid": "mb-ash"},
                "album:al1": {"release_group_mbid": "rg-1977"},
            },
        ))

    def test_artist_with_a_different_known_mbid_is_not_the_owned_artist(self):
        keys = self.owned_with_mbids()
        self.assertTrue(keys.owns(artist_candidate("musicbrainz", "Ash", "mb-ash")))
        self.assertFalse(keys.owns(artist_candidate("musicbrainz", "Ash", "mb-other")))

    def test_artist_alias_with_an_owned_mbid_is_not_emitted(self):
        keys = self.owned_with_mbids()
        alias = artist_candidate("musicbrainz", "Ash Band", "mb-ash")
        self.assertEqual(keys.owned_artist(alias)["id"], "ar1")
        self.assertEqual(fresh_candidates([alias], query="ash", owned=keys, emitted=[]), [])

    def test_album_matches_by_release_group_mbid(self):
        keys = self.owned_with_mbids()
        self.assertTrue(keys.owns(album_candidate("musicbrainz", "1977", "Ash", 1977, "rg-1977")))
        self.assertFalse(keys.owns(album_candidate("musicbrainz", "1977", "Ash", 1977, "rg-other")))

    def test_candidate_without_mbid_still_matches_by_name(self):
        keys = self.owned_with_mbids()
        self.assertTrue(keys.owns(artist_candidate("lastfm", "Ash", None)))
        self.assertTrue(keys.owns(album_candidate("lastfm", "1977", "Ash", None, None)))

    def test_collaboration_album_matches_by_release_group_mbid_despite_different_artist_and_title(self):
        keys = OwnedKeys(build_owned_data(
            generation=1, built_at=0,
            artists=[{"id": "ar1", "name": "Mulatu Astatke & The Heliocentrics", "album_count": 1, "mbid": None}],
            albums=[{
                "id": "al-ii", "artist": "Mulatu Astatke & The Heliocentrics", "artist_id": "ar1",
                "album": "Inspiration Information", "year": 2009, "song_count": 14,
            }],
            songs=[],
            identities={"album:al-ii": {"release_group_mbid": "rg-ii"}},
        ))
        candidate = album_candidate("musicbrainz", "Inspiration Information, Volume 3", "The Heliocentrics", 2009, "rg-ii")
        self.assertTrue(keys.owns(candidate))
        matched = keys.owned_album(candidate)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], "al-ii")
        self.assertEqual(matched["key"], "mulatu astatke the heliocentrics/inspiration information")
