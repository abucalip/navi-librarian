"""Arabic editorial and film context precision and offline behavior."""

from types import SimpleNamespace

import httpx
import pytest

from app.services import album_review_sources, album_reviews
from app.services.artist_crosswalk_refresh import _Run
from discovery.context_links import artist_context_links, eligible_context_providers
from integrations.arab_music_mag import ArabMusicMagazineClient, ranked_articles
from integrations.elcinema import ElCinemaClient

ARTISTS = (
    "أم كلثوم", "محمد عبد الوهاب", "سيد درويش", "صالح عبد الحي", "فيروز", "زياد الرحباني",
    "صباح فخري", "ناظم الغزالي", "الحاج محمد العنقى", "الشاب خالد", "طلال مداح", "كايروكي",
)
ARTICLE = "https://www.7iber.com/supernova/"
QUOTE = "في ألبومها الأخير «سوبر نوفا»، تتجه فرقة كايروكي إلى الداخل."


def _post(title, excerpt=QUOTE):
    return {"title": {"rendered": title}, "excerpt": {"rendered": excerpt}, "link": ARTICLE}


@pytest.mark.parametrize("artist", ARTISTS)
def test_hibr_rejects_political_and_body_only_matches(artist):
    album = "سوبر نوفا"
    posts = [
        _post(f"السياسة في مصر: {artist} وجيل {album}"),
        _post("التغيّرات السياسية في المنطقة"),
        _post(f"{artist} {album}: في البرلمان", "البرلمان يناقش مشروع القانون الجديد في جلسة علنية."),
        _post(f"{artist} {album} الجديد: قراءة في الموسيقى"),
    ]
    assert album_reviews.hibr_review(posts, artist, album) is None


def test_hibr_accepts_normalized_artist_and_album_headline():
    posts = [_post("«سوبر نوفا» كايروكي: كآبة النظر إلى الداخل")]
    assert album_reviews.hibr_review(posts, "كَـايروكي", "سوبر نوفا") == {
        "source": "7iber", "url": ARTICLE, "quote": QUOTE,
    }
    assert "7iber" in dict(album_review_sources.outlet_asks(None, None, None, "كايروكي", "سوبر نوفا"))
    assert "7iber" not in dict(album_review_sources.outlet_asks(None, None, None, "Cairokee", "Supernova"))


@pytest.mark.parametrize("artist", ARTISTS)
def test_magazine_requires_whole_name_in_title_and_ranks_exact_first(artist):
    page = f"""
        <dt class="result-title"><a href="/item/11">موسيقى {artist}</a></dt>
        <dt class="result-title"><a href="/item/12">{artist}</a></dt>
        <dt class="result-title"><a href="/item/13">من أرشيف المجلة</a></dt>
        <dd class="result-text">مقابلة مع {artist}</dd>
        <dt class="result-title"><a href="/item/14">{artist}ان</a></dt>
        <dt class="result-title"><a href="https://example.com/item/15">{artist}</a></dt>
    """
    articles = ranked_articles(page, artist)
    assert [row["url"].rsplit("/", 1)[-1] for row in articles] == ["12", "11"]
    links = artist_context_links(resolved_links={}, arabic_context={"arab_music_mag": articles})
    assert [(link["id"], link["category"]) for link in links] == [
        ("arab_music_mag", "editorial"), ("arab_music_mag_2", "editorial"),
    ]


class _Lane:
    def __init__(self):
        self.requests = 0

    def acquire(self):
        self.requests += 1
        return True

    def penalize_response(self, _response):
        return False


def test_elcinema_compact_name_and_homonym_disambiguation():
    calls = []

    def respond(request):
        path = request.url.path
        calls.append((path, request.url.params.get("q")))
        if request.url.params.get("q") == "محمد عبدالوهاب":
            return httpx.Response(200, text=(
                '<a href="/person/1/">محمد عبدالوهاب</a><a href="/person/2/">محمد عبدالوهاب</a>'
            ))
        title = {"1": "ﻣﺎﻛﻴﺎﺝ", "2": "ﻣﻮﺳﻴﻘﻰ"}.get(path.split("/")[-2], "")
        return httpx.Response(200, text=f"<title>{title}</title>")

    lane = _Lane()
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        assert ElCinemaClient(http, lane=lane).artist(["محمد عبد الوهاب"]) == {
            "url": "https://elcinema.com/person/2/",
        }
    assert calls == [
        ("/search/", "محمد عبد الوهاب"), ("/search/", "محمد عبدالوهاب"),
        ("/person/1/", None), ("/person/2/", None),
    ]
    assert lane.requests == len(calls)


def test_elcinema_extracts_bio_and_only_music_credits():
    page = """
        <p>اشتهر الفنان بالتلحين<a id="read-more">...اقرأ المزيد</a><span> والغناء.</span></p>
        <ul>
          <li class="accordion-navigation">
            <div id="music_composer">
              <a href="/work/1/">غزل البنات</a><a href="/work/1/">غزل البنات</a>
            </div>
          </li>
          <li class="accordion-navigation"><div id="actor"><a href="/work/2/">فيلم آخر</a></div></li>
        </ul>
    """
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=page))) as http:
        details = ElCinemaClient(http, lane=_Lane()).details("https://elcinema.com/person/2/")
    assert details == {
        "bio": "اشتهر الفنان بالتلحين والغناء.",
        "works": [{"title": "غزل البنات", "url": "https://elcinema.com/work/1/"}],
    }
    assert {"arab_music_mag", "elcinema"}.issubset(eligible_context_providers(artist_name="محمد عبد الوهاب"))
    links = artist_context_links(resolved_links={"elcinema": "https://elcinema.com/person/2/"},
                                 arabic_context={"elcinema": details["works"]})
    assert [link["id"] for link in links] == ["elcinema", "elcinema_1"]


def test_offline_provider_failure_preserves_cached_articles_for_one_hour(monkeypatch):
    def offline(request):
        raise httpx.ReadTimeout("offline", request=request)

    with httpx.Client(transport=httpx.MockTransport(offline)) as http:
        assert ElCinemaClient(http, lane=_Lane()).artist(["فيروز"]) is None
        assert ArabMusicMagazineClient(http, lane=_Lane()).artist(["فيروز"]) is None
    previous = SimpleNamespace(basis="فيروز", data={"articles": [{"title": "فيروز", "url": ARTICLE}]}, refreshed_at=10)
    monkeypatch.setattr("app.services.artist_crosswalk_refresh.read_parts", lambda *_: {"id": {"arab_music_mag": previous}})
    monkeypatch.setattr("app.services.artist_crosswalk_refresh.write_part", lambda *_: None)
    run = _Run(None, "scope", None, 20)
    run.save("id", "arab_music_mag", "فيروز", None)
    current = run.parts["id"]["arab_music_mag"]
    assert current.data == previous.data
    assert current.retry_at == 20 + album_review_sources.SOURCE_FAILURE_TTL
