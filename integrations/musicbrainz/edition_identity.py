"""Paced MusicBrainz, AcoustID and Cover Art Archive reads for owned editions."""

import math

import httpx

from discovery.edition_identity import Edition, Track, barcode_key, catalog_label, duration_matches, isrc_key
from discovery.search.normalize import normalize_mbid
from integrations.provider_gate import Lane, musicbrainz_lane, shared_gate

_MB = "https://musicbrainz.org"
_CAA = "https://coverartarchive.org"
_HEADERS = {"User-Agent": "Discair/1.0 (https://github.com/abucalip/navi-librarian)"}
RELEASE_INCLUDES = ("recordings+artist-credits+labels+release-groups+isrcs+"
          "recording-level-rels+work-rels+work-level-rels+artist-rels")
SEARCH_LIMIT = 5
_WORK_ROLES = {"composer", "lyricist", "poet"}


def credit(rows):
    return ("".join((row.get("name") or row.get("artist", {}).get("name") or "")
                    + (row.get("joinphrase") or "") for row in rows),
            tuple(mbid for row in rows if (mbid := normalize_mbid(row.get("artist", {}).get("id")))))


def _positive(value):
    return value if type(value) is int and value > 0 else 0


def _track(disc, row):
    recording = row.get("recording") or {}
    artist, ids = credit(recording.get("artist-credit") or row.get("artist-credit") or [])
    track_length, recording_length = _positive(row.get("length")), _positive(recording.get("length"))
    recording_id = normalize_mbid(recording.get("id"))
    if track_length and recording_length and not duration_matches(track_length, recording_length):
        recording_id = None
    return Track(
        _positive(disc), _positive(row.get("position")), row.get("title") or recording.get("title"),
        track_length or recording_length, recording_id, ids, artist,
        frozenset(filter(None, map(isrc_key, recording.get("isrcs") or []))),
    )


def release_edition(row):
    artist, ids = credit(row.get("artist-credit") or [])
    labels = (catalog_label(item.get("catalog-number"), (item.get("label") or {}).get("name"))
              for item in row.get("label-info") or [])
    return Edition(
        row.get("title"), artist,
        tuple(_track(medium.get("position"), track)
              for medium in row.get("media") or [] for track in medium.get("tracks") or []),
        ids, barcode_key(row.get("barcode")), frozenset(pair for pair in labels if all(pair)),
        normalize_mbid(row.get("id")),
    )


def _is_instrumental(rel):
    return any(str(attr).lower() == "instrumental" for attr in rel.get("attributes") or ())


def _work(row, mbid, *, instrumental=False):
    return {
        "mbid": mbid, "title": row.get("title"), "iswcs": sorted(set(row.get("iswcs") or [])),
        "source_url": f"{_MB}/work/{mbid}",
        "credits": [
            {"role": rel["type"], "name": rel.get("target-credit") or rel["artist"].get("name"),
             "artist_mbid": normalize_mbid(rel["artist"].get("id"))}
            for rel in row.get("relations") or []
            if rel.get("type") in _WORK_ROLES and rel.get("artist")
        ],
        "instrumental": instrumental,
    }


def recording_works(row):
    """Extract performance-to-work edges, preserving the recording ID as the edge origin."""
    works = {}
    for medium in row.get("media") or []:
        for track in medium.get("tracks") or []:
            recording = track.get("recording") or {}
            ident = normalize_mbid(recording.get("id"))
            if ident:
                works[ident] = [
                    _work(rel["work"], mbid, instrumental=_is_instrumental(rel))
                    for rel in recording.get("relations") or []
                    if rel.get("type") == "performance"
                    and (mbid := normalize_mbid((rel.get("work") or {}).get("id")))
                ]
    return works


def edition_fields(row):
    release = f"{_MB}/release/{row['id']}"
    group = row.get("release-group") or {}
    group_id = normalize_mbid(group.get("id"))
    fields = {
        "title": (row.get("title"), release),
        "edition_date": (row.get("date"), release),
        "barcode": (row.get("barcode"), release),
        "label_catalog_numbers": ([
            {"label": (item.get("label") or {}).get("name"), "catalog_number": item.get("catalog-number")}
            for item in row.get("label-info") or [] if item.get("label") or item.get("catalog-number")
        ], release),
        "formats": (list(dict.fromkeys(m["format"] for m in row.get("media") or [] if m.get("format"))), release),
    }
    if group_id:
        source = f"{_MB}/release-group/{group_id}"
        fields.update(release_group_mbid=(group_id, source), original_release_date=(group.get("first-release-date"), source))
    return {key: {"value": value, "source_url": source} for key, (value, source) in fields.items() if value}


def acoustid_hits(payload):
    hits = {}
    for result in payload.get("results") or []:
        score = result.get("score")
        if type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1:
            continue
        for recording in result.get("recordings") or []:
            ident = normalize_mbid(recording.get("id"))
            if ident:
                hits[ident] = max(score, hits.get(ident, 0))
    return hits


def _quoted(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class IdentityProvider:
    """Return empty data for a known miss and raise OSError for a failed request."""

    def __init__(self, client, key, stop, *, lanes=None):
        self.client, self.key, self.stop = client, key, stop
        self.lanes = lanes if lanes is not None else {
            "mb": musicbrainz_lane(max_wait=3), "acoustid": Lane(shared_gate(), "acoustid", 3),
            "caa": Lane(shared_gate(), "coverartarchive", 3),
        }

    def _request(self, provider, url, *, params=None, data=None):
        lane = self.lanes[provider]
        if self.stop.is_set() or not lane.acquire() or self.stop.is_set():
            raise OSError("Identity provider unavailable")
        try:
            if data is None:
                response = self.client.get(url, params=params, headers=_HEADERS, timeout=5)
            else:
                response = self.client.post(url, data=data, headers=_HEADERS, timeout=5)
            lane.penalize_response(response)
            if response.status_code == 404 and provider != "acoustid":
                return {}
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OSError("Identity provider unavailable") from exc
        if not isinstance(payload, dict) or "error" in payload:
            raise OSError("Invalid identity provider response")
        return payload

    def _search(self, query):
        payload = self._request("mb", f"{_MB}/ws/2/release", params={
            "query": query, "limit": SEARCH_LIMIT, "fmt": "json",
        })
        rows = payload.get("releases") or []
        if len(rows) < payload.get("count", SEARCH_LIMIT + 1):
            return None
        return list(dict.fromkeys(mbid for row in rows if (mbid := normalize_mbid(row.get("id")))))

    def _search_candidates(self, edition):
        query = "release:" + _quoted(edition.title)
        if len(edition.artist_ids) == 1:
            query += f" AND arid:{edition.artist_ids[0]}"
        else:
            query += " AND artist:" + _quoted(edition.artist)
        ids = self._search(query)
        if ids is None:
            # An incomplete result set is never scored. Retry the search with exact identifiers.
            terms = [f"catno:{_quoted(number)}" for number, _ in sorted(edition.catalog_labels)]
            if edition.barcode:
                terms.extend(f"barcode:{edition.barcode[-size:]}" for size in (8, 12, 13, 14)
                             if not edition.barcode[:-size].strip("0"))
            if terms:
                ids = self._search(query + " AND (" + " OR ".join(terms) + ")")
        return ids or []

    def releases(self, edition):
        ids = [edition.mbid] if edition.mbid else self._search_candidates(edition)
        rows = [self._request("mb", f"{_MB}/ws/2/release/{mbid}", params={"inc": RELEASE_INCLUDES, "fmt": "json"})
                for mbid in ids]
        return [row for mbid, row in zip(ids, rows) if normalize_mbid(row.get("id")) == mbid]

    def fingerprint_matches(self, fingerprint, duration_seconds):
        payload = self._request("acoustid", "https://api.acoustid.org/v2/lookup", data={
            "client": self.key, "meta": "recordingids", "duration": duration_seconds, "fingerprint": fingerprint,
        })
        if payload.get("status") != "ok":
            raise OSError("AcoustID lookup failed")
        return acoustid_hits(payload)

    def sleeve(self, mbid):
        url = f"{_CAA}/release/{mbid}"
        payload = self._request("caa", url)
        for row in payload.get("images") or []:
            image_id = str(row.get("id"))
            if row.get("front") and row.get("approved") and image_id.isascii() and image_id.isdecimal():
                return {"value": f"{url}/{image_id}-500.jpg", "source_url": url}
        return None
