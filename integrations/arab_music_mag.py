"""Find Arabic musicology articles by artist name in Joomla search results."""

import re
from html import unescape
from urllib.parse import urljoin, urlsplit

import httpx

from discovery.search.multilingual_norm import lookup_keys
from integrations.provider_gate import Lane, shared_gate

_BASE = "https://arabmusicmagazine.org"
_RESULTS = re.compile(
    r'<dt\b[^>]*class=["\'][^"\']*\bresult-title\b[^"\']*["\'][^>]*>'
    r'.*?<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>.*?</dt>', re.S | re.I,
)


def ranked_articles(page, name):
    """Rank full-title matches first, then titles containing the whole artist name."""
    key = lookup_keys(name).norm_key
    if not key:
        return []
    matches = {}
    for href, markup in _RESULTS.findall(page):
        title = " ".join(unescape(re.sub(r"<[^>]*>", "", markup)).split())
        title_key = lookup_keys(title).norm_key
        if f" {key} " not in f" {title_key} ":
            continue
        try:
            url = urljoin(_BASE, unescape(href))
            parts = urlsplit(url)
        except ValueError:
            continue
        if (parts.scheme == "https" and parts.netloc in {"arabmusicmagazine.org", "www.arabmusicmagazine.org"}
                and re.search(r"/item/\d+", parts.path)):
            matches[url] = (title_key != key, {"title": title, "url": url})
    return [article for _, article in sorted(matches.values(), key=lambda row: row[0])[:5]]


class ArabMusicMagazineClient:
    """Return an empty mapping for a miss and None when the search needs retrying."""

    def __init__(self, client, *, lane=None):
        self.client = client
        self.lane = lane if lane is not None else Lane(shared_gate(), "arab_music_mag", 5)

    def artist(self, names):
        for name in names:
            if not self.lane.acquire():
                return None
            try:
                response = self.client.get(
                    f"{_BASE}/index.php", timeout=6, follow_redirects=True,
                    headers={"User-Agent": "Mozilla/5.0"},
                    params={"option": "com_search", "searchword": name, "searchphrase": "exact"},
                )
                self.lane.penalize_response(response)
                response.raise_for_status()
            except httpx.HTTPError:
                return None
            articles = ranked_articles(response.text, name)
            if articles:
                return {"articles": articles}
        return {}
