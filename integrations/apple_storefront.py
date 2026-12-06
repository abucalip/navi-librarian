"""Localized Apple Music storefront enrichment behind the shared provider gate (East E4)."""

from __future__ import annotations

import re

import httpx

from app.services.apple_artist_bio import APPLE_HEADERS, APPLE_PAGE_URL, parse_artist_profile
from integrations.provider_gate import apple_music_lane

NUMBER = re.compile(r"[1-9][0-9]*")
APPLE_BIO_LANGUAGES = ("ar", "fr", "en")
STOREFRONTS: dict[str, tuple[tuple[str, str], ...]] = {
    "ar": (("eg", "ar"), ("ma", "ar")),
    "fr": (("fr", "fr"), ("ma", "fr")),
    "en": (("us", "en"),),
}
_BIO_LIMIT = 4000
_TIMEOUT = 6.0
_ARABIC_LETTER = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_LATIN_LETTER = re.compile(r"[A-Za-z\u00C0-\u024F]")
_WORD = re.compile(r"[A-Za-z\u00C0-\u024F]+")
_FRENCH_CONTRACTION = re.compile(r"\b(?:l|d|qu|c|s|n|j|m|t)['’][a-z\u00C0-\u024F]", re.IGNORECASE)
_FRENCH_DIACRITIC = re.compile(r"[éèêëàâäîïôöùûüçœæ]", re.IGNORECASE)
_FRENCH_WORDS = frozenset({
    "le", "la", "les", "des", "du", "de", "un", "une", "et", "est", "sont", "dans", "pour", "par",
    "avec", "sur", "qui", "que", "aux", "au", "son", "sa", "ses", "en", "plus", "comme", "ce",
    "cette", "ces", "mais", "ou", "où", "il", "elle", "ils", "elles", "biographie", "musique",
    "chanteur", "chanteuse", "groupe", "français", "française", "né", "née",
})
_ENGLISH_WORDS = frozenset({
    "the", "and", "of", "to", "in", "is", "was", "were", "for", "with", "his", "her", "their",
    "from", "that", "this", "has", "have", "had", "are", "as", "by", "on", "at", "an", "who",
    "which", "but", "not", "he", "she", "they", "born", "music", "singer", "band", "artist",
})


def bio_matches_language(text: str, lang: str) -> bool:
    """Verify that a storefront biography matches the requested language and script."""
    value = str(text or "").strip()
    if not value:
        return False
    alpha_count = sum(1 for ch in value if ch.isalpha())
    if alpha_count == 0:
        return False
    if lang == "ar":
        arabic_count = len(_ARABIC_LETTER.findall(value))
        return arabic_count >= 3 and (arabic_count / alpha_count) >= 0.5
    if lang not in ("fr", "en"):
        return False
    latin_count = len(_LATIN_LETTER.findall(value))
    if (latin_count / alpha_count) < 0.5:
        return False
    words = [word.casefold() for word in _WORD.findall(value)]
    fr_score = sum(1 for word in words if word in _FRENCH_WORDS) + len(_FRENCH_CONTRACTION.findall(value))
    if _FRENCH_DIACRITIC.search(value):
        fr_score += 1
    en_score = sum(1 for word in words if word in _ENGLISH_WORDS)
    if lang == "fr":
        return en_score <= fr_score
    return fr_score <= en_score


class AppleStorefrontClient:
    """Paced, failure-isolated Apple Music storefront reader anchored by verified P2850 IDs."""

    def __init__(self, client, *, lane=None):
        self.client = client
        self.lane = lane if lane is not None else apple_music_lane(max_wait=5)

    def biography(self, artist_id: str, lang: str) -> dict | None:
        """Fetch a verified localized bio and display name for one Apple Music artist ID.

        Returns a dict on an answered lookup (empty when no bio or localized name exists),
        or ``None`` when the provider could not be reached or was rate-limited.
        """
        ident = str(artist_id or "").strip()
        storefronts = STOREFRONTS.get(lang)
        if not NUMBER.fullmatch(ident) or not storefronts:
            return {}

        answered = False
        fallback: dict | None = None
        for country, locale in storefronts:
            if not self.lane.acquire():
                return None
            url = APPLE_PAGE_URL.format(country=country, artist_id=ident)
            try:
                response = self.client.get(
                    url,
                    params={"l": locale},
                    headers=APPLE_HEADERS,
                    follow_redirects=True,
                    timeout=_TIMEOUT,
                )
                self.lane.penalize_response(response)
                if response.status_code == 404:
                    answered = True
                    continue
                response.raise_for_status()
            except (httpx.HTTPError, ValueError):
                continue

            if response.url.path.rstrip("/").rsplit("/", 1)[-1] != ident:
                continue

            answered = True
            bio, localized_name = parse_artist_profile(response.text, ident)
            if bio and bio_matches_language(bio, lang):
                result = {
                    "bio": bio[:_BIO_LIMIT],
                    "url": str(response.url),
                    "source": "apple_music",
                    "storefront": country,
                    "locale": locale,
                }
                if localized_name:
                    result["name"] = localized_name
                return result
            if fallback is None and localized_name:
                fallback = {
                    "name": localized_name,
                    "url": str(response.url),
                    "source": "apple_music",
                    "storefront": country,
                    "locale": locale,
                }

        if fallback is not None:
            return fallback
        return {} if answered else None
