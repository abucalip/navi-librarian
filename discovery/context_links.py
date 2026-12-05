"""Verified artist-specific archival and editorial context links (East E4).

Only providers that expose verifiable per-artist pages are included (AMAR Foundation,
Radio France, and Music In Africa). URLs are resolved in the background crosswalk worker
and served offline from cached crosswalk parts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re
from typing import Any
import unicodedata


@dataclass(frozen=True)
class ContextLinkSpec:
    id: str
    title: str
    category: str
    region: str
    description: str


CONTEXT_LINK_SPECS: dict[str, ContextLinkSpec] = {
    "amar": ContextLinkSpec(
        id="amar",
        title="AMAR Foundation",
        category="archive",
        region="arab",
        description="Foundation for Arab Music Archiving & Research: historical recordings and essays.",
    ),
    "radio_france": ContextLinkSpec(
        id="radio_france",
        title="Radio France",
        category="archive",
        region="global",
        description="Radio France artist page with podcasts, documentaries, and broadcasts.",
    ),
    "music_in_africa": ContextLinkSpec(
        id="music_in_africa",
        title="Music In Africa",
        category="archive",
        region="african",
        description="Pan-African music encyclopedia, artist profile, and regional history.",
    ),
}

_ARABIC_SCRIPT = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_ETHIOPIC_OR_TIFINAGH = re.compile(r"[\u1200-\u137F\u2D30-\u2D7F]")

_ARAB_GENRE_HINTS = (
    "arab", "rai", "chaabi", "shaabi", "tarab", "maqam", "oud", "gnawa",
    "malouf", "andalus", "maghreb", "egypt", "leban", "alger", "morocc",
    "tunis", "levant", "khaleeji", "dabke", "middle east",
)
_AFRICAN_GENRE_HINTS = (
    "africa", "ethio", "afrobeat", "tuareg", "desert blues", "sahrawi",
    "highlife", "mali", "senegal", "ghana", "nigeria", "congo", "soukous",
    "mbalax", "kora", "griot", "wassoulou", "chimurenga", "mbaqanga",
    "taarab", "zamrock",
)


def _fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    ascii_like = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", ascii_like)).strip()


def eligible_context_providers(
    *,
    artist_name: str = "",
    genre: str | None = None,
    spellings: Iterable[Mapping[str, Any]] = (),
    biographies: Mapping[str, Any] = (),
) -> tuple[str, ...]:
    """Return the provider IDs worth probing for artist-specific pages."""
    texts = [str(artist_name or "")]
    for row in spellings:
        if isinstance(row, Mapping) and row.get("text"):
            texts.append(str(row["text"]))
    combined_text = "\n".join(texts)

    folded_genre = _fold(genre or "")
    bio_langs = set(biographies.keys()) if isinstance(biographies, Mapping) else set()

    is_arab = (
        bool(_ARABIC_SCRIPT.search(combined_text))
        or "ar" in bio_langs
        or any(hint in folded_genre for hint in _ARAB_GENRE_HINTS)
    )
    is_african = (
        bool(_ETHIOPIC_OR_TIFINAGH.search(combined_text))
        or "am" in bio_langs
        or any(hint in folded_genre for hint in _AFRICAN_GENRE_HINTS)
    )

    providers: list[str] = []
    if is_arab:
        providers.append("amar")
    providers.append("radio_france")
    if is_african:
        providers.append("music_in_africa")
    return tuple(providers)


def artist_context_links(
    *,
    resolved_links: Mapping[str, str] = (),
) -> list[dict[str, str]]:
    """Return verified artist-specific context links in deterministic provider order."""
    if not isinstance(resolved_links, Mapping):
        return []
    result: list[dict[str, str]] = []
    for provider_id, spec in CONTEXT_LINK_SPECS.items():
        url = str(resolved_links.get(provider_id) or "").strip()
        if not url.startswith("https://"):
            continue
        result.append({
            "id": spec.id,
            "title": spec.title,
            "category": spec.category,
            "region": spec.region,
            "url": url,
            "description": spec.description,
        })
    return result
