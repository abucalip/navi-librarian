"""Direct-import regressions for Deezer catalog matching policy."""

import unittest

from app.services.deezer_album_matching import (
    artist_names_match,
    artwork_match_score,
    exact_album_matches,
    exact_artist_matches,
    exact_album_release_year,
    fold_catalog_name,
    normalize_catalog_name,
    release_year,
)


class DeezerAlbumMatchingTests(unittest.TestCase):
    def test_normalization_ignores_punctuation_and_case(self):
        self.assertEqual(normalize_catalog_name("Björk — Debut!"), "björkdebut")

    def test_exact_match_requires_both_artist_and_album(self):
        albums = [
            {"artist": {"name": "Björk"}, "title": "Debut"},
            {"artist": {"name": "Björk"}, "title": "Post"},
            {"artist": {"name": "Björk Tribute"}, "title": "Debut"},
        ]
        self.assertEqual(exact_album_matches(albums, "BJÖRK", "Debut!"), [albums[0]])

    def test_empty_names_do_not_match_unrelated_missing_fields(self):
        self.assertEqual(exact_album_matches([{"title": "Album"}], "", "Album"), [])
        self.assertEqual(exact_album_matches([{"artist": {"name": "Artist"}}], "Artist", ""), [])

    def test_release_year_accepts_only_plausible_four_digit_year(self):
        self.assertEqual(release_year("2001-05-03"), 2001)
        for value in ("", None, "1899-01-01", "2101-01-01", "20xx-01-01", "12"):
            with self.subTest(value=value):
                self.assertIsNone(release_year(value))

    def test_exact_album_release_year_skips_invalid_and_non_exact_candidates(self):
        albums = [
            {"artist": {"name": "Artist Tribute"}, "title": "Album",
             "release_date": "1990-01-01"},
            {"artist": {"name": "Artist"}, "title": "Album", "release_date": "unknown"},
            {"artist": {"name": "ARTIST"}, "title": "ALBUM",
             "release_date": "2004-06-01"},
            {"artist": {"name": "Artist"}, "title": "Album",
             "release_date": "2010-01-01"},
        ]
        self.assertEqual(exact_album_release_year(albums, "Artist", "Album"), 2004)
        self.assertIsNone(exact_album_release_year(albums, "Other", "Album"))

    def test_artwork_score_preserves_exact_and_partial_weights(self):
        exact = {"artist": {"name": "Artist"}, "title": "Album"}
        partial = {"artist": {"name": "Artist Ensemble"}, "title": "Album Deluxe"}
        unrelated = {"artist": {"name": "Other"}, "title": "Elsewhere"}
        self.assertEqual(artwork_match_score(exact, "Artist", "Album"), 13)
        self.assertEqual(artwork_match_score(partial, "Artist", "Album"), 6)
        self.assertEqual(artwork_match_score(unrelated, "Artist", "Album"), 0)

    def test_artwork_score_tolerates_punctuation_differences(self):
        curly = {"artist": {"name": "Destiny’s Child"}, "title": "The Writing’s on the Wall"}
        self.assertEqual(artwork_match_score(curly, "Destiny's Child", "The Writing's on the Wall"), 13)
        dashed = {"artist": {"name": "Björk"}, "title": "Debut — Expanded"}
        self.assertEqual(artwork_match_score(dashed, "Björk", "Debut"), 9)

    def test_folding_matches_diacritics_ampersands_and_leading_the(self):
        self.assertEqual(fold_catalog_name("Sigur Rós — Ágætis byrjun"), "sigurrosagaetisbyrjun")
        self.assertEqual(fold_catalog_name("Echo & the Bunnymen"), fold_catalog_name("Echo and the Bunnymen"))
        self.assertTrue(artist_names_match("The Velvet Underground", "Velvet Underground"))
        self.assertFalse(artist_names_match("The", "The The"))
        self.assertFalse(artist_names_match("Radiohead", "Radiohead Tribute"))
        albums = [
            {"artist": {"name": "Sigur Ros"}, "title": "Agaetis byrjun (Deluxe)"},
            {"artist": {"name": "Sigur Ros Tribute"}, "title": "Agaetis byrjun"},
        ]
        self.assertEqual(exact_artist_matches(albums, "Sigur Rós"), [albums[0]])
        self.assertEqual(artwork_match_score(albums[0], "Sigur Rós", "Ágætis byrjun"), 9)

    def test_collaborative_artist_credit_scores_primary_artist_match(self):
        candidate = {"artist": {"name": "Miles Davis"}, "title": "Sketches of Spain"}
        self.assertEqual(artwork_match_score(candidate, "Miles Davis & Gil Evans", "Sketches of Spain"), 10)
        unrelated = {"artist": {"name": "Art"}, "title": "Sketches of Spain"}
        self.assertEqual(artwork_match_score(unrelated, "Artist A & Artist B", "Sketches of Spain"), 8)


if __name__ == "__main__":
    unittest.main()
