"""Fetch identifiers and attributed metadata for an already anchored artist."""

import json
from urllib.parse import quote, urlsplit
import re

import httpx

from discovery.search.limiter import SourceLimiter
from discovery.search.multilingual_norm import lookup_keys
from integrations.provider_gate import musicbrainz_lane

MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
QID = re.compile(r"Q[1-9][0-9]*")
NUMBER = re.compile(r"[1-9][0-9]*")
LANGUAGES = ("ar", "fr", "en")
PROPERTIES = {
    "mbid": "P434", "discogs": "P1953", "viaf": "P214", "bnf": "P268",
    "loc": "P244", "isni": "P213", "apple": "P2850", "deezer": "P2722",
}
_LIMITER = SourceLimiter({"wikidata": 1.0, "wikipedia": 0.25, "viaf": 1.0, "discogs": 1.2, "commons": 0.5})
_HEADERS = {"User-Agent": "Discair/1.0 (https://github.com/abucalip/navi-librarian)", "Accept": "application/json"}
_MB = "https://musicbrainz.org/ws/2"
_WD = "https://www.wikidata.org"


def _list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _viaf_keys(value):
    if isinstance(value, dict):
        return {key.rsplit(":", 1)[-1]: _viaf_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_viaf_keys(item) for item in value]
    return value


def _claims(entity, prop):
    return [
        statement["mainsnak"]["datavalue"]["value"]
        for statement in entity.get("claims", {}).get(prop, [])
        if statement.get("rank") != "deprecated" and statement.get("mainsnak", {}).get("datavalue")
    ]


def _spelling(text, source, lang="", release=""):
    return {"text": text, "source": source, "lang": lang or "", "credited_release_id": release}


def amar_lookup(artist, spellings):
    """Return the lookup terms and stable cache basis, excluding AMAR's own evidence."""
    names = list(dict.fromkeys([
        artist["name"], *(row["text"] for row in spellings if row["source"] != "amar"),
    ]))
    names = sorted(names, key=lambda name: lookup_keys(name).script != "Arab")[:3]
    return names, json.dumps(names, ensure_ascii=False)


def marefa_lookup(artist, spellings):
    """Use the owned name and independently sourced Arabic aliases."""
    names = list(dict.fromkeys([
        artist["name"], *(row["text"] for row in spellings if row["source"] != "amar"),
    ]))
    names = [name for name in names if lookup_keys(name).script == "Arab"][:3]
    return names, json.dumps(names, ensure_ascii=False) if names else ""


def substantial_arabic_bio(bio):
    """Treat very short summaries and MediaWiki stub notices as incomplete."""
    text = bio.split("هذه بذرة", 1)[0].split("هذه المقالة بذرة", 1)[0]
    return len(text.split()) >= 25


def amar_evidence(card):
    """Project an AMAR card into existing spelling, biography and era shapes."""
    spellings = [_spelling(card[field], "amar", lang) for field, lang in
                 (("name_ar", "ar"), ("name_latin", "")) if card.get(field)]
    biography = {"bio": card["bio_ar"], "source": "amar", "url": card["url"]} if card.get("bio_ar") else {}
    era = {}
    for field, key in (("birth", "begin"), ("death", "end")):
        date = card.get(field, {})
        if date.get("year") and not date.get("circa"):
            era[key] = str(date["year"])
    return spellings, biography, era


def _linked_ids(relations):
    ids = {}
    for relation in relations:
        url = urlsplit(relation.get("url", {}).get("resource", ""))
        parts = url.path.strip("/").split("/")
        if url.hostname in ("wikidata.org", "www.wikidata.org") and QID.fullmatch(parts[-1]):
            ids.setdefault("qid", []).append(parts[-1])
        elif url.hostname in ("discogs.com", "www.discogs.com") and parts[0] in ("artist", "release"):
            match = NUMBER.fullmatch(parts[-1].split("-", 1)[0])
            if match:
                kind = "discogs" if parts[0] == "artist" else "discogs_release"
                ids.setdefault(kind, []).append(match[0])
        elif url.hostname in ("viaf.org", "www.viaf.org") and NUMBER.fullmatch(parts[-1]):
            ids.setdefault("viaf", []).append(parts[-1])
        elif url.hostname in ("isni.org", "www.isni.org"):
            value = parts[-1].replace(" ", "").upper()
            if re.fullmatch(r"[0-9]{15}[0-9X]", value):
                ids.setdefault("isni", []).append(value)
    return ids


class ArtistCrosswalk:
    """Paced provider calls, with a distinct result for a failed request."""

    def __init__(self, client, discogs_token="", *, lane=None, limiter=None):
        self.client = client
        self.token = discogs_token
        self.lane = lane if lane is not None else musicbrainz_lane(max_wait=5)
        self.limiter = limiter if limiter is not None else _LIMITER

    def _get(self, source, url, *, params=None):
        if source == "musicbrainz":
            admitted = self.lane.acquire()
        else:
            admitted = self.limiter.admit(source, 5)
        if not admitted:
            return None
        headers = dict(_HEADERS)
        if source == "discogs" and self.token:
            headers["Authorization"] = f"Discogs token={self.token}"
        try:
            response = self.client.get(url, params=params, headers=headers, timeout=6)
            if source == "musicbrainz":
                self.lane.penalize_response(response)
            if response.status_code == 404:
                return {}
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        return payload if isinstance(payload, dict) and "error" not in payload else None

    def qids(self, mbids=(), discogs_ids=()):
        """Batch external IDs to Wikidata. Ambiguous claims remain visible to the caller."""
        anchors = {
            "mbid": sorted({value for value in mbids if MBID.fullmatch(value)}),
            "discogs": sorted({value for value in discogs_ids if NUMBER.fullmatch(value)}),
        }
        result = {}
        for kind, values in anchors.items():
            for offset in range(0, len(values), 50):
                chunk = values[offset:offset + 50]
                terms = " ".join(f'"{value}"' for value in chunk)
                query = f"SELECT ?id ?item WHERE {{ VALUES ?id {{ {terms} }} ?item wdt:{PROPERTIES[kind]} ?id . }}"
                data = self._get("wikidata", "https://query.wikidata.org/sparql",
                                 params={"query": query, "format": "json"})
                if data is None or "results" not in data:
                    continue
                found = {value: set() for value in chunk}
                for row in data["results"].get("bindings", []):
                    value = row["id"]["value"]
                    qid = row["item"]["value"].rsplit("/", 1)[-1]
                    if value in found and QID.fullmatch(qid):
                        found[value].add(qid)
                result.update({(kind, value): sorted(ids) for value, ids in found.items()})
        return result

    def entities(self, qids):
        """Read the reverse crosswalk in batches of at most 50 items."""
        ids = sorted({qid for qid in qids if QID.fullmatch(qid)})
        entities = {}
        for offset in range(0, len(ids), 50):
            chunk = ids[offset:offset + 50]
            data = self._get("wikidata", _WD + "/w/api.php", params={
                "action": "wbgetentities", "format": "json", "ids": "|".join(chunk),
                "props": "claims|labels|aliases|sitelinks",
                "sitefilter": "|".join(lang + "wiki" for lang in LANGUAGES),
            })
            if data is not None:
                entities.update({qid: item for qid, item in data.get("entities", {}).items()
                                 if qid in chunk and "missing" not in item})
        return entities

    def musicbrainz(self, mbid):
        """Read aliases, lifespan, identity links and artist relationships."""
        data = self._get("musicbrainz", f"{_MB}/artist/{mbid}",
                         params={"fmt": "json", "inc": "aliases+artist-rels+url-rels"})
        if data is None:
            return None
        if data.get("id") != mbid:
            return {}
        relations = data.get("relations", [])
        ids = _linked_ids(relations)
        ids["mbid"] = [mbid]
        return {
            "ids": ids, "type": data.get("type"), "era": data.get("life-span") or {},
            "spellings": [_spelling(row.get("name"), "musicbrainz", row.get("locale"))
                          for row in data.get("aliases", []) if row.get("type") != "Search hint"]
                         + [_spelling(data.get("name"), "musicbrainz")],
            "neighbors": [
                {"source": "musicbrainz", "kind": "artist", "id": row["artist"]["id"],
                 "name": row["artist"].get("name"), "role": row.get("type"),
                 "direction": row.get("direction"), "attributes": row.get("attributes", [])}
                for row in relations if row.get("artist", {}).get("id")
            ],
        }

    def release(self, release_id):
        """Read credits only from an owned edition identified by its release tag."""
        data = self._get("musicbrainz", f"{_MB}/release/{release_id}", params={
            "fmt": "json", "inc": "artist-credits+labels+artist-rels+url-rels",
        })
        if data is None:
            return None
        if data.get("id") != release_id:
            return {}
        credits = data.get("artist-credit", [])
        neighbors = [
            {"source": "musicbrainz", "kind": "artist", "id": credit["artist"]["id"],
             "name": credit["artist"].get("name"), "role": "release credit"}
            for credit in credits if credit.get("artist", {}).get("id")
        ]
        neighbors += [
            {"source": "musicbrainz", "kind": "label", "id": row["label"]["id"],
             "name": row["label"].get("name"), "role": "release label"}
            for row in data.get("label-info", []) if (row.get("label") or {}).get("id")
        ]
        neighbors += [
            {"source": "musicbrainz", "kind": "artist", "id": row["artist"]["id"],
             "name": row["artist"].get("name"), "role": row.get("type"),
             "attributes": row.get("attributes", [])}
            for row in data.get("relations", []) if row.get("artist", {}).get("id")
        ]
        ids = _linked_ids(data.get("relations", []))
        return {
            "credits": [{"id": credit["artist"]["id"], "name": credit.get("name")}
                        for credit in credits if credit.get("artist", {}).get("id")],
            "neighbors": neighbors,
            "discogs_releases": ids.get("discogs_release", []),
        }

    def portrait(self, url):
        """Download a small Commons derivative for offline artist pages."""
        parts = urlsplit(url)
        if (parts.scheme, parts.netloc) != ("https", "commons.wikimedia.org"):
            return None
        if not parts.path.startswith("/wiki/Special:FilePath/") or not self.limiter.admit("commons", 5):
            return None
        try:
            with self.client.stream("GET", url, params={"width": 480}, headers=_HEADERS,
                                    timeout=6, follow_redirects=True) as response:
                response.raise_for_status()
                media_type = response.headers.get("content-type", "").partition(";")[0]
                if media_type not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
                    return None
                image = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    image.extend(chunk)
                    if len(image) > 768 * 1024:
                        return None
                return (media_type, bytes(image)) if image else None
        except httpx.HTTPError:
            return None

    def biography(self, lang, title, qid):
        url = f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/" + quote(title.replace(" ", "_"), safe="")
        data = self._get("wikipedia", url)
        if data is None:
            return None
        if data.get("wikibase_item") == qid and data.get("type") != "disambiguation" and data.get("extract"):
            return {"bio": data["extract"][:4000], "url": f"https://{lang}.wikipedia.org/wiki/" + quote(title)}
        return {}

    def viaf(self, ident):
        data = self._get("viaf", f"https://viaf.org/viaf/{ident}")
        if data is None or "message" in data:
            return None
        data = _viaf_keys(data)
        data = data.get("VIAFCluster", data)
        if str(data.get("viafID")) != ident:
            return {}
        spellings = []
        for heading in _list((data.get("mainHeadings") or {}).get("data")):
            for source in _list((heading.get("sources") or {}).get("s")):
                if source in ("EGAXA", "BNF", "LC"):
                    spellings.append(_spelling(heading.get("text"), f"viaf:{source}"))
        for wrapper in _list((data.get("x400s") or {}).get("x400")):
            datafield = wrapper.get("datafield") or {}
            sources = _list((wrapper.get("sources") or {}).get("s"))
            for subfield in _list(datafield.get("subfield")):
                if subfield.get("@code") == "a":
                    spellings.extend(_spelling(subfield.get("#text"), f"viaf:{source}")
                                     for source in sources if source in ("EGAXA", "BNF", "LC"))
        authority_ids = {}
        for source in _list((data.get("sources") or {}).get("source")):
            value = source.get("#text") if isinstance(source, dict) else source
            if isinstance(value, str) and value.startswith("ISNI|"):
                authority_ids.setdefault("isni", []).append(value.partition("|")[2])
        return {"spellings": spellings, "ids": authority_ids}

    def discogs(self, ident, release_id=None):
        if release_id:
            return self._discogs_release(ident, release_id)
        data = self._get("discogs", f"https://api.discogs.com/artists/{ident}")
        if data is None:
            return None
        if str(data.get("id")) != ident:
            return {}
        return {
            "ids": {"discogs": [ident]},
            "spellings": [_spelling(name, "discogs") for name in data.get("namevariations", [])],
            "neighbors": [
                {"source": "discogs", "kind": "artist", "id": str(row["id"]),
                 "name": row.get("name"), "role": key}
                for key in ("members", "groups") for row in data.get(key, []) if row.get("id")
            ],
        }

    def _discogs_release(self, ident, release_id):
        data = self._get("discogs", f"https://api.discogs.com/releases/{release_id}")
        if data is None:
            return None
        if str(data.get("id")) != release_id:
            return {}
        credits = data.get("artists", []) + data.get("extraartists", [])
        return {
            "spellings": [_spelling(row.get("anv"), "discogs", release=release_id)
                          for row in credits if str(row.get("id")) == ident],
            "neighbors": [
                {"source": "discogs", "kind": kind, "id": str(row["id"]),
                 "name": row.get("name"), "role": row.get("role")}
                for kind, rows in (("artist", credits), ("label", data.get("labels", [])))
                for row in rows if row.get("id") and (kind == "label" or str(row["id"]) != ident)
            ],
        }


def wikidata_artist(entity, qid):
    """Extract attributed facts plus links; keep the portrait's Commons file page."""
    ids = {key: [value for value in _claims(entity, prop) if isinstance(value, str)]
           for key, prop in PROPERTIES.items()}
    for key, pattern in (("mbid", MBID), ("discogs", NUMBER), ("viaf", NUMBER)):
        ids[key] = [value for value in ids[key] if pattern.fullmatch(value)]
    ids["qid"] = [qid]
    portraits = _claims(entity, "P18")
    portrait = None
    if portraits and isinstance(portraits[0], str):
        filename = quote(portraits[0].replace(" ", "_"), safe="")
        portrait = {"url": "https://commons.wikimedia.org/wiki/Special:FilePath/" + filename,
                    "source_url": "https://commons.wikimedia.org/wiki/File:" + filename}
    return {
        "ids": ids, "portrait": portrait,
        "titles": {lang: item["title"] for lang in LANGUAGES
                   if (item := entity.get("sitelinks", {}).get(lang + "wiki")) and item.get("title")},
        "spellings": [_spelling(row.get("value"), "wikidata", row.get("language"))
                      for key in ("labels", "aliases") for value in entity.get(key, {}).values()
                      for row in _list(value)],
        "neighbors": [
            {"source": "wikidata", "kind": "artist", "id": value["id"], "role": role}
            for prop, role in (("P527", "has part"), ("P361", "part of"), ("P463", "member of"))
            for value in _claims(entity, prop) if isinstance(value, dict) and QID.fullmatch(value.get("id", ""))
        ],
    }
