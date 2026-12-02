"""Direct-import regressions for artist biography entity matching."""

import unittest

from app.services.artist_bio import unambiguous_music_entity, wikipedia_artist_extract


class ArtistBioResolutionTests(unittest.TestCase):
    def test_uses_extract_only_when_page_qid_matches_music_entity(self):
        entities = [{
            "id": "Q42", "label": "Artist", "description": "British musician and singer",
        }]
        self.assertEqual(
            wikipedia_artist_extract(
                entities,
                {"wikibase_item": "Q42", "type": "standard", "extract": "  Artist  is a musician.\nMore details."},
            ),
            "Artist is a musician. More details.",
        )

    def test_preserves_the_lead_after_a_name_suffix(self):
        entities = [{"id": "Q42", "label": "Charles Mingus", "description": "American jazz bassist"}]
        extract = "Charles Mingus Jr. was an American jazz bassist. He also composed and led bands."
        self.assertEqual(
            wikipedia_artist_extract(
                entities, {"wikibase_item": "Q42", "type": "standard", "extract": extract}
            ),
            extract,
        )

    def test_instrumentalist_descriptions_count_as_music_entities(self):
        for description in ("American jazz saxophonist (1926–1967)", "American jazz pianist", "jazz quartet led by a saxophonist"):
            with self.subTest(description=description):
                entities = [{"id": "Q7346", "label": "John Coltrane", "description": description}]
                self.assertEqual(unambiguous_music_entity("John Coltrane", entities), entities[0])

    def test_mismatched_wikipedia_identity_returns_no_bio(self):
        entities = [
            {"id": "Q1", "label": "Rainbow", "description": "English rock band"},
            {"id": "Q2", "label": "Rainbow", "description": "A colorful optical phenomenon"},
        ]
        result = wikipedia_artist_extract(
            entities,
            {"wikibase_item": "Q2", "type": "standard", "extract": "Light refracted by water droplets."},
        )
        self.assertEqual(result, "")

    def test_disambiguation_page_does_not_supply_extract(self):
        entities = [{
            "id": "Q7", "label": "The Artist", "description": "French jazz musician",
        }]
        result = wikipedia_artist_extract(
            entities,
            {"wikibase_item": "Q7", "type": "disambiguation", "extract": "Wrong summary."},
        )
        self.assertEqual(result, "")

    def test_prefers_exact_label_and_ignores_non_music_entities(self):
        entities = [
            {"id": "Q1", "label": "Artist Tribute", "description": "A tribute event"},
            {"id": "Q2", "label": "The Artist", "description": "A rock band",
             "match": {"type": "alias", "text": "Artist"}},
            {"id": "Q3", "label": "Artist", "description": "American singer"},
        ]
        self.assertEqual(unambiguous_music_entity("Artist", entities), entities[2])

    def test_ambiguous_exact_music_labels_do_not_supply_a_sitelink_candidate(self):
        entities = [
            {"id": "Q1", "label": "Artist", "description": "British musician"},
            {"id": "Q2", "label": "Artist", "description": "British band"},
        ]
        self.assertIsNone(unambiguous_music_entity("Artist", entities))

    def test_unique_search_alias_can_supply_a_sitelink_candidate(self):
        entity = {
            "id": "Q3", "label": "Robert Zimmerman", "description": "American singer and songwriter",
            "match": {"type": "alias", "text": "Bob Dylan"},
        }
        self.assertEqual(unambiguous_music_entity("Bob Dylan", [entity]), entity)
        self.assertIsNone(unambiguous_music_entity("Bob", [entity]))

    def test_unique_label_without_leading_the_can_supply_a_sitelink_candidate(self):
        entity = {"id": "Q4", "label": "The Artist", "description": "American band"}
        self.assertEqual(unambiguous_music_entity("Artist", [entity]), entity)

    def test_empty_payload_returns_empty_bio(self):
        self.assertEqual(wikipedia_artist_extract([], {}), "")

    def test_long_extract_is_bounded_without_truncating_mid_word(self):
        entities = [{"id": "Q8", "label": "Artist", "description": "A musician"}]
        extract = "Artist is " + ("longword " * 160) + "."
        result = wikipedia_artist_extract(
            entities,
            {"wikibase_item": "Q8", "type": "standard", "extract": extract},
        )
        self.assertLessEqual(len(result), 1200)
        self.assertTrue(result.endswith("…"))
        self.assertFalse(result.endswith("longw…"))


if __name__ == "__main__":
    unittest.main()
