"""Verify artist-specific archive, encyclopedia, database, and press URLs via bounded HEAD probes."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any
import unicodedata
from urllib.parse import unquote, urlsplit

import httpx

_USER_AGENT = "Mozilla/5.0 (compatible; Discair/1.0)"
_MAX_CANDIDATE_SLUGS = 3

PROVIDER_URL_TEMPLATES: dict[str, str] = {
    # Archives & Broadcasts
    "amar": "https://www.amar-foundation.org/ar/{slug}/",
    "radio_france": "https://www.radiofrance.fr/personnes/{slug}",
    "rockhall": "https://rockhall.com/inductees/{slug}/",
    "cmhof": "https://www.countrymusichalloffame.org/hall-of-fame/{slug}",
    "nts_shows": "https://www.nts.live/shows/{slug}",
    "imslp": "https://imslp.org/wiki/Category:{slug}",
    # Encyclopedias
    "britannica": "https://www.britannica.com/biography/{slug}",
    "universalis": "https://www.universalis.fr/encyclopedie/{slug}/",
    "treccani": "https://www.treccani.it/enciclopedia/{slug}/",
    "music_in_africa": "https://www.musicinafrica.net/directory/{slug}",
    "all_about_jazz": "https://www.allaboutjazz.com/musicians/{slug}",
    "trouser_press": "https://trouserpress.com/reviews/{slug}/",
    "cravo_albin": "https://dicionariompb.com.br/artista/{slug}/",
    "musica_popular_cl": "https://www.musicapopular.cl/artista/{slug}/",
    "rock_com_ar": "https://rock.com.ar/artistas/{slug}/",
    # Databases
    "genius": "https://genius.com/artists/{slug}",
    "concert_archives": "https://www.concertarchives.org/bands/{slug}",
    "songfacts": "https://www.songfacts.com/facts/{slug}",
    "mubi_cast": "https://mubi.com/en/cast/{slug}",
    # Criticism & Press
    "the_quietus": "https://thequietus.com/artist/{slug}/",
    "new_yorker": "https://www.newyorker.com/tag/{slug}",
    "pan_african_music": "https://pan-african-music.com/en/tag/{slug}/",
    "jazztimes": "https://www.jazztimes.com/tag/{slug}/",
    "rolling_stone": "https://www.rollingstone.com/t/{slug}/",
    "popmatters": "https://www.popmatters.com/tag/{slug}",
    "crack_mag": "https://crackmagazine.net/tag/{slug}/",
    "fact_mag": "https://www.factmag.com/tag/{slug}/",
    "consequence": "https://consequence.net/artist/{slug}/",
}

_BRITANNICA_TOPIC_TEMPLATE = "https://www.britannica.com/topic/{slug}"
_THE_QUIETUS_TAG_TEMPLATE = "https://thequietus.com/tag/{slug}/"

CONTEXT_LINK_PROVIDERS: tuple[str, ...] = tuple(PROVIDER_URL_TEMPLATES.keys())


def slugify_artist_name(value: str) -> str:
    """Fold a Latin artist name into a lowercase hyphenated URL slug."""
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    ascii_like = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", "-", ascii_like).strip("-")


def format_imslp_slug(slug: str) -> str | None:
    """Convert a hyphenated person slug (e.g. ``claude-debussy``) to IMSLP ``Debussy,_Claude``."""
    parts = [part for part in str(slug or "").split("-") if part]
    if len(parts) < 2:
        return None
    surname = parts[-1].capitalize()
    given = "_".join(part.capitalize() for part in parts[:-1])
    return f"{surname},_{given}"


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


def _probe_targets(
    provider_id: str,
    slugs: Iterable[str],
    artist_type: str | None,
) -> list[tuple[str, str]]:
    """Build ``(expected_slug, url)`` probe targets for ``provider_id``."""
    template = PROVIDER_URL_TEMPLATES.get(provider_id)
    if not template:
        return []
    kind = str(artist_type or "").strip().casefold()
    targets: list[tuple[str, str]] = []
    for slug in slugs:
        if not slug:
            continue
        if provider_id == "imslp":
            if kind == "group":
                continue
            imslp_slug = format_imslp_slug(slug)
            if imslp_slug:
                targets.append((imslp_slug, template.format(slug=imslp_slug)))
        elif provider_id == "britannica":
            if kind == "group":
                targets.append((slug, _BRITANNICA_TOPIC_TEMPLATE.format(slug=slug)))
            elif kind == "person":
                targets.append((slug, template.format(slug=slug)))
            else:
                targets.append((slug, template.format(slug=slug)))
                targets.append((slug, _BRITANNICA_TOPIC_TEMPLATE.format(slug=slug)))
        elif provider_id == "the_quietus":
            targets.append((slug, template.format(slug=slug)))
            targets.append((slug, _THE_QUIETUS_TAG_TEMPLATE.format(slug=slug)))
        else:
            targets.append((slug, template.format(slug=slug)))
    return targets


def _final_url_matches(provider_id: str, expected_slug: str, final_url: str) -> bool:
    """Reject CMS fuzzy/prefix redirects whose final path segment is not the exact probed slug."""
    segments = [seg for seg in unquote(urlsplit(final_url).path).split("/") if seg]
    if not segments:
        return False
    last = segments[-1].casefold()
    expected = expected_slug.casefold()
    if provider_id == "imslp":
        return last == f"category:{expected}"
    return last == expected


class ContextLinkResolver:
    """Verify artist-specific reference pages with lightweight HEAD requests."""

    def __init__(self, client, *, timeout: float = 6.0):
        self.client = client
        self.timeout = timeout

    def resolve(
        self,
        provider_id: str,
        slugs: Iterable[str],
        *,
        artist_type: str | None = None,
    ) -> dict[str, str] | None:
        """Return ``{"url": ...}`` on 200, ``{}`` on confirmed 404/410, or ``None`` on transient error."""
        targets = _probe_targets(provider_id, slugs, artist_type)
        if not targets:
            return {}
        had_error = False
        for expected_slug, url in targets:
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
                final_url = str(response.url)
                if not _final_url_matches(provider_id, expected_slug, final_url):
                    continue
                return {"url": final_url}
            if response.status_code not in (404, 410):
                had_error = True
        return None if had_error else {}
