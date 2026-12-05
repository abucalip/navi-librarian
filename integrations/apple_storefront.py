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
            if bio:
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
