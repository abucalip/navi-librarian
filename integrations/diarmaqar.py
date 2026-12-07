"""Paced access to the Digital Arabic Maqām Archive."""
from __future__ import annotations

import logging
from pathlib import Path
import re
import sqlite3
import time
from urllib.parse import quote

import httpx

from discovery.search.multilingual_norm import lookup_keys
from integrations.provider_gate import Lane, default_gate
from intelligence.store.maqam_cache import MaqamCache

API_ROOT = "https://diarmaqar.net/api"
PROVIDER = "diarmaqar"
PREFERRED_TUNINGS = ("cairocongresstuningcommittee_1932a", "ronzevalle_1904")
FINGERPRINT_TTL = 86400
RETRY_TTL = 300
REQUEST_TIMEOUT = 2.5
PAGE_BUDGET = 5.0
_PREFIXES = ("maqam ", "مقام ")
_IDENTIFIER = re.compile(r"[a-z0-9_]+")

logger = logging.getLogger(__name__)


class ArchiveUnavailable(Exception):
    """The archive could not answer within the available request budget."""


def _key(label: str) -> str:
    return lookup_keys(label.replace("ʿ", "").replace("ʾ", "")).norm_key


def explicit_maqam(label: str) -> bool:
    """Whether a work label explicitly identifies itself as a maqām."""
    return _key(label).startswith(_PREFIXES)


def _names(row):
    return {
        "id": row["idName"], "name": row["displayName"],
        "name_ar": row.get("displayNameAr"),
    }


def _aliases(maqam):
    for label in (maqam["id"], maqam["name"], maqam["name_ar"]):
        if label:
            key = _key(label)
            yield key
            for prefix in _PREFIXES:
                if key.startswith(prefix):
                    yield key.removeprefix(prefix)


def _tuning_pairs(rows):
    return [
        (row["tuningSystem"]["idName"], note)
        for row in rows for note in row["startingNotes"]["idNames"]
    ]


def _card(detail, tuning, note):
    def components(suffix):
        return [
            {"id": row["jinsIdName"], "name": row["jinsDisplayName"],
             "name_ar": row.get("jinsDisplayNameAr"), "degree": row["maqamDegree"]}
            for part in ("primary", "secondary", "tertiary")
            for row in (detail.get(f"{part}Jins{suffix}") or [])
            if row["jinsStatus"] == "matched"
        ]

    neighbors = {}
    for degree, rows in detail["modulations"]["maqamat"].items():
        for row in rows:
            identifier = row["idName"]
            if identifier != detail["maqam"]["idName"]:
                neighbor = neighbors.setdefault(identifier, {**_names(row), "degrees": []})
                neighbor["degrees"].append(degree)

    return {
        **_names(detail["maqam"]), "source": PROVIDER,
        "tuning_system": _names(detail["context"]["tuningSystem"]),
        "starting_note": note,
        "ascending_ajnas": components(""), "descending_ajnas": components("Descending"),
        "citations": [
            {"source_id": ref["sourceId"], "page": ref.get("page"),
             "url": f"{API_ROOT}/sources/{quote(ref['sourceId'], safe='')}"}
            for ref in detail.get("sources", [])
        ],
        "modulation_neighbors": list(neighbors.values()),
        "url": str(httpx.URL(f"{API_ROOT}/maqamat/{quote(detail['maqam']['idName'], safe='')}", params={
            "tuningSystem": tuning, "startingNote": note, "includeArabic": "true", "includeModulations": "true",
        })),
    }


class DiArMaqArClient:
    """Resolve verified archive entries and cache their selected tuning cards."""

    def __init__(self, http: httpx.Client, lane: Lane, cache: MaqamCache, *, budget=PAGE_BUDGET):
        self.http = http
        self.lane = lane
        self.cache = cache
        self.deadline = time.monotonic() + budget

    def _get(self, path, **params):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or not self.lane.acquire(min(0.4, remaining)):
            raise ArchiveUnavailable
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ArchiveUnavailable
        try:
            response = self.http.get(f"{API_ROOT}/{path}", params=params, timeout=min(REQUEST_TIMEOUT, remaining))
            self.lane.penalize_response(response)
            response.raise_for_status()
            return response.json()
        except httpx.RequestError as exc:
            if remaining >= REQUEST_TIMEOUT or not isinstance(exc, httpx.TimeoutException):
                self.lane.penalize(RETRY_TTL)
            raise ArchiveUnavailable from exc
        except (httpx.HTTPStatusError, ValueError) as exc:
            raise ArchiveUnavailable from exc

    def _fingerprint(self):
        cached = self.cache.read("@fingerprint")
        if cached is not None:
            return cached
        try:
            fingerprint = self._get("statistics")["dataFingerprint"]
            if not isinstance(fingerprint, str) or not fingerprint:
                raise ArchiveUnavailable
        except (ArchiveUnavailable, KeyError, TypeError):
            fingerprint = self.cache.read("@fingerprint", stale=True)
            self.cache.write("@fingerprint", fingerprint or "", ttl=RETRY_TTL)
            return fingerprint or ""
        self.cache.write("@fingerprint", fingerprint, ttl=FINGERPRINT_TTL)
        return fingerprint

    def _cached(self, key, fingerprint, fetch, tuning=""):
        cached = self.cache.read(key, tuning, fingerprint=fingerprint)
        if cached is not None:
            return cached
        try:
            value = fetch()
        except ArchiveUnavailable:
            stale = self.cache.read(key, tuning, fingerprint=fingerprint, stale=True)
            if stale is None:
                raise
            return stale
        self.cache.write(key, value, tuning, fingerprint=fingerprint)
        return value

    def _index(self):
        data = self._get("maqamat", includeArabic="true")["data"]
        return [_names(row["maqam"]) for row in data]

    def _availability(self, maqam_id, fingerprint):
        return self._cached(
            f"@availability:{maqam_id}", fingerprint,
            lambda: _tuning_pairs(self._get(f"maqamat/{maqam_id}/availability")["availability"]["data"]),
        )

    def card(self, labels):
        """Select a unique whole-label match and its first supported preferred tuning."""
        keys = {_key(label) for label in labels if label}
        if not keys:
            return None
        fingerprint = self._fingerprint()
        index = self._cached("@index", fingerprint, self._index)
        matched = [row["id"] for row in index if keys.intersection(_aliases(row))]
        if len(matched) != 1 or not _IDENTIFIER.fullmatch(matched[0]):
            return None
        maqam_id = matched[0]
        pairs = self._availability(maqam_id, fingerprint)
        for preferred in PREFERRED_TUNINGS:
            favored = [pair for pair in pairs if pair[0] == preferred]
            if favored:
                pairs = favored
                break
        if not pairs:
            return None
        tuning, note = pairs[0]
        return self._cached(
            maqam_id, fingerprint,
            lambda: _card(self._get(f"maqamat/{maqam_id}", tuningSystem=tuning, startingNote=note,
                                    includeArabic="true", includeSources="true", includeModulations="true"),
                          tuning, note),
            tuning,
        )

    def modulation_routes(self, source: str, target: str, tuning: str, note: str, *, max_hops: int = 1):
        """Fetch routes between two base forms available in the requested tuning."""
        if not all(_IDENTIFIER.fullmatch(maqam) for maqam in (source, target)):
            return None
        fingerprint = self._fingerprint()
        for maqam in (source, target):
            if not any(tuple(pair) == (tuning, note) for pair in self._availability(maqam, fingerprint)):
                return None
        return self._get("modulation-routes", fromMaqam=source, toMaqam=target, tuningSystem=tuning,
                         startingNote=note, includeArabic="true", maxHops=max_hops)


def read_maqam_card(data_dir: Path | None, labels) -> dict | None:
    """Best-effort enrichment. The base page can always be served on its own."""
    if not data_dir or not any(labels):
        return None
    try:
        with httpx.Client() as http:
            return DiArMaqArClient(http, Lane(default_gate(data_dir), PROVIDER), MaqamCache(data_dir)).card(labels)
    except (ArchiveUnavailable, OSError, sqlite3.Error, AttributeError, KeyError, TypeError, ValueError) as exc:
        logger.debug("Maqām card unavailable (%s)", type(exc).__name__)
        return None
