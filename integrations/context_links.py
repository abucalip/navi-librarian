"""Verify artist-specific archive and editorial URLs via bounded HEAD probes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any
import unicodedata

import httpx

_USER_AGENT = "Mozilla/5.0 (compatible; Discair/1.0)"
_MAX_CANDIDATE_SLUGS = 3

PROVIDER_URL_TEMPLATES: dict[str, str] = {
    "amar": "https://www.amar-foundation.org/ar/{slug}/",
    "radio_france": "https://www.radiofrance.fr/personnes/{slug}",
    "music_in_africa": "https://www.musicinafrica.net/directory/{slug}",
}

CONTEXT_LINK_PROVIDERS: tuple[str, ...] = tuple(PROVIDER_URL_TEMPLATES.keys())


def slugify_artist_name(value: str) -> str:
    """Fold a Latin artist name into a lowercase hyphenated URL slug."""
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    ascii_like = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "-", ascii_like).strip("-")


def candidate_slugs(
    artist_name: str,
    spellings: Iterable[Mapping[str, Any]] = (),
    *,
    limit: int = _MAX_CANDIDATE_SLUGS,
) -> tuple[str, ...]:
    """Return deduplicated Latin URL slugs from the artist name and verified spellings."""
    ordered_names: list[str] = [str(artist_name or "")]
    for row in spellings:
        if isinstance(row, Mapping) and row.get("text"):
            ordered_names.append(str(row["text"]))
    seen: set[str] = set()
    slugs: list[str] = []
    for name in ordered_names:
        slug = slugify_artist_name(name)
        if not slug or slug in seen:
            continue
        seen.add(slug)
        slugs.append(slug)
        if len(slugs) >= limit:
            break
    return tuple(slugs)


class ContextLinkResolver:
    """Verify artist-specific archive pages with lightweight HEAD requests."""

    def __init__(self, client, *, timeout: float = 6.0):
        self.client = client
        self.timeout = timeout

    def resolve(self, provider_id: str, slugs: Iterable[str]) -> dict[str, str] | None:
        """Return ``{"url": ...}`` on 200, ``{}`` on confirmed 404/410, or ``None`` on transient error."""
        template = PROVIDER_URL_TEMPLATES.get(provider_id)
        if not template:
            return {}
        had_error = False
        for slug in slugs:
            if not slug:
                continue
            url = template.format(slug=slug)
            try:
                response = self.client.head(
                    url,
                    follow_redirects=True,
                    timeout=self.timeout,
                    headers={"User-Agent": _USER_AGENT},
                )
            except httpx.HTTPError:
                had_error = True
                continue
            if response.status_code == 200:
                return {"url": str(response.url)}
            if response.status_code not in (404, 410):
                had_error = True
        return None if had_error else {}
