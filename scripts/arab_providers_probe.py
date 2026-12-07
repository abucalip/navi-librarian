"""Live probe and reference httpx clients for 7 Arabic music metadata providers.

Evaluates latency, error rates, and coverage across a 12-artist pan-Arab panel,
5 canonical sung poems, and 6 core maqamat (see docs/plans/Arab.md).

Usage:
    PYTHONPATH=. python3 scripts/arab_providers_probe.py --output /tmp/arab_probe.json
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import html
import json
from pathlib import Path
import re
import statistics
import time
from typing import Any
from urllib.parse import quote, urljoin

import httpx

from discovery.search.multilingual_norm import _lookup_key, optional_key

DEFAULT_USER_AGENT = "Discair/1.0 (+https://github.com/abucalip/navi-librarian)"

ARTIST_PANEL: tuple[dict[str, str], ...] = (
    {"ar": "أم كلثوم", "en": "Oum Kalthoum", "region": "Egypt", "era": "Golden Age"},
    {"ar": "محمد عبد الوهاب", "en": "Mohammed Abdel Wahab", "region": "Egypt", "era": "Golden Age"},
    {"ar": "سيد درويش", "en": "Sayed Darwish", "region": "Egypt", "era": "Nahda"},
    {"ar": "صالح عبد الحي", "en": "Salih Abd al-Hayy", "region": "Egypt", "era": "Nahda"},
    {"ar": "فيروز", "en": "Fairuz", "region": "Lebanon", "era": "Classic/Modern"},
    {"ar": "زياد الرحباني", "en": "Ziad Rahbani", "region": "Lebanon", "era": "Modern/Jazz"},
    {"ar": "صباح فخري", "en": "Sabah Fakhri", "region": "Syria", "era": "Aleppo/Tarab"},
    {"ar": "ناظم الغزالي", "en": "Nazem al-Ghazali", "region": "Iraq", "era": "Iraqi Maqam"},
    {"ar": "الحاج محمد العنقى", "en": "El Hadj M'Hamed El Anka", "region": "Algeria", "era": "Chaabi"},
    {"ar": "الشاب خالد", "en": "Cheb Khaled", "region": "Algeria", "era": "Rai"},
    {"ar": "طلال مداح", "en": "Talal Maddah", "region": "Saudi Arabia", "era": "Khaleeji"},
    {"ar": "كايروكي", "en": "Cairokee", "region": "Egypt", "era": "Indie/Rock"},
)

POEM_WORK_PANEL: tuple[str, ...] = (
    "الأطلال",
    "أراك عصي الدمع",
    "ولد الهدى",
    "موطني",
    "نهج البردة",
)

MAQAM_PANEL: tuple[str, ...] = (
    "maqam_rast",
    "maqam_hijaz",
    "maqam_nahawand",
    "maqam_saba",
    "maqam_ajam_ajam_murassa",
    "maqam_kurd",
)


def _strip_html(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", text or "")
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _norm(text: str) -> str:
    return optional_key(_lookup_key(text or ""))


def _name_matches(query_ar: str, candidate: str) -> bool:
    q = _norm(query_ar)
    c = _norm(candidate)
    if not q or not c:
        return False
    if q in c or c in q:
        return True
    q_tokens = [tok for tok in q.split() if len(tok) >= 3]
    c_tokens = set(c.split())
    return bool(q_tokens) and sum(1 for tok in q_tokens if tok in c_tokens) >= min(2, len(q_tokens))


@dataclass
class TimedResult:
    """Provider payload wrapped with measured wall-clock latency."""

    ok: bool
    latency_ms: float
    data: Any
    status_code: int | None = None
    error: str | None = None


class _BaseProviderClient:
    """Shared paced HTTP helper mirroring provider_gate spacing discipline."""

    provider_id: str = "base"
    min_interval_s: float = 0.30

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        timeout: float = 10.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._owns_client = client is None
        self.client = client or httpx.Client(
            headers={"User-Agent": user_agent, "Accept": "application/json, text/html;q=0.9, */*;q=0.8"},
            timeout=timeout,
            follow_redirects=True,
        )
        self._last_request_at = 0.0

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_request_at
        if self._last_request_at > 0 and elapsed < self.min_interval_s:
            time.sleep(self.min_interval_s - elapsed)
        self._last_request_at = time.monotonic()

    def _get(self, url: str, *, params: dict[str, Any] | None = None, as_json: bool = True) -> TimedResult:
        self._pace()
        t0 = time.perf_counter()
        try:
            resp = self.client.get(url, params=params)
            ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code == 404:
                return TimedResult(ok=True, latency_ms=ms, data=None, status_code=404)
            resp.raise_for_status()
            payload = resp.json() if as_json else resp.text
            return TimedResult(ok=True, latency_ms=ms, data=payload, status_code=resp.status_code)
        except (httpx.HTTPError, ValueError) as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            code = getattr(getattr(exc, "response", None), "status_code", None)
            return TimedResult(ok=False, latency_ms=ms, data=None, status_code=code, error=str(exc))


class AmarFoundationClient(_BaseProviderClient):
    """AMAR Foundation Arabic WP REST API client (artist-cards, posts, taxonomies)."""

    provider_id = "amar_ar"
    min_interval_s = 0.35
    BASE = "https://www.amar-foundation.org/ar/wp-json/wp/v2"

    def __init__(self, client: httpx.Client | None = None, **kwargs: Any) -> None:
        super().__init__(client, **kwargs)
        self._roles: dict[int, str] | None = None
        self._instruments: dict[int, str] | None = None

    def load_taxonomies(self) -> tuple[TimedResult, TimedResult]:
        r_roles = self._get(f"{self.BASE}/artist_role", params={"per_page": 100})
        if r_roles.ok and isinstance(r_roles.data, list):
            self._roles = {int(item["id"]): str(item["name"]) for item in r_roles.data}
        r_inst = self._get(f"{self.BASE}/artist_instrument", params={"per_page": 100})
        if r_inst.ok and isinstance(r_inst.data, list):
            self._instruments = {int(item["id"]): str(item["name"]) for item in r_inst.data}
        return r_roles, r_inst

    def search_artist_card(self, query: str, *, per_page: int = 5) -> TimedResult:
        res = self._get(f"{self.BASE}/artist-cards", params={"search": query, "per_page": per_page})
        if not res.ok or not isinstance(res.data, list):
            return res
        items = []
        for row in res.data:
            acf = row.get("acf") if isinstance(row.get("acf"), dict) else {}
            role_ids = row.get("artist_role") or acf.get("roles") or []
            inst_ids = row.get("artist_instrument") or acf.get("instruments") or []
            roles = [self._roles.get(int(i), str(i)) for i in role_ids] if self._roles else list(role_ids)
            instruments = (
                [self._instruments.get(int(i), str(i)) for i in inst_ids]
                if self._instruments
                else list(inst_ids)
            )
            items.append(
                {
                    "id": row.get("id"),
                    "name_ar": acf.get("name_ar") or _strip_html(row.get("title", {}).get("rendered", "")),
                    "name_latin": acf.get("name_latin") or "",
                    "kind": acf.get("kind") or "",
                    "birth": acf.get("birth") or {},
                    "death": acf.get("death") or {},
                    "roles": roles,
                    "instruments": instruments,
                    "bio_ar": _strip_html(acf.get("bio") or ""),
                    "url": row.get("link") or "",
                    "source": self.provider_id,
                }
            )
        return TimedResult(ok=True, latency_ms=res.latency_ms, data=items, status_code=res.status_code)


class MarefaClient(_BaseProviderClient):
    """Marefa Arabic MediaWiki encyclopedia client with disambiguation detection."""

    provider_id = "marefa_ar"
    min_interval_s = 0.30
    API = "https://www.marefa.org/w/api.php"
    _DISAMBIG_CAT = "تصنيف:صفحات توضيح"

    def search(self, query: str, *, limit: int = 5) -> TimedResult:
        res = self._get(
            self.API,
            params={"action": "query", "list": "search", "srsearch": query, "srlimit": limit, "format": "json"},
        )
        if not res.ok or not isinstance(res.data, dict):
            return res
        hits = res.data.get("query", {}).get("search", [])
        return TimedResult(
            ok=True,
            latency_ms=res.latency_ms,
            status_code=res.status_code,
            data=[
                {
                    "pageid": hit.get("pageid"),
                    "title": hit.get("title"),
                    "snippet": _strip_html(hit.get("snippet", "")),
                    "url": f"https://www.marefa.org/{quote(str(hit.get('title', '')).replace(' ', '_'))}",
                }
                for hit in hits
            ],
        )

    def get_summary(self, title: str) -> TimedResult:
        res = self._get(
            self.API,
            params={
                "action": "query",
                "titles": title,
                "redirects": 1,
                "prop": "extracts|categories|pageimages|info",
                "exintro": 1,
                "explaintext": 1,
                "inprop": "url",
                "pithumbsize": 400,
                "cllimit": 15,
                "format": "json",
            },
        )
        if not res.ok or not isinstance(res.data, dict):
            return res
        pages = list(res.data.get("query", {}).get("pages", {}).values())
        if not pages or "missing" in pages[0]:
            return TimedResult(ok=True, latency_ms=res.latency_ms, data=None, status_code=res.status_code)
        page = pages[0]
        cats = [cat["title"] for cat in page.get("categories", [])]
        return TimedResult(
            ok=True,
            latency_ms=res.latency_ms,
            status_code=res.status_code,
            data={
                "title": page.get("title"),
                "url": page.get("fullurl"),
                "extract_ar": (page.get("extract") or "").strip(),
                "thumbnail": page.get("thumbnail", {}).get("source"),
                "categories": cats,
                "is_disambiguation": self._DISAMBIG_CAT in cats,
                "source": self.provider_id,
            },
        )


class DiArMaqArClient(_BaseProviderClient):
    """Digital Arabic Maqam Archive OpenAPI 3.1 REST client."""

    provider_id = "diarmaqar"
    min_interval_s = 0.25
    BASE = "https://diarmaqar.net/api"

    def get_statistics(self) -> TimedResult:
        return self._get(f"{self.BASE}/statistics")

    def get_maqam(
        self,
        id_name: str,
        *,
        tuning_system: str = "cairocongresstuningcommittee_1932a",
        starting_note: str = "yegah",
        pitch_class_data_type: str = "cents",
    ) -> TimedResult:
        res = self._get(
            f"{self.BASE}/maqamat/{quote(id_name)}",
            params={
                "tuningSystem": tuning_system,
                "startingNote": starting_note,
                "pitchClassDataType": pitch_class_data_type,
            },
        )
        if not res.ok or not isinstance(res.data, dict):
            return res
        data = res.data
        maqam = data.get("maqam") or data
        return TimedResult(
            ok=True,
            latency_ms=res.latency_ms,
            status_code=res.status_code,
            data={
                "idName": maqam.get("idName") or id_name,
                "displayName": maqam.get("displayName") or "",
                "tuningSystem": tuning_system,
                "startingNote": starting_note,
                "ajnas": data.get("ajnas") or [],
                "suyur_count": len(data.get("suyur") or []),
                "sources": data.get("sources") or [],
                "url": f"https://diarmaqar.net/ar/maqamat/{quote(id_name)}",
                "source": self.provider_id,
            },
        )


class ElCinemaClient(_BaseProviderClient):
    """ElCinema structured HTML client for person search, Arabic bios, and film/soundtrack credits."""

    provider_id = "elcinema_ar"
    min_interval_s = 0.50
    BASE = "https://elcinema.com"

    def search_person(self, query: str, *, limit: int = 5) -> TimedResult:
        res = self._get(f"{self.BASE}/search/", params={"q": query}, as_json=False)
        if not res.ok or not isinstance(res.data, str):
            return res
        matches = re.findall(r'href="(/person/(\d+)/)"[^>]*>([^<]{2,80})</a>', res.data)
        seen: set[str] = set()
        results = []
        for path, pid, name in matches:
            clean = _strip_html(name)
            if not clean or pid in seen:
                continue
            seen.add(pid)
            results.append({"id": pid, "name_ar": clean, "url": urljoin(self.BASE, path), "source": self.provider_id})
            if len(results) >= limit:
                break
        return TimedResult(ok=True, latency_ms=res.latency_ms, data=results, status_code=res.status_code)

    def get_person(self, person_id: str) -> TimedResult:
        url = f"{self.BASE}/person/{person_id}/"
        res = self._get(url, as_json=False)
        if not res.ok or not isinstance(res.data, str):
            return res
        page = res.data
        bio = ""
        for para in re.findall(r"<p[^>]*>(.*?)</p>", page, re.S):
            text = _strip_html(para).replace("...اقرأ المزيد", " ").replace("اقرأ المزيد", " ")
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) >= 60 and "ملفات تعريف الارتباط" not in text and "جميع الحقوق محفوظة" not in text:
                bio = text
                break
        works = []
        seen_w: set[str] = set()
        for path, wid, wtitle in re.findall(r'href="(/work/(\d+)/)"[^>]*>([^<]{2,80})</a>', page):
            title = _strip_html(wtitle)
            if not title or wid in seen_w:
                continue
            seen_w.add(wid)
            works.append({"id": wid, "title": title, "url": urljoin(self.BASE, path)})
        return TimedResult(
            ok=True,
            latency_ms=res.latency_ms,
            status_code=res.status_code,
            data={"id": person_id, "bio_ar": bio, "work_count": len(works), "works_sample": works[:10], "url": url},
        )


class HibrEditorialClient(_BaseProviderClient):
    """7iber WordPress REST API client with title-match precision filtering."""

    provider_id = "hibr_ar"
    min_interval_s = 0.35
    BASE = "https://www.7iber.com/wp-json/wp/v2"

    def search_articles(self, query: str, *, per_page: int = 10, require_title_match: bool = True) -> TimedResult:
        res = self._get(f"{self.BASE}/posts", params={"search": query, "per_page": per_page})
        if not res.ok or not isinstance(res.data, list):
            return res
        q_norm = _norm(query)
        articles = []
        for row in res.data:
            title = _strip_html(row.get("title", {}).get("rendered", ""))
            if require_title_match and q_norm not in _norm(title):
                continue
            articles.append(
                {
                    "id": row.get("id"),
                    "title": title,
                    "date": (row.get("date") or "")[:10],
                    "excerpt": _strip_html(row.get("excerpt", {}).get("rendered", ""))[:260],
                    "url": row.get("link") or "",
                    "source": self.provider_id,
                }
            )
        return TimedResult(ok=True, latency_ms=res.latency_ms, data=articles, status_code=res.status_code)


class ArabMusicMagazineClient(_BaseProviderClient):
    """Arab Academy of Music journal client with title-relevance ranking."""

    provider_id = "arab_music_mag"
    min_interval_s = 0.50
    BASE = "https://arabmusicmagazine.org"

    def search_articles(self, query: str, *, limit: int = 10) -> TimedResult:
        res = self._get(
            f"{self.BASE}/index.php",
            params={"option": "com_search", "searchword": query, "searchphrase": "exact"},
            as_json=False,
        )
        if not res.ok or not isinstance(res.data, str):
            return res
        blocks = re.findall(
            r'<dt class="result-title"[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?</dt>\s*'
            r'(?:<dd class="result-category"[^>]*>(.*?)</dd>)?\s*'
            r'(?:<dd class="result-text"[^>]*>(.*?)</dd>)?',
            res.data,
            re.S,
        )
        q_norm = _norm(query)
        items = []
        for href, title, cat, snippet in blocks:
            t_clean = _strip_html(title)
            s_clean = _strip_html(snippet)[:240]
            in_title = q_norm in _norm(t_clean)
            if not (in_title or q_norm in _norm(s_clean)):
                continue
            items.append(
                {
                    "title": t_clean,
                    "category": _strip_html(cat),
                    "snippet": s_clean,
                    "title_match": in_title,
                    "url": urljoin(self.BASE, href),
                    "source": self.provider_id,
                }
            )
        items.sort(key=lambda item: (not item["title_match"], item["title"]))
        return TimedResult(ok=True, latency_ms=res.latency_ms, data=items[:limit], status_code=res.status_code)


class ArabicWikisourceClient(_BaseProviderClient):
    """Arabic Wikisource MediaWiki client for classical sung poems (qasa'id, muwashshahat)."""

    provider_id = "ar_wikisource"
    min_interval_s = 0.25
    API = "https://ar.wikisource.org/w/api.php"

    def search_poem(self, query: str, *, limit: int = 5) -> TimedResult:
        res = self._get(
            self.API,
            params={"action": "query", "list": "search", "srsearch": query, "srlimit": limit, "format": "json"},
        )
        if not res.ok or not isinstance(res.data, dict):
            return res
        hits = res.data.get("query", {}).get("search", [])
        return TimedResult(
            ok=True,
            latency_ms=res.latency_ms,
            status_code=res.status_code,
            data=[
                {
                    "pageid": hit.get("pageid"),
                    "title": hit.get("title"),
                    "snippet": _strip_html(hit.get("snippet", "")),
                    "url": f"https://ar.wikisource.org/wiki/{quote(str(hit.get('title', '')).replace(' ', '_'))}",
                    "source": self.provider_id,
                }
                for hit in hits
            ],
        )


def _latency_stats(samples: list[float], errors: int) -> dict[str, Any]:
    if not samples:
        return {"requests": 0, "errors": errors, "min_ms": None, "p50_ms": None, "p95_ms": None, "max_ms": None}
    ordered = sorted(samples)
    p95_idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return {
        "requests": len(ordered),
        "errors": errors,
        "min_ms": round(ordered[0], 1),
        "p50_ms": round(statistics.median(ordered), 1),
        "p95_ms": round(ordered[p95_idx], 1),
        "max_ms": round(ordered[-1], 1),
    }


def run_probe() -> dict[str, Any]:
    """Execute live latency and coverage probes across all 7 Arabic providers."""
    results: dict[str, Any] = {}

    amar = AmarFoundationClient()
    lat, errs, hits = [], 0, 0
    for res in amar.load_taxonomies():
        lat.append(res.latency_ms)
        errs += int(not res.ok)
    for artist in ARTIST_PANEL:
        res = amar.search_artist_card(artist["ar"])
        lat.append(res.latency_ms)
        errs += int(not res.ok)
        if res.ok and any(_name_matches(artist["ar"], item["name_ar"]) for item in (res.data or [])):
            hits += 1
    amar.close()
    results["amar_ar"] = {"hits": f"{hits}/{len(ARTIST_PANEL)}", "latency": _latency_stats(lat, errs)}

    marefa = MarefaClient()
    lat, errs, hits = [], 0, 0
    for artist in ARTIST_PANEL:
        res = marefa.search(artist["ar"])
        lat.append(res.latency_ms)
        errs += int(not res.ok)
        if res.ok and any(_name_matches(artist["ar"], item["title"]) for item in (res.data or [])):
            hits += 1
    marefa.close()
    results["marefa_ar"] = {"hits": f"{hits}/{len(ARTIST_PANEL)}", "latency": _latency_stats(lat, errs)}

    elcinema = ElCinemaClient()
    lat, errs, hits = [], 0, 0
    for artist in ARTIST_PANEL:
        res = elcinema.search_person(artist["ar"])
        lat.append(res.latency_ms)
        errs += int(not res.ok)
        if res.ok and any(_name_matches(artist["ar"], item["name_ar"]) for item in (res.data or [])):
            hits += 1
    elcinema.close()
    results["elcinema_ar"] = {"hits": f"{hits}/{len(ARTIST_PANEL)}", "latency": _latency_stats(lat, errs)}

    diar = DiArMaqArClient()
    lat, errs, hits = [], 0, 0
    st_res = diar.get_statistics()
    lat.append(st_res.latency_ms)
    errs += int(not st_res.ok)
    for maqam_id in MAQAM_PANEL:
        res = diar.get_maqam(maqam_id)
        lat.append(res.latency_ms)
        errs += int(not res.ok)
        if res.ok and res.data:
            hits += 1
    diar.close()
    results["diarmaqar"] = {"hits": f"{hits}/{len(MAQAM_PANEL)}", "latency": _latency_stats(lat, errs)}

    hibr = HibrEditorialClient()
    lat, errs, hits = [], 0, 0
    for artist in ARTIST_PANEL:
        res = hibr.search_articles(artist["ar"], require_title_match=True)
        lat.append(res.latency_ms)
        errs += int(not res.ok)
        if res.ok and res.data:
            hits += 1
    hibr.close()
    results["hibr_ar"] = {"hits": f"{hits}/{len(ARTIST_PANEL)}", "latency": _latency_stats(lat, errs)}

    amm = ArabMusicMagazineClient()
    lat, errs, hits = [], 0, 0
    for artist in ARTIST_PANEL:
        res = amm.search_articles(artist["ar"])
        lat.append(res.latency_ms)
        errs += int(not res.ok)
        if res.ok and res.data:
            hits += 1
    amm.close()
    results["arab_music_mag"] = {"hits": f"{hits}/{len(ARTIST_PANEL)}", "latency": _latency_stats(lat, errs)}

    wikisource = ArabicWikisourceClient()
    lat, errs, hits = [], 0, 0
    for poem in POEM_WORK_PANEL:
        res = wikisource.search_poem(poem)
        lat.append(res.latency_ms)
        errs += int(not res.ok)
        if res.ok and any(_name_matches(poem, item["title"]) for item in (res.data or [])):
            hits += 1
    wikisource.close()
    results["ar_wikisource"] = {"hits": f"{hits}/{len(POEM_WORK_PANEL)}", "latency": _latency_stats(lat, errs)}

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Probe 7 Arabic music metadata providers.")
    parser.add_argument("--output", type=Path, help="Optional JSON path for benchmark output.")
    args = parser.parse_args()
    summary = run_probe()
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
