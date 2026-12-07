"""Verified ElCinema person links and optional cast and soundtrack context."""

import re
from html import unescape
from urllib.parse import urlsplit

import httpx

from discovery.search.multilingual_norm import lookup_keys, optional_key
from integrations.provider_gate import Lane, shared_gate

_BASE = "https://elcinema.com"
_PERSON = re.compile(r"/person/[0-9]+/")
_READ_MORE = re.compile(r"(?:\.\.\.|…)?\s*اقرأ المزيد")
_MUSIC_TITLE = re.compile(r"موسيقي|غناء|مطرب|الحان|تاليف موسيقي")
_CREDITS = re.compile(
    r'<div\b[^>]*id=["\'](?:music_composer|singer|lyrics|soundtrack)["\'][^>]*>(.*?)(?:</div>\s*</li>\s*(?:<li class="accordion-navigation"|</ul>))',
    re.S,
)


def _plain(markup):
    return " ".join(unescape(re.sub(r"<[^>]*>", "", markup)).split())


def _links(page, kind):
    pattern = rf'<a\b[^>]*href=["\'](/{kind}/[0-9]+/)["\'][^>]*>(.*?)</a>'
    for path, body in re.findall(pattern, page, re.S):
        if title := _plain(body):
            yield path, title


def _name_key(name):
    keys = lookup_keys(name)
    key = re.sub(r"\bعبد ", "عبد", keys.norm_key)
    return optional_key(key) if keys.script == "Arab" else key


def person_details(page):
    """Read the expandable biography and music credits from the person's profile."""
    bio = ""
    for paragraph in re.findall(r"<p\b[^>]*>(.*?)</p>", page, re.S):
        if "read-more" in paragraph:
            bio = " ".join(_READ_MORE.sub(" ", _plain(paragraph)).split())[:4000]
            break
    works = {}
    for section in _CREDITS.findall(page):
        for path, title in _links(section, "work"):
            works.setdefault(path, {"title": title, "url": _BASE + path})
    return {"bio": bio, "works": list(works.values())[:10]}


class ElCinemaClient:
    """Resolve exact search hits, using the compact عبد spelling as a fallback."""

    def __init__(self, client, *, lane=None):
        self.client = client
        self.lane = lane if lane is not None else Lane(shared_gate(), "elcinema", 5)

    def _get(self, path, **params):
        if not self.lane.acquire():
            return None
        try:
            response = self.client.get(_BASE + path, params=params, timeout=6, follow_redirects=True)
            self.lane.penalize_response(response)
            if response.status_code in (404, 410):
                return ""
            response.raise_for_status()
            target = urlsplit(str(response.url))
            if target.netloc != "elcinema.com" or target.scheme != "https" or target.path.rstrip("/") != path.rstrip("/"):
                return None
        except httpx.HTTPError:
            return None
        return response.text

    def artist(self, names):
        queries = dict.fromkeys(query for name in names for query in (name, re.sub(r"\bعبد\s+", "عبد", name)))
        for query in queries:
            page = self._get("/search/", q=query)
            if page is None:
                return None
            paths = list(dict.fromkeys(path for path, name in _links(page, "person") if _name_key(name) == _name_key(query)))
            if len(paths) == 1:
                return {"url": _BASE + paths[0]}
            if 1 < len(paths) <= 5:
                resolved = self._disambiguate(paths)
                if resolved is None or resolved:
                    return resolved
        return {}

    def _disambiguate(self, paths):
        musicians = []
        for path in paths:
            page = self._get(path)
            if page is None:
                return None
            heading = re.search(r"<title>(.*?)</title>", page, re.S)
            if heading and _MUSIC_TITLE.search(lookup_keys(_plain(heading[1])).norm_key):
                musicians.append(path)
        return {"url": _BASE + musicians[0]} if len(musicians) == 1 else {}

    def details(self, url):
        path = url.removeprefix(_BASE)
        if not _PERSON.fullmatch(path):
            return {}
        page = self._get(path)
        return None if page is None else person_details(page)
