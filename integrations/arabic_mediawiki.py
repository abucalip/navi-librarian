"""Paced, exact-match lookups for Marefa and Arabic Wikisource."""

import re
from urllib.parse import quote, urlsplit

import httpx

from discovery.search.multilingual_norm import lookup_keys
from integrations.provider_gate import Lane, shared_gate

_USER_AGENT = "Discair/1.0 (https://github.com/abucalip/navi-librarian)"
_DISAMBIGUATION = "صفحات توضيح"
_MUSIC_CATEGORY = re.compile(r"^(?:ال)?(?:مغن(?:ون|ين|يات)|مطرب(?:ون|ين|ات)|موسيق(?:يون|يين|يات)|ملحن(?:ون|ين|ات)|عازف(?:ون|ين|ات))\b")
_AUTHOR = re.compile(r"(?m)^[ \t]*\|[ \t]*مؤلف\s*=\s*([^\n|{}]+)")
_POETRY = re.compile(r"\{\{أبيات\s*\|([^{}]+)\}\}", re.DOTALL)
_EXCERPT_LIMIT = 240


def _key(text):
    return lookup_keys(text).norm_key


def _titles(rows):
    return [row["title"] for row in rows if isinstance(row, dict) and isinstance(row.get("title"), str)]


def _categories(page):
    return [title.split(":", 1)[-1] for title in _titles(page.get("categories", []))]


def _title_parts(title):
    name, opening, qualifier = title.rpartition(" (")
    if opening and qualifier.endswith(")"):
        return name, qualifier[:-1]
    return title, ""


def _article(page):
    return (page.get("ns") == 0 and "missing" not in page and isinstance(page.get("title"), str)
            and _key(_DISAMBIGUATION) not in {_key(cat) for cat in _categories(page)})


class _MediaWiki:
    host = ""
    prefix = "/wiki/"
    provider = ""

    def __init__(self, client, *, lane=None):
        self.client = client
        self.lane = lane if lane is not None else Lane(shared_gate(), self.provider, 5)

    def _query(self, field, **params):
        if not self.lane.acquire():
            return None
        try:
            response = self.client.get(
                f"https://{self.host}/w/api.php",
                params={"action": "query", "format": "json", "formatversion": 2, **params},
                headers={"User-Agent": _USER_AGENT}, timeout=6,
            )
            self.lane.penalize_response(response)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(data, dict) or "error" in data or "clcontinue" in data.get("continue", {}):
            return None
        query = data.get("query")
        rows = query.get(field) if isinstance(query, dict) else None
        return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else None

    def _search(self, name):
        return self._query("search", list="search", srsearch=name, srnamespace=0, srlimit=10)

    def _pages(self, titles, **params):
        return self._query("pages", titles="|".join(dict.fromkeys(titles)), cllimit="max", **params)

    def _url(self, title):
        return f"https://{self.host}{self.prefix}" + quote(title.replace(" ", "_"), safe="")


class MarefaClient(_MediaWiki):
    """Return a verified artist, {} for a miss, or None for a retryable failure."""

    host = "www.marefa.org"
    prefix = "/"
    provider = "marefa"

    def artist(self, names):
        keys = {_key(name) for name in names}
        titles = list(names) + [f"قائمة أعمال {name}" for name in names]
        for name in names:
            hits = self._search(name)
            if hits is None:
                return None
            titles.extend(title for title in _titles(hits) if _key(_title_parts(title)[0]) in keys)
        if not titles:
            return {}
        pages = self._pages(titles, prop="categories|pageimages", pithumbsize=400)
        if pages is None:
            return None
        articles = [page for page in pages if _article(page)]
        artists = [page for page in articles if _key(_title_parts(page["title"])[0]) in keys
                   and any(_MUSIC_CATEGORY.match(_key(cat)) for cat in _categories(page))]
        if len(artists) != 1:
            return {}
        artist = artists[0]
        title = artist["title"]
        summaries = self._pages([title], prop="extracts", exintro=1, explaintext=1)
        if summaries is None:
            return None
        extract = next((row.get("extract") for row in summaries if row.get("title") == title), "")
        catalog_key = _key("قائمة أعمال " + _title_parts(title)[0])
        catalog = next((page["title"] for page in articles if _key(page["title"]) == catalog_key), "")
        return {
            "source": self.provider, "url": self._url(title), "bio": " ".join((extract or "").split())[:4000],
            "thumbnail": self._thumbnail(artist),
            "catalog_url": self._url(catalog) if catalog else "",
        }

    def _thumbnail(self, page):
        thumbnail = (page.get("thumbnail") or {}).get("source", "")
        try:
            parts = urlsplit(thumbnail)
        except ValueError:
            return ""
        return thumbnail if parts.scheme == "https" and parts.netloc == self.host else ""


def _poem_text(page):
    """Read the two verse layouts used by Arabic Wikisource's poetry pages."""
    revisions = page.get("revisions") or []
    if not revisions:
        return "", ""
    text = revisions[0].get("slots", {}).get("main", {}).get("content", "")
    header, closing, body = text.partition("}}")
    author = _AUTHOR.search(header) if closing and header.lstrip().startswith("{{ترويسة") else None
    if not author or re.search(r"(?m)^\s*\|\s*مترجم[ \t]*=[ \t]*[^\s|}]", header):
        return "", ""
    verse = _POETRY.search(body)
    if not verse and "**" not in body and not re.search(r"\S[ \t]*\t+[ \t]*\S", body):
        return "", ""
    lines = [line for line in (verse[1] if verse else body).splitlines() if line.strip()]
    excerpt = " ".join(" ".join(lines[:4]).replace("\\\\", " / ").replace("**", " / ").split())
    if any(mark in excerpt for mark in ("{", "}", "[", "]", "<", ">", "|", "=")):
        return "", ""
    if len(excerpt) > _EXCERPT_LIMIT:
        excerpt = excerpt[:_EXCERPT_LIMIT - 1].rsplit(" ", 1)[0] + "…"
    return author[1].strip(), excerpt


class ArabicWikisourceClient(_MediaWiki):
    """Find a unique poem and publish an attributed excerpt when rights are evidenced."""

    host = "ar.wikisource.org"
    provider = "ar_wikisource"

    def poem(self, title, authors=()):
        hits = self._search(title)
        if hits is None:
            return None
        titles = [title, *(hit for hit in _titles(hits) if _key(_title_parts(hit)[0]) == _key(title))]
        pages = self._pages(titles, prop="categories|revisions", rvprop="content", rvslots="main")
        if pages is None:
            return None
        author_keys = {_key(author) for author in authors}
        matches = []
        for page in pages:
            if not _article(page):
                continue
            name, qualifier = _title_parts(page["title"])
            if _key(name) != _key(title):
                continue
            author, excerpt = _poem_text(page)
            if not author or not excerpt or (qualifier and _key(qualifier) != _key(author)):
                continue
            if author_keys and _key(author) not in author_keys:
                continue
            matches.append({
                "source": self.provider, "title": page["title"], "url": self._url(page["title"]),
                "author": author, "categories": _categories(page), "excerpt": excerpt,
            })
        if len(matches) != 1:
            return {}
        match = matches[0]
        rights = next((cat for cat in match["categories"] if cat.startswith("أعمال في الملكية العامة")), "")
        rights_url = match["url"]
        if not rights:
            author_title = "مؤلف:" + match["author"]
            pages = self._pages([author_title], prop="categories")
            if pages is None:
                return None
            rights, rights_url = self._author_rights(pages, author_title)
        return {**match, "rights": rights, "rights_url": rights_url} if rights else {}

    def _author_rights(self, pages, title):
        for page in pages:
            if page.get("title") == title and "missing" not in page:
                for category in _categories(page):
                    if category.startswith("مؤلفون أعمالهم في الملكية العامة"):
                        return category, self._url(title)
        return "", ""
