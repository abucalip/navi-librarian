"""Read AMAR's Arabic artist cards and archival posts from WordPress."""

from html import unescape
import re
from urllib.parse import urlsplit

import httpx

from discovery.search.multilingual_norm import lookup_keys, optional_key
from integrations.provider_gate import amar_lane

_BASE = "https://www.amar-foundation.org/ar/wp-json/wp/v2"
_HOSTS = {"amar-foundation.org", "www.amar-foundation.org"}
_TAXONOMIES = {"artist_role": "roles", "artist_instrument": "instruments"}


def _text(value):
    if isinstance(value, dict):
        value = value.get("rendered")
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"<[^>]*>", " ", unescape(value)).split())


def _url(row, *, card=False):
    value = row.get("link")
    if not isinstance(value, str):
        return ""
    try:
        url = urlsplit(value)
    except ValueError:
        return ""
    prefix = "/ar/artists/" if card else "/ar/"
    if (url.scheme == "https" and url.netloc.lower() in _HOSTS
            and url.path.startswith(prefix) and url.path != prefix):
        return value
    return ""


def _date(value):
    if not isinstance(value, dict):
        return {}
    year = str(value.get("year") or "").strip()
    return {
        "year": int(year) if re.fullmatch(r"[0-9]{1,4}", year) and int(year) else None,
        "circa": value.get("circa") in (True, "1", "true"),
        "place": _text(value.get("place")),
    }


def _key(name):
    return optional_key(lookup_keys(name).norm_key)


def _card(row, names):
    acf = row.get("acf")
    if not isinstance(acf, dict):
        return None
    arabic = _text(acf.get("name_ar")) or _text(row.get("title"))
    latin = _text(acf.get("name_latin"))
    url = _url(row, card=True)
    if not url or not isinstance(row.get("id"), int) or not names.intersection((_key(arabic), _key(latin))):
        return None
    return {
        "id": row["id"], "url": url, "name_ar": arabic, "name_latin": latin,
        "kind": _text(acf.get("kind")), "birth": _date(acf.get("birth")),
        "death": _date(acf.get("death")), "bio_ar": _text(acf.get("bio"))[:4000],
    }


class AmarFoundationClient:
    """Return {} for a confirmed miss and None when a lookup needs retrying."""

    def __init__(self, client, *, lane=None):
        self.client = client
        self.lane = lane if lane is not None else amar_lane(max_wait=5)
        self.taxonomy = {}
        self._directory = None

    def _get(self, endpoint, **params):
        if not self.lane.acquire():
            return None
        try:
            response = self.client.get(
                f"{_BASE}/{endpoint}", params=params, timeout=6,
                headers={"User-Agent": "Discair/1.0 (https://github.com/abucalip/navi-librarian)"},
            )
            self.lane.penalize_response(response)
            if response.status_code in (404, 410):
                return []
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        return data if isinstance(data, list) and all(isinstance(row, dict) for row in data) else None

    def _terms(self, endpoint, ids):
        if not isinstance(ids, list) or not ids:
            return []
        if endpoint not in self.taxonomy:
            rows = self._get(endpoint, per_page=100)
            if rows is None:
                return None
            self.taxonomy[endpoint] = {row["id"]: _text(row.get("name")) for row in rows if isinstance(row.get("id"), int)}
        terms = self.taxonomy[endpoint]
        return list(dict.fromkeys(terms[ident] for ident in ids if isinstance(ident, int) and terms.get(ident)))

    def _artist_directory(self):
        # WordPress search need not index the ACF Latin name.
        if self._directory is not None:
            return self._directory
        cards = []
        for page in range(1, 6):
            rows = self._get("artist-cards", per_page=100, page=page, orderby="id", order="asc")
            if rows is None:
                return None
            cards.extend(rows)
            if len(rows) < 100:
                self._directory = cards
                return cards
        return None

    def artist(self, names):
        """Verify a unique full-name match, then fetch taxonomy and archive details."""
        keys = {_key(name) for name in names} - {""}
        if not keys:
            return {}
        matches = {}
        for name in names:
            rows = self._get("artist-cards", search=name, per_page=20)
            if rows is None:
                return None
            for row in rows:
                if card := _card(row, keys):
                    matches[card["id"]] = (card, row)
        if not matches and any(lookup_keys(name).script == "Latn" for name in names):
            rows = self._artist_directory()
            if rows is None:
                return None
            for row in rows:
                if card := _card(row, keys):
                    matches[card["id"]] = (card, row)
        if len(matches) != 1:
            return {}
        card, row = next(iter(matches.values()))
        for endpoint, field in _TAXONOMIES.items():
            card[field] = self._terms(endpoint, row.get(endpoint) or row["acf"].get(field))
            if card[field] is None:
                return None
        card["posts"] = self._posts(card["name_ar"] or card["name_latin"])
        return card if card["posts"] is not None else None

    def _posts(self, name):
        rows = self._get("posts", search=name, per_page=20)
        if rows is None:
            return None
        needle = f" {_key(name)} "
        posts = {}
        for row in rows:
            title = _text(row.get("title"))
            url = _url(row)
            if url and needle in f" {_key(title)} ":
                posts[url] = {"title": title, "url": url}
        return list(posts.values())[:5]
