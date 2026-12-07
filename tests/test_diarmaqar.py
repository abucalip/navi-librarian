"""DiArMaqAr availability, cache freshness, and optional page enrichment."""
from pathlib import Path

import httpx
import pytest

from discovery.search.genre_page import genre_maqam
from integrations.diarmaqar import PREFERRED_TUNINGS, DiArMaqArClient, read_maqam_card
from intelligence.knowledge.works import work_maqam
from intelligence.store.maqam_cache import MaqamCache

CAIRO, RONZEVALLE = PREFERRED_TUNINGS
RAST = {"idName": "maqam_rast", "displayName": "maqām rāst", "displayNameAr": "مقام رَاست"}
BAYYAT = {"idName": "maqam_bayyat", "displayName": "maqām bayyāt", "displayNameAr": "مقام بَيّات"}


class TestLane:
    """Record pacing and penalties without sleeping."""

    __test__ = False

    def __init__(self):
        self.reservations = []

    def acquire(self, limit):
        self.reservations.append(limit)
        return True

    def penalize_response(self, response):
        assert response.status_code != 422

    def penalize(self, seconds):
        assert seconds > 0


class Archive:
    def __init__(self, tunings=None):
        self.tunings = tunings if tunings is not None else {"first": ["nawa"], CAIRO: ["yegah"]}
        self.fingerprint = "v1"
        self.calls = []
        self.offline = False

    def respond(self, request):
        path = request.url.path.removeprefix("/api/")
        self.calls.append(path)
        if self.offline:
            raise httpx.ConnectError("offline", request=request)
        if path == "statistics":
            return httpx.Response(200, json={"dataFingerprint": self.fingerprint})
        if path == "maqamat":
            return httpx.Response(200, json={"data": [{"maqam": RAST}, {"maqam": BAYYAT}]})
        if path.endswith("/availability"):
            return httpx.Response(200, json={"availability": {"data": [
                {"tuningSystem": {"idName": tuning}, "startingNotes": {"idNames": notes}}
                for tuning, notes in self.tunings.items()
            ]}})
        if path == "modulation-routes":
            assert request.url.params["fromMaqam"] == RAST["idName"]
            assert request.url.params["toMaqam"] == BAYYAT["idName"]
            return httpx.Response(200, json={"totalPossibleRoutes": {"outboundRoutesCount": 1}})
        assert path == "maqamat/maqam_rast"
        tuning = request.url.params["tuningSystem"]
        assert request.url.params["startingNote"] in self.tunings[tuning]
        return httpx.Response(200, json={
            "maqam": RAST, "context": {"tuningSystem": {"idName": tuning, "displayName": tuning}},
            "primaryJins": [{"jinsStatus": "matched", "jinsIdName": "jins_rast",
                             "jinsDisplayName": "jins rāst", "maqamDegree": "I"}],
            "primaryJinsDescending": [{"jinsStatus": "noMatchingJins"}],
            "secondaryJins": None,
            "sources": [{"sourceId": "alshawwa_1946", "page": "42"}],
            "modulations": {"maqamat": {"firstDegree": [BAYYAT], "fifthDegree": [BAYYAT]}},
        })


@pytest.mark.parametrize(("tunings", "expected"), [
    ({RONZEVALLE: ["nawa"], CAIRO: ["yegah"]}, (CAIRO, "yegah")),
    ({"first": ["rast"], CAIRO: [], RONZEVALLE: ["ushayran", "yegah"]}, (RONZEVALLE, "ushayran")),
    ({"first": ["nawa"], "another": ["yegah"]}, ("first", "nawa")),
])
def test_compatible_tuning_and_card(tmp_path, tunings, expected):
    archive = Archive(tunings)
    lane = TestLane()
    with httpx.Client(transport=httpx.MockTransport(archive.respond)) as http:
        card = DiArMaqArClient(http, lane, MaqamCache(tmp_path)).card(["مقام رَاست"])
    assert (card["tuning_system"]["id"], card["starting_note"]) == expected
    assert card["ascending_ajnas"][0]["id"] == "jins_rast"
    assert card["descending_ajnas"] == []
    assert card["citations"][0]["page"] == "42"
    assert card["modulation_neighbors"][0]["degrees"] == ["firstDegree", "fifthDegree"]
    assert archive.calls == ["statistics", "maqamat", "maqamat/maqam_rast/availability", "maqamat/maqam_rast"]
    assert len(lane.reservations) == len(archive.calls)


def test_fingerprint_hit_invalidation_and_offline_read(tmp_path):
    clock = [0]
    archive = Archive()
    with httpx.Client(transport=httpx.MockTransport(archive.respond)) as http:
        def get_card():
            return DiArMaqArClient(http, TestLane(), MaqamCache(tmp_path, clock=lambda: clock[0])).card(["rast"])

        original = get_card()
        archive.calls.clear()
        assert get_card() == original
        assert archive.calls == []
        clock[0] += 86401
        assert get_card() == original
        assert archive.calls == ["statistics"]

        archive.calls.clear()
        clock[0] += 86401
        archive.fingerprint = "v2"
        archive.tunings = {RONZEVALLE: ["nawa"]}
        updated = get_card()
        assert updated["starting_note"] == "nawa"
        assert archive.calls == ["statistics", "maqamat", "maqamat/maqam_rast/availability", "maqamat/maqam_rast"]

        clock[0] += 91 * 86400
        archive.offline = True
        assert get_card() == updated


def test_modulation_routes_check_both_ends(tmp_path):
    archive = Archive()
    with httpx.Client(transport=httpx.MockTransport(archive.respond)) as http:
        client = DiArMaqArClient(http, TestLane(), MaqamCache(tmp_path))
        assert client.modulation_routes("maqam_rast", "maqam_bayyat", CAIRO, "rast") is None
        assert "modulation-routes" not in archive.calls
        routes = client.modulation_routes("maqam_rast", "maqam_bayyat", CAIRO, "yegah")
    assert routes["totalPossibleRoutes"]["outboundRoutesCount"] == 1
    assert archive.calls[-2:] == ["maqamat/maqam_bayyat/availability", "modulation-routes"]


def test_optional_when_offline_or_no_whole_label_match(tmp_path, monkeypatch):
    archive = Archive()
    http_client = httpx.Client
    monkeypatch.setattr("integrations.diarmaqar.httpx.Client",
                        lambda: http_client(transport=httpx.MockTransport(archive.respond)))
    monkeypatch.setattr("integrations.diarmaqar.Lane", lambda *_: TestLane())
    assert genre_maqam("rast radio", tmp_path) is None
    assert "maqamat/maqam_rast/availability" not in archive.calls
    assert work_maqam({"work": {"canonical_name": "Rast"}, "aliases": []}, tmp_path) is None
    assert genre_maqam("rāst", tmp_path)["id"] == "maqam_rast"
    work = {"work": {"canonical_name": "Rast"}, "aliases": [{"alias": "مقام راست"}]}
    assert work_maqam(work, tmp_path)["id"] == "maqam_rast"
    archive.offline = True
    new_dir = Path(tmp_path, "empty")
    new_dir.mkdir()
    assert read_maqam_card(new_dir, ["maqam rast"]) is None
