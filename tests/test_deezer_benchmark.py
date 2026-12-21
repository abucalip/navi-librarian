"""Offline tests for D5. Never spend network quota."""

from types import SimpleNamespace

import pytest

from scripts import deezer_benchmark as bench


def test_rank_identity_and_owned_deduplication():
    lookup = SimpleNamespace(aliases={"coldplay": {"seed"}, "keane": {"one"}, "u2": {"one"},
                                      "muse": {"two", "three"}, "alias": {"seed"}, "travis": {"four"}})
    row = dict(seed="Coldplay", neighbors=["Coldplay", "Keane", "U2", "Muse", "Alias"] +
               ["KEANE"] * 10 + ["Travis"], songs=[])
    assert bench.score(row, lookup) == dict(identity="confirmed", useful=3, owned=1, tracks=0)


@pytest.mark.parametrize("songs,expected", [([], "unknown"), (["1901"], "confirmed"),
                                            (["Fata verde"], "wrong")])
def test_ambiguity_requires_evidence(songs, expected):
    row = dict(seed="Phoenix", neighbors=[], songs=songs)
    assert bench.score(row, SimpleNamespace(aliases={}))["identity"] == expected


def test_p95_and_denominators():
    rows = [dict(status="ok", provider="musicatlas", identity="confirmed", ms=i, useful=1, owned=2)
            for i in range(1, 21)]
    rows[-1].update(status="failed", identity="unknown", useful=0, owned=0)
    rows[0]["identity"] = "wrong"
    rows.append(dict(rows[-1], status="guarded", ms=0))
    result = bench.summarize(rows)
    assert result["p95_ms"] == 19
    assert result["wrong_identity_rate"] is None
    assert bench.summarize([dict(r, provider="deezer", tracks=0) for r in rows])[
        "wrong_identity_rate"] == 1 / 19
    assert result["seed_accuracy"] == 18 / 21
    assert result["song_coverage"] is None
    assert bench.summarize([rows[-1]])["p95_ms"] is None


def test_isolated_providers_and_facet_order(monkeypatch):
    calls = []

    class FakeClient:
        enabled = bench.PROVIDERS

        def fetch(self, name, facet, **kwargs):
            provider, = self.enabled
            calls.append((provider, facet))
            return provider, [{"name": "Yellow" if facet == "top" else "Muse"}]

    monkeypatch.setattr(bench, "SEEDS", {"Western": ("Coldplay",)})
    monkeypatch.setattr(bench, "KeyedArtists", FakeClient)
    monkeypatch.setattr(bench, "youtube", lambda *_: ("ok", [{"name": "Keane"}], []))
    monkeypatch.setenv("DEEZER_ENABLED", "false")
    lookup = SimpleNamespace(aliases={"coldplay": {"seed"}, "keane": {"one"}})
    report = bench.report(list(bench.capture(lookup)), lookup)
    assert calls == [("tidal", "related"), ("tidal", "top"), ("musicatlas", "related"), ("tastedive", "related")]
    assert report["summary"]["deezer"]["statuses"] == {"disabled": 1}
    fallback = report["summary"]["fallback"]
    assert fallback["owned_radio_hits"] == fallback["song_coverage"] == fallback["seed_accuracy"] == 1
    assert fallback["p95_ms"] is None


def test_no_credentials_or_ambiguous_names(monkeypatch):
    monkeypatch.delenv("MUSICATLAS_API_KEY", raising=False)
    lookup = SimpleNamespace(aliases={"khaled": {"one", "two"}})
    assert bench.guarded("ytmusic", "Khaled", lookup)
    assert bench.guarded("tastedive", "Phoenix", lookup)
    assert not bench.guarded("tidal", "Phoenix", lookup)
    assert bench.keyed("musicatlas", "Cheb Mami", lookup)[0] == "unconfigured"
