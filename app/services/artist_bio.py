"""Artist-biography text and identity checks."""

import html
import re
import textwrap
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote


_ARTIST_DESCRIPTION_RE = re.compile(
    r"\b(?:band|musical group|rock group|pop group|music group|duo|orchestra|"
    r"choir|singer|singer-songwriter|musician|rapper|vocalist|songwriter|composer|"
    r"guitarist|bassist|drummer|keyboardist|record producer|music producer|"
    r"electronic musician|disc jockey|\bdj\b|folk musician|jazz musician|"
    r"instrumentalist|bandleader|conductor|arranger|saxophonist|pianist|trumpeter|"
    r"trombonist|clarinetist|flautist|flutist|violinist|cellist|violist|organist|"
    r"harpist|percussionist|vibraphonist|banjoist|lutenist|accordionist|"
    r"quartet|quintet|trio|ensemble|big band|vocal group)\b",
    re.IGNORECASE,
)
_TAG = re.compile(r"<[^>]+>")


def clean_biography_html(value: str) -> str:
    """Strip provider markup while preserving paragraph and line breaks."""
    text = html.unescape(value or "")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.IGNORECASE)
    text = _TAG.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[^\S\n]+", " ", line).strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def is_music_entity(item: dict[str, Any]) -> bool:
    return bool(item.get("id") and _ARTIST_DESCRIPTION_RE.search(str(item.get("description") or "")))


def wikipedia_artist_extract(entities: Iterable[dict[str, Any]], page: dict[str, Any]) -> str:
    """Accept a Wikipedia extract only when the page QID matches a music entity."""
    qid = page.get("wikibase_item")
    if not qid or page.get("type") == "disambiguation":
        return ""
    if any(item.get("id") == qid and is_music_entity(item) for item in entities):
        extract = " ".join(str(page.get("extract") or "").split())
        return textwrap.shorten(extract, width=1200, placeholder="…")
    return ""


def unambiguous_music_entity(name: str, entities: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """Choose a unique match by label, search alias, or label without a leading "the"."""
    key = name.casefold()
    music_entities = [item for item in entities if is_music_entity(item)]
    matches = [item for item in music_entities if str(item.get("label") or "").casefold() == key]
    if not matches:
        matches = [
            item for item in music_entities
            if (item.get("match") or {}).get("type") == "alias"
            and str(item["match"].get("text") or "").casefold() == key
        ]
    if not matches:
        matches = [
            item for item in music_entities
            if str(item.get("label") or "").casefold().removeprefix("the ") == key.removeprefix("the ")
        ]
    return matches[0] if len(matches) == 1 else None


def fetch_enwiki_title(get, qid: str) -> tuple[str | None, bool]:
    """Look up an entity's English Wikipedia sitelink and report whether Wikidata answered."""
    try:
        response = get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbgetentities",
                "ids": qid,
                "props": "sitelinks",
                "sitefilter": "enwiki",
                "format": "json",
            },
        )
        response.raise_for_status()
        payload = response.json()
        if "error" in payload:
            return None, False
        entity = (payload.get("entities") or {}).get(qid) or {}
        title = ((entity.get("sitelinks") or {}).get("enwiki") or {}).get("title")
        return (title.strip() or None) if isinstance(title, str) else None, True
    except Exception:
        return None, False


def fetch_wikipedia_summary(get, title: str) -> tuple[dict[str, Any], bool]:
    """Fetch a page summary. A 404 is a definitive miss."""
    url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + quote(title.replace(" ", "_"), safe="")
    try:
        response = get(url)
        if response.status_code == 200:
            page = response.json()
            return (page, True) if isinstance(page, dict) else ({}, False)
        if response.status_code == 404:
            return {}, True
    except Exception:
        pass
    return {}, False
