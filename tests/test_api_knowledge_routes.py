"""Route tests for /api/knowledge/* (Server V2 Phase 4): lookups, 404, validation, read-only."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.knowledge as routes
from app.api.dependencies import get_librarian
from app.api.insights import STORE_FILE
from intelligence.store import open_store
from intelligence.store import edition_identity as identities
from intelligence.store import repositories as repo


class FakeLibrarian:
    def __init__(self, data_dir):
        self.DATA_DIR = Path(data_dir)

    def _discovery_settings_read(self):
        return {}


class KnowledgeRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        api = FastAPI()
        api.include_router(routes.router)
        api.dependency_overrides[get_librarian] = lambda: FakeLibrarian(self.tmp.name)
        self.client = TestClient(api)
        db = open_store(Path(self.tmp.name) / STORE_FILE)
        self.artist = repo.upsert_entity(db, "artist", "Alpha", mbid="a-gid", owned=True)[0]
        self.label = repo.upsert_entity(db, "label", "Lab", mbid="l-gid")[0]
        self.work = repo.upsert_entity(db, "work", "Song", mbid="w-gid")[0]
        self.group = repo.upsert_entity(db, "release_group", "Record", mbid="rg-gid", owned=True)[0]
        self.recording = repo.upsert_entity(db, "recording", "Take", mbid="r-gid")[0]
        repo.upsert_entity(db, "place", "Studio", mbid="p-gid")
        repo.upsert_entity(db, "event", "Night", mbid="e-gid")
        db.close()

    def test_each_page_answers_for_a_known_entity(self):
        for path, params in (
            ("/api/knowledge/person", {"mbid": "a-gid"}),
            ("/api/knowledge/label", {"mbid": "l-gid"}),
            ("/api/knowledge/work", {"mbid": "w-gid"}),
            ("/api/knowledge/album", {"mbid": "rg-gid", "type": "release_group"}),
            ("/api/knowledge/recording-works", {"mbid": "r-gid"}),
            ("/api/knowledge/place", {"mbid": "p-gid"}),
            ("/api/knowledge/event", {"mbid": "e-gid"}),
            ("/api/knowledge/atlas", {}),
            ("/api/knowledge/timeline", {"mbid": "a-gid"}),
        ):
            with self.subTest(path=path):
                response = self.client.get(path, params=params)
                self.assertEqual(response.status_code, 200, response.text)

    def test_work_route_includes_cached_poem(self):
        db = open_store(Path(self.tmp.name) / STORE_FILE)
        work = {"mbid": "w-gid", "title": "موطني"}
        identities.save_album(db, (0, "album"), "basis", (1, 2), {},
                              {"song": ("recording", "isrc", "release", [work])})
        _, basis = identities.pending_poems(db, 0, 1).fetchone()
        poem = {"source": "ar_wikisource", "author": "إبراهيم طوقان", "excerpt": "مقتطف"}
        identities.save_poem(db, (0, "w-gid"), basis, 100, poem)
        db.close()
        response = self.client.get("/api/knowledge/work", params={"mbid": "w-gid"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["poem"], poem)

    def test_work_route_includes_optional_maqam_info(self):
        card = {"id": "maqam_rast", "source": "diarmaqar"}
        with mock.patch.object(routes, "work_maqam", return_value=card) as lookup:
            response = self.client.get("/api/knowledge/work", params={"mbid": "w-gid"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["maqam_info"], card)
        self.assertEqual(lookup.call_args.args[0]["work"]["canonical_name"], "Song")

    def test_unknown_entity_is_404(self):
        for path in ("person", "timeline", "label", "work", "album", "recording-works", "place", "event"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(f"/api/knowledge/{path}", params={"mbid": "nope"}).status_code, 404)

    def test_missing_identifier_is_400(self):
        for path in ("person", "album", "recording-works"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(f"/api/knowledge/{path}").status_code, 400)

    def test_label_and_work_need_an_mbid(self):
        for path in ("label", "work", "place", "event"):
            self.assertEqual(self.client.get(f"/api/knowledge/{path}").status_code, 422)

    def test_place_and_event_are_not_interchangeable(self):
        self.assertEqual(self.client.get("/api/knowledge/place", params={"mbid": "e-gid"}).status_code, 404)
        self.assertEqual(self.client.get("/api/knowledge/event", params={"mbid": "p-gid"}).status_code, 404)

    def test_bad_type_and_limit_are_400_or_422(self):
        self.assertEqual(self.client.get("/api/knowledge/album", params={"mbid": "x", "type": "track"}).status_code, 400)
        self.assertEqual(self.client.get("/api/knowledge/person", params={"mbid": "x", "type": "label"}).status_code, 400)
        self.assertEqual(self.client.get("/api/knowledge/person", params={"mbid": "a-gid", "limit": 0}).status_code, 422)
        self.assertEqual(self.client.get("/api/knowledge/person", params={"mbid": "a-gid", "limit": 501}).status_code, 422)

    def _link(self):
        db = open_store(Path(self.tmp.name) / STORE_FILE)
        for rel, role in (("producer", "exec"), ("instrument", "guitar")):
            repo.add_edge(db, self.artist, self.recording, rel, role=role, source="musicbrainz_dump",
                          evidence_class="source_explicit", match_quality="exact_mbid")
        db.close()

    def test_connections_lists_public_hops_with_via_mbid(self):
        self._link()
        r = self.client.get("/api/knowledge/connections", params={"mbid": "a-gid", "type": "artist"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["start"]["mbid"], "a-gid")
        self.assertEqual([h["entity"]["mbid"] for h in body["hops"]], ["r-gid"])
        self.assertEqual(body["hops"][0]["via_mbid"], "a-gid")
        self.assertEqual(len(body["hops"][0]["evidence"]), 2)
        self.assertNotIn('"id"', r.text)
        self.assertIs(body["start"]["owned"], True)

    def test_connections_pages_with_a_cursor(self):
        self._link()
        db = open_store(Path(self.tmp.name) / STORE_FILE)
        repo.add_edge(db, self.artist, self.work, "composer", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        db.close()
        first = self.client.get("/api/knowledge/connections", params={"mbid": "a-gid", "type": "artist", "limit": 1}).json()
        self.assertEqual(len(first["hops"]), 1)
        self.assertTrue(first["next_cursor"])
        second = self.client.get("/api/knowledge/connections", params={
            "mbid": "a-gid", "type": "artist", "limit": 1, "cursor": first["next_cursor"]}).json()
        self.assertEqual(len(second["hops"]), 1)
        self.assertNotEqual(first["hops"][0]["entity"]["mbid"], second["hops"][0]["entity"]["mbid"])

    def test_connections_filters_and_validation(self):
        self._link()
        only = self.client.get("/api/knowledge/connections",
                               params={"mbid": "a-gid", "type": "artist", "relation": "composer"}).json()
        self.assertEqual(only["hops"], [])
        get = self.client.get
        base = {"mbid": "a-gid", "type": "artist"}
        self.assertEqual(get("/api/knowledge/connections", params={**base, "cursor": "!!"}).status_code, 400)
        self.assertEqual(get("/api/knowledge/connections", params={**base, "direction": "up"}).status_code, 400)
        self.assertEqual(get("/api/knowledge/connections", params={"mbid": "a-gid"}).status_code, 400)
        self.assertEqual(get("/api/knowledge/connections", params={"type": "artist"}).status_code, 400)
        self.assertEqual(get("/api/knowledge/connections", params={**base, "depth": 4}).status_code, 422)
        self.assertEqual(get("/api/knowledge/connections", params={"mbid": "nope", "type": "artist"}).status_code, 404)

    def test_connections_collapse_tracks_inherits_recording_and_work_credits_on_album(self):
        db = open_store(Path(self.tmp.name) / STORE_FILE)
        composer = repo.upsert_entity(db, "artist", "Beta", mbid="b-gid")[0]
        repo.add_edge(db, self.group, self.label, "released_on", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, self.recording, self.group, "part_of_release", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, self.artist, self.recording, "instrument", role="guitar", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, self.recording, self.work, "performance", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, composer, self.work, "composer", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        db.close()

        raw = self.client.get("/api/knowledge/connections",
                              params={"mbid": "rg-gid", "type": "release_group", "depth": 1}).json()
        self.assertEqual(sorted(h["entity"]["mbid"] for h in raw["hops"]), ["l-gid", "r-gid"])

        collapsed = self.client.get("/api/knowledge/connections", params={
            "mbid": "rg-gid", "type": "release_group", "depth": 1, "collapse_tracks": "true",
        }).json()
        self.assertEqual(sorted(h["entity"]["mbid"] for h in collapsed["hops"]), ["a-gid", "b-gid", "l-gid"])
        for hop in collapsed["hops"]:
            self.assertEqual(hop["depth"], 1)
            self.assertEqual(hop["via_mbid"], "rg-gid")

    def test_connections_collapse_tracks_does_not_leak_other_recordings_of_shared_work(self):
        db = open_store(Path(self.tmp.name) / STORE_FILE)
        composer = repo.upsert_entity(db, "artist", "Beta", mbid="b-gid")[0]
        other_recording = repo.upsert_entity(db, "recording", "Track (2025)", mbid="r2-gid")[0]
        other_player = repo.upsert_entity(db, "artist", "Gamma", mbid="g-gid")[0]
        repo.add_edge(db, self.recording, self.group, "part_of_release", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, self.artist, self.recording, "instrument", role="guitar", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, self.recording, self.work, "performance", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, composer, self.work, "composer", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        # Another recording of the same work with a different performer must not leak onto this album.
        repo.add_edge(db, other_recording, self.work, "performance", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, other_player, other_recording, "instrument", role="krar", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        db.close()

        collapsed = self.client.get("/api/knowledge/connections", params={
            "mbid": "rg-gid", "type": "release_group", "depth": 1, "collapse_tracks": "true",
        }).json()
        self.assertEqual(sorted(h["entity"]["mbid"] for h in collapsed["hops"]), ["a-gid", "b-gid"])

    def test_connections_include_graph_is_opt_in_and_leaves_the_legacy_body_byte_identical(self):
        self._link()
        params = {"mbid": "a-gid", "type": "artist"}
        legacy = self.client.get("/api/knowledge/connections", params=params)
        explicit_off = self.client.get("/api/knowledge/connections", params={**params, "include_graph": "false"})
        self.assertEqual(legacy.content, explicit_off.content)
        self.assertNotIn("edges", legacy.json())
        graph = self.client.get("/api/knowledge/connections", params={**params, "include_graph": "true"}).json()
        self.assertEqual([h["entity"]["mbid"] for h in graph["hops"]], ["r-gid"])
        (edge,) = graph["edges"]
        self.assertEqual((edge["from"], edge["to"]), ({"type": "artist", "mbid": "a-gid"}, {"type": "recording", "mbid": "r-gid"}))
        self.assertEqual(sorted(e["role"] for e in edge["evidence"]), ["exec", "guitar"])
        self.assertEqual(graph["album_dates"], [])
        self.assertTrue(graph["graph_coverage"]["edges"]["complete"])

    def test_connections_include_graph_pages_and_retries_with_a_cursor(self):
        self._link()
        db = open_store(Path(self.tmp.name) / STORE_FILE)
        repo.add_edge(db, self.artist, self.group, "producer", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        repo.add_edge(db, self.recording, self.group, "part_of_release", source="musicbrainz_dump",
                      evidence_class="source_explicit", match_quality="exact_mbid")
        db.close()
        get = lambda **kw: self.client.get("/api/knowledge/connections", params={  # noqa: E731
            "mbid": "a-gid", "type": "artist", "include_graph": "true", "depth": 2, **kw}).json()
        single = get(limit=50)
        one = get(limit=1)
        two = get(limit=1, cursor=one["next_cursor"])
        self.assertEqual(get(limit=1, cursor=one["next_cursor"]), two)
        self.assertEqual(one["edges"] + two["edges"], single["edges"])
        self.assertEqual(one["album_dates"] + two["album_dates"], single["album_dates"])
        self.assertIn("recording", {e["to"]["type"] for e in single["edges"]})

    def test_connections_include_graph_honours_filters_and_validation(self):
        self._link()
        get = self.client.get
        base = {"mbid": "a-gid", "type": "artist", "include_graph": "true"}
        only = get("/api/knowledge/connections", params={**base, "relation": "composer"}).json()
        self.assertEqual((only["edges"], only["hops"]), ([], []))
        self.assertEqual(get("/api/knowledge/connections", params={**base, "cursor": "!!"}).status_code, 400)
        self.assertEqual(get("/api/knowledge/connections", params={**base, "include_graph": "maybe"}).status_code, 422)
        self.assertEqual(get("/api/knowledge/connections", params={**base, "mbid": "nope"}).status_code, 404)

    def test_store_failure_is_502(self):
        with mock.patch.object(routes, "open_readonly", side_effect=OSError("boom")):
            self.assertEqual(self.client.get("/api/knowledge/label", params={"mbid": "l-gid"}).status_code, 502)

    def test_routes_do_not_write(self):
        path = Path(self.tmp.name) / STORE_FILE
        before = path.read_bytes()
        self.client.get("/api/knowledge/person", params={"mbid": "a-gid"})
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
