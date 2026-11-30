"""Artist-biography text and identity checks."""

import html
import re
import textwrap
from collections.abc import Iterable
from typing import Any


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


def resolve_artist_bio_with_source(name: str, entities: Iterable[dict[str, Any]], page: dict[str, Any]) -> tuple[str, str | None]:
    """Use a Wikipedia extract only when its Wikidata identity is a music entity.

    If the page is missing, a disambiguation page, or points to a different
    entity, fall back to the best music-related Wikidata description.
    """
    key = str(name or "").casefold()
    music_entities = [
        item for item in entities
        if item.get("id")
        and _ARTIST_DESCRIPTION_RE.search(str(item.get("description") or ""))
    ]
    music_entities.sort(key=lambda item: (
        str(item.get("label") or "").casefold() != key,
        str(item.get("label") or "").casefold() != key.replace("the ", "", 1),
    ))

    bio = ""
    source = None
    page_qid = str(page.get("wikibase_item") or "")
    if page_qid and page.get("type") != "disambiguation":
        matching_entity = next(
            (item for item in music_entities if str(item.get("id") or "") == page_qid),
            None,
        )
        if matching_entity:
            extract = " ".join(str(page.get("extract") or "").split())
            if extract:
                bio = textwrap.shorten(extract, width=1200, placeholder="…")
                source = "wikipedia"

    if not bio and music_entities:
        bio = str(music_entities[0].get("description") or "").strip()
        source = "wikidata" if bio else None
    return bio, source


def resolve_artist_bio(name: str, entities: Iterable[dict[str, Any]], page: dict[str, Any]) -> str:
    """Compatibility wrapper returning only the resolved biography text."""
    return resolve_artist_bio_with_source(name, entities, page)[0]
