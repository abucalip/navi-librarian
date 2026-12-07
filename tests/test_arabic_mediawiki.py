"""Arabic MediaWiki matching, attribution, and scoped offline reads."""

from contextlib import closing
import json
from threading import Event

import httpx

from app.services.edition_identity_refresh import _refresh_poem
from discovery.search.artist_identity import artist_evidence
from integrations.arabic_mediawiki import ArabicWikisourceClient, MarefaClient
from integrations.artist_crosswalk import marefa_lookup, substantial_arabic_bio
from intelligence.knowledge import KnowledgeReader
from intelligence.store.artist_crosswalk import CachePart
from intelligence.store import edition_identity as store, open_readonly, open_store, repositories as repo


class Lane:
    def acquire(self):
        return True

    def penalize_response(self, response):
        return response.status_code == 429


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _page(title, *cats, **fields):
    return {"ns": 0, "title": title, "categories": [{"title": f"تصنيف:{cat}"} for cat in cats], **fields}


def _query(field, rows):
    return httpx.Response(200, json={"query": {field: rows}})


def test_marefa_selects_verified_singer_and_catalog():
    singer = "أم كلثوم (مطربة)"
    catalog = "قائمة أعمال أم كلثوم"

    def wikipedia(request):
        params = request.url.params
        assert params["action"] == "query"
        if params.get("list"):
            return _query("search", [{"title": singer}, {"title": "محمد"}])
        if params["prop"] == "extracts":
            assert params["titles"] == singer and params["explaintext"] == "1"
            return _query("pages", [_page(singer, extract="مطربة مصرية")])
        assert set(params["titles"].split("|")) == {"ام كلثوم", singer, "قائمة أعمال ام كلثوم"}
        return _query("pages", [
            _page("أم كلثوم", "صفحات توضيح", "مغنون مصريون"),
            _page(singer, "مغنون مصريون", thumbnail={"source": "https://www.marefa.org/w/portrait.jpg"}),
            _page(catalog, "أغاني أم كلثوم"),
        ])

    with _client(wikipedia) as client:
        match = MarefaClient(client, lane=Lane()).artist(["ام كلثوم"])
    assert match["bio"] == "مطربة مصرية"
    assert match["thumbnail"].endswith("/portrait.jpg")
    assert httpx.URL(match["catalog_url"]).path == f"/{catalog.replace(' ', '_')}"


def test_marefa_rejects_partial_names_and_non_music_categories():
    artist = "الحاج محمد العنقى"

    def wikipedia(request):
        if request.url.params.get("list"):
            return _query("search", [{"title": "محمد"}])
        return _query("pages", [
            _page("محمد", "مغنون"),
            _page(artist, "مقالات تحتاج مصادر عن موسيقى"),
        ])

    with _client(wikipedia) as client:
        assert MarefaClient(client, lane=Lane()).artist([artist]) == {}


def _poem_page(title, author, *cats):
    text = "{{ترويسة\n|مؤلف=" + author + "\n}}\n{{أبيات|" + "كلمات من الشعر العربي " * 30 + "}}"
    return _page(title, *cats, revisions=[{"slots": {"main": {"content": text}}}])


def test_wikisource_verifies_author_rights_and_bounds_excerpt():
    title, author = "الأطلال", "إبراهيم ناجي"
    qualified = f"{title} ({author})"

    def wikipedia(request):
        params = request.url.params
        if params.get("list"):
            return _query("search", [{"title": qualified}, {"title": "أطلال الحي"}])
        if params["prop"] == "categories":
            assert params["titles"] == f"مؤلف:{author}"
            return _query("pages", [_page(f"مؤلف:{author}", "مؤلفون أعمالهم في الملكية العامة في مصر")])
        return _query("pages", [_poem_page(qualified, author, author)])

    with _client(wikipedia) as client:
        source = ArabicWikisourceClient(client, lane=Lane())
        match = source.poem(title, ["ابراهيم ناجي"])
        assert source.poem(title, ["أحمد شوقي"]) == {}
    assert match["author"] == author and match["categories"] == [author]
    assert match["rights_url"] != match["url"]
    assert match["excerpt"].endswith("…") and len(match["excerpt"]) <= 240


def test_wikisource_rejects_ambiguous_poems_and_unverified_rights():
    title = "موطني"
    pages = [_poem_page(title, "إبراهيم طوقان", "أعمال في الملكية العامة في فلسطين"),
             _poem_page("موطني (شاعر آخر)", "شاعر آخر")]

    def wikipedia(request):
        if request.url.params.get("list"):
            return _query("search", pages)
        if request.url.params["prop"] == "categories":
            return _query("pages", [_page("مؤلف:شاعر آخر")])
        return _query("pages", pages)

    with _client(wikipedia) as client:
        source = ArabicWikisourceClient(client, lane=Lane())
        assert source.poem(title) == {}
        assert source.poem(title, ["شاعر آخر"]) == {}


def test_provider_failures_are_retryable():
    with _client(lambda _: httpx.Response(503)) as client:
        assert MarefaClient(client, lane=Lane()).artist(["فيروز"]) is None
        assert ArabicWikisourceClient(client, lane=Lane()).poem("موطني") is None


def test_marefa_lookup_uses_arabic_aliases_and_detects_stubs():
    names, basis = marefa_lookup({"name": "Fairuz"}, [{"text": "فيروز", "source": "wikidata"}])
    assert names == json.loads(basis) == ["فيروز"]
    assert not substantial_arabic_bio("مطربة لبنانية. هذه بذرة " + "مقالة " * 30)
    assert substantial_arabic_bio(" ".join(["مطربة لبنانية"] * 15))


def test_artist_evidence_uses_marefa_for_stub_and_keeps_catalog_with_full_wikipedia():
    artist = {"id": "artist", "name": "أم كلثوم", "mbid": "4b76a9e1-390d-4909-906d-8952e02fa06b"}
    _, basis = marefa_lookup(artist, [])
    entry = {
        "source": "marefa", "bio": "سيرة المطربة", "url": "https://www.marefa.org/singer",
        "catalog_url": "https://www.marefa.org/catalog", "thumbnail": "https://www.marefa.org/portrait.jpg",
    }
    parts = {
        "qid": CachePart(artist["mbid"] + "|", {"qid": ["Q1"]}, 1, 10),
        "bio:ar": CachePart("Q1", {"bio": "سيرة قصيرة"}, 1, 10),
        "marefa": CachePart(basis, entry, 1, 10),
    }
    evidence = artist_evidence(artist, {}, None, [], parts)
    assert evidence["biographies"]["ar"]["source"] == "marefa"
    assert evidence["portrait"]["url"] == entry["thumbnail"]

    wikipedia = {"bio": "سيرة المطربة وتاريخ أعمالها الفنية " * 10}
    parts["bio:ar"] = CachePart("Q1", wikipedia, 1, 10)
    evidence = artist_evidence(artist, {}, None, [], parts)
    assert evidence["biographies"]["ar"] == wikipedia
    assert evidence["context_links"]["marefa_catalog"] == entry["catalog_url"]


def test_worker_caches_poem_for_current_work_scope(tmp_path, monkeypatch):
    path = tmp_path / "knowledge.sqlite3"
    title, author = "ولد الهدى", "أحمد شوقي"
    work = {"mbid": "work-id", "title": title, "credits": [{"role": "poet", "name": author}]}
    result = {"source": "ar_wikisource", "author": author, "excerpt": "مقتطف"}
    responses = iter([result, None, {}])

    def poem(_, query, authors):
        assert query == title and authors == [author]
        return next(responses)

    monkeypatch.setattr(ArabicWikisourceClient, "poem", poem)
    monkeypatch.setattr("integrations.arabic_mediawiki.shared_gate", lambda: None)
    with closing(open_store(path)) as db:
        repo.upsert_entity(db, "work", title, mbid=work["mbid"])
        store.save_album(db, (7, "album"), "basis", (1, 2), {},
                         {"song": ("recording", "isrc", "release", [work])})
        settings_read = lambda: {"navidrome_generation": 7}
        _refresh_poem(db, 7, 1, Event(), settings_read)
        _refresh_poem(db, 7, 2, Event(), settings_read)
        _refresh_poem(db, 7, 3_000_000, Event(), settings_read)
        assert store.work_poem(db, 7, work["mbid"]) == result
    with closing(open_readonly(path)) as db:
        reader = KnowledgeReader(db)
        assert reader.work_page(mbid=work["mbid"], generation=7)["poem"] == result
        assert "poem" not in reader.work_page(mbid=work["mbid"], generation=6)
    with closing(open_store(path)) as db:
        _refresh_poem(db, 7, 3_004_000, Event(), settings_read)
        assert store.work_poem(db, 7, work["mbid"]) == {}
