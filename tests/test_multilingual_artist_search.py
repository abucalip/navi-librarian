"""Offline lookup keys, persisted spelling evidence and owned search ranking."""

from contextlib import closing
import json
from pathlib import Path
from shutil import which

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import search
from discovery.search.index import STATE_FRESH, OwnedIndex, build_owned_data
from discovery.search.multilingual_norm import NORM_VERSION, index_keys, lookup_keys, optional_key
from discovery.search.normalize import normalize_query
from discovery.search.query import search_owned
from intelligence.store.artist_aliases import ArtistAlias, load_owned_aliases, put_aliases
from intelligence.store.db import open_store


@pytest.mark.parametrize(("left", "right"), [
    ("أُ\u200fمّ كُلْثُوم", "ام كلثوم"),
    ("إآٱ ىی ک ؤئ ةـ", "ااا يي ك وي ه"),
    ("Ａstatqé", "Astatqe"),
    ("L’Artiste – Astatqe\u0301", "L'Artiste-Astatqe"),
    ("ሐበሻ ሠላም ዐለም ፀሐይ", "ሀበሻ ሰላም አለም ጸሀይ"),
    ("ሑሒሓሔሕሖ ሡሢሣሤሥሦ ዑዒዓዔዕዖ ፁፂፃፄፅፆ",
     "ሁሂሃሄህሆ ሱሲሳሴስሶ ኡኢኣኤእኦ ጹጺጻጼጽጾ"),
])
def test_v1_normalization(left, right):
    assert lookup_keys(left).norm_key == lookup_keys(right).norm_key


def test_optional_prefixes_and_limited_skeletons():
    assert optional_key(lookup_keys("Cheikh El-Anka").norm_key) == "anka"
    assert optional_key(lookup_keys("الهاشمي").norm_key) == "هاشمي"
    assert lookup_keys("Om Kalthoum").skeleton_key == lookup_keys("Umm Kulthum").skeleton_key == "m klthm"
    assert lookup_keys("Khalid").skeleton_key == lookup_keys("Khaled").skeleton_key == ""


@pytest.mark.skipif(not which("uconv"), reason="ICU uconv is provided by the runtime image")
def test_ethiopic_has_a_local_icu_latin_lookup():
    name = "ሙላቱ አስታጥቄ"
    key = index_keys([name])[name]
    assert key.latin_key and key.script == "Ethi"
    data = build_data({"artist": name})
    assert results(data, key.latin_key) == [("artist", name)]
    assert results(data, "Mulatu Astatqe") == [("artist", name)]


def build_data(names, **kwargs):
    return build_owned_data(
        generation=1, built_at=1, artists=[{"id": key, "name": value} for key, value in names.items()],
        albums=[], songs=[], **kwargs,
    )


def results(data, text):
    return [(row["id"], row["name"]) for row in
            search_owned(data, normalize_query(text), ["artist"], raw_query=text)["artist"]]


def test_owned_ranking_and_negative_controls():
    names = {
        "exact": "Astatqé", "legacy": "Astatqe", "alias": "Mulatu Astatke",
        "solo": "Khaled", "ensemble": "Cheb Khaled & Safy Boutella", "near": "Cheb Kader",
        "arabic": "أُمّ كُلْثُوم", "latin": "Oum Kalthoum",
    }
    data = build_data(
        names, load_aliases=lambda *_: [("alias", lookup_keys("Astatqé")), ("absent", lookup_keys("Unknown"))],
    )
    assert results(data, "Astatqé") == [(key, names[key]) for key in ("exact", "legacy", "alias")]
    assert results(data, "ام كلثوم") == [("arabic", names["arabic"])]
    assert results(data, "Umm Kulthum") == [("latin", names["latin"])]
    assert results(data, "Khaled & Safy Boutella") == [("ensemble", names["ensemble"])]
    assert results(data, "Kader") == [("near", names["near"])]
    assert results(data, "Khalid") == results(data, "Unknown") == []

    collision = build_data({"one": "Oum Kalthoum", "two": "Om Kalthum"})
    assert results(collision, "Umm Kulthum") == []


def test_persistent_aliases_reindex_and_stay_with_their_generation(tmp_path):
    path = tmp_path / "intelligence.sqlite3"
    with closing(open_store(path)) as db, db:
        put_aliases(db, 1, [ArtistAlias("artist", "El Hachemi", "owner", "fr", "edition")])
        put_aliases(db, 2, [ArtistAlias("artist", "Different Server", "owner")])
        db.execute("UPDATE artist_alias SET norm_key = 'old', norm_version = 0 WHERE generation = 1")
    data = build_data({"artist": "الهاشمي"}, load_aliases=lambda *args: load_owned_aliases(path, *args))
    assert results(data, "Hachemi") == [("artist", "الهاشمي")]
    assert results(data, "Different Server") == []
    with closing(open_store(path)) as db:
        stored = [tuple(row) for row in db.execute(
            """SELECT text, norm_key, norm_version, script, lang, source, credited_release_id
               FROM artist_alias WHERE generation = 1 ORDER BY source"""
        )]
    assert stored == [
        ("الهاشمي", "الهاشمي", NORM_VERSION, "Arab", "", "navidrome", ""),
        ("El Hachemi", "el hachemi", NORM_VERSION, "Latn", "fr", "owner", "edition"),
    ]

    build_data({"artist": "الهاشمي قروابي"}, load_aliases=lambda *args: load_owned_aliases(path, *args))
    with closing(open_store(path)) as db:
        assert db.execute("SELECT text FROM artist_alias WHERE source = 'navidrome'").fetchone()[0] == "الهاشمي قروابي"


def test_owned_route_uses_persisted_aliases_with_network_unavailable(tmp_path: Path, monkeypatch):
    path = tmp_path / "intelligence.sqlite3"
    with closing(open_store(path)) as db, db:
        put_aliases(db, 1, [ArtistAlias("artist", "Astatqé", "owner")])

    def unexpected_call(*_args, **_kwargs):
        pytest.fail("Warm owned search used the network or opened the store")

    index = OwnedIndex(
        load_library=lambda: ([{"id": "artist", "name": "Mulatu Astatke"}], []),
        load_songs=lambda: [],
        load_aliases=lambda *args: load_owned_aliases(path, *args),
        background=False,
    )
    index.ensure(1)
    assert index.view().state == STATE_FRESH
    app = FastAPI()
    app.include_router(search.router)
    class Librarian:
        def _discovery_settings_read(self):
            return {"navidrome_generation": 1}

    app.dependency_overrides[search.get_librarian] = lambda: Librarian()
    monkeypatch.setattr(search, "_owned_index", index)

    with TestClient(app) as client:
        params = {"scope": "owned", "types": "artist", "q": "Astatqé"}
        first = client.get("/api/search", params=params)
        monkeypatch.setattr(search, "external_search", unexpected_call)
        monkeypatch.setattr("intelligence.store.artist_aliases.open_writer", unexpected_call)
        second = client.get("/api/search", params=params)

    def result_items(response):
        assert response.status_code == 200
        return [json.loads(frame.split("\ndata: ", 1)[1])
                for frame in response.text.split("\n\n") if frame.startswith("event: result\n")]

    assert result_items(first) == result_items(second)
    assert [item["name"] for item in result_items(second)] == ["Mulatu Astatke"]
