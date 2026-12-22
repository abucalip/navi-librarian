"""Resolve owned artist identities from explicit provider evidence and owner decisions."""

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import combinations
import re
from urllib.parse import quote

from discovery.search.multilingual_norm import exact_key
from discovery.search.normalize import normalize_mbid
from integrations.artist_crosswalk import amar_evidence, amar_lookup, marefa_lookup, substantial_arabic_bio

_ID_KINDS = ("mbid", "discogs", "qid", "isni", "viaf")
_BIO_LANGUAGES = frozenset(("ar", "fr", "en"))
_COMPOUND_CREDIT = re.compile(r"[&+×]|\b(?:and|et|with|feat\.?|ft\.?|featuring|meets)\s", re.IGNORECASE)
_VARIOUS_ARTISTS = "89ad4ac3-39f7-470e-963a-56509c546377"


def owned_mbid(artist, identity):
    """An exact-name lookup is a candidate. Tags and owner corrections are anchors."""
    if identity.get("source") == "manual":
        return normalize_mbid(identity.get("mbid"))
    tagged = normalize_mbid(artist.get("mbid"))
    return tagged or (normalize_mbid(identity.get("mbid")) if identity.get("source") == "navidrome" else None)


def edition_mbids(album_rows):
    """Extract only edition IDs that Navidrome attached to owned albums."""
    return sorted({mbid for album in album_rows if (mbid := normalize_mbid(album.get("release_mbid")))})


def candidate_mbid(artist, identity, parts):
    """Find a tagged MBID to verify, including tags not listed by getArtists."""
    mbid = owned_mbid(artist, identity)
    if mbid is None and identity.get("source") != "manual":
        mbid = normalize_mbid(part_data(parts, "tag", artist["name"]).get("mbid"))
    return None if mbid == _VARIOUS_ARTISTS else mbid


def compound_credit(name):
    return bool(_COMPOUND_CREDIT.search(name))


def primary_artist_name(name: str) -> str | None:
    """Return the lead artist name for a compound credit, or None when not compound."""
    parts = _COMPOUND_CREDIT.split(name, maxsplit=1)
    if len(parts) < 2:
        return None
    lead = parts[0].strip(" ,;:/-")
    return lead or None


def root_ids(artist, identity, discogs_id, editions, parts):
    """Require full-credit corroboration when a Navidrome entry names multiple performers."""
    mbid = candidate_mbid(artist, identity, parts)
    manual = identity.get("source") == "manual"
    name = exact_key(artist["name"])
    if mbid and not manual and compound_credit(artist["name"]):
        evidence = part_data(parts, "credit_check", mbid)
        if not any(row["text"] and exact_key(row["text"]) == name for row in evidence.get("spellings", ())):
            mbid = None
    if mbid is None and not manual:
        credited = {
            normalize_mbid(credit["id"])
            for release in editions for credit in part_data(parts, f"release:{release}", release).get("credits", ())
            if credit["name"] and exact_key(credit["name"]) == name
        }
        mbid = only(credited - {None, _VARIOUS_ARTISTS})
    return {"mbid": mbid, "discogs": discogs_id}


def part_data(parts, name, basis):
    if basis and (item := parts.get(name)) and item.basis == basis:
        return item.data
    return {}


def combine_ids(*sources):
    ids = defaultdict(set)
    for source in sources:
        for kind, values in source.items():
            ids[kind].update(values)
    ids["isni"] = {value.replace(" ", "").replace("-", "").upper() for value in ids["isni"]}
    return ids


def lookup_basis(roots, musicbrainz):
    """Return the verified search anchors and a stable key for their crosswalk result."""
    discogs = roots["discogs"] or only(musicbrainz.get("ids", {}).get("discogs", ()))
    return "|".join(value or "" for value in (roots["mbid"], discogs)), discogs


def only(values):
    unique = set(values)
    return next(iter(unique)) if len(unique) == 1 else None


def wikidata_qid(roots, mb, matches):
    """Conflicting candidates remain a veto. Only a single QID can lend metadata."""
    ids = set(mb.get("ids", {}).get("qid", ())) | set(matches.get("qid", ()))
    return (only(ids) if any(roots.values()) else None), sorted(ids)


def _edition_part(part, mbid):
    """Credit and neighbor data belongs to this artist only after the edition verifies it."""
    if not mbid or not any(row["id"] == mbid for row in part.get("credits", ())):
        return {}
    return {
        **part,
        "spellings": [{"text": row["name"], "source": "musicbrainz", "lang": "",
                       "credited_release_id": part["release_id"]}
                      for row in part["credits"] if row["id"] == mbid],
        "neighbors": [row for row in part.get("neighbors", ()) if row["id"] != mbid],
    }


def artist_evidence(artist, identity, discogs_id, editions, parts):
    """Project still-applicable cache parts and their provenance for an owned artist."""
    roots = root_ids(artist, identity, discogs_id, editions, parts)
    mb = part_data(parts, "musicbrainz", roots["mbid"])
    basis, discogs = lookup_basis(roots, mb)
    matched = part_data(parts, "qid", basis)
    qid, candidates = wikidata_qid(roots, mb, matched)
    wd = part_data(parts, "wikidata", qid)
    direct = {key: [value] for key, value in roots.items() if value}
    ids = combine_ids(direct, mb.get("ids", {}), {"qid": candidates}, wd.get("ids", {}))
    confirmed_mbid = roots["mbid"] or only(ids["mbid"])
    confirmed_discogs = only(ids["discogs"]) or discogs
    if not roots["mbid"]:
        reverse = part_data(parts, "reverse_musicbrainz", confirmed_mbid)
        ids = combine_ids(ids, reverse.get("ids", {}))
        mb = reverse
    viaf = part_data(parts, "viaf", only(ids["viaf"]))
    ids = combine_ids(ids, viaf.get("ids", {}))
    details = [mb, wd, viaf, part_data(parts, "discogs", confirmed_discogs)]
    for release in editions:
        edition = _edition_part(part_data(parts, f"release:{release}", release), confirmed_mbid)
        if not edition:
            continue
        details.append(edition)
        for discogs_release in edition.get("discogs_releases", ()):
            details.append(part_data(parts, f"discogs_release:{discogs_release}", confirmed_discogs))
    biographies = {
        lang: item.data for name, item in parts.items()
        if name.startswith("bio:")
        and (lang := name.removeprefix("bio:")) in _BIO_LANGUAGES
        and item.basis == qid and item.data
    }
    wikipedia_ar = biographies.get("ar", {}).get("bio", "")
    apple_spellings = []
    confirmed_apple = only(ids["apple"])
    if confirmed_apple:
        for name, item in parts.items():
            if not name.startswith("apple_bio:") or item.basis != confirmed_apple or not item.data:
                continue
            lang = name.removeprefix("apple_bio:")
            if lang not in _BIO_LANGUAGES:
                continue
            if item.data.get("bio"):
                biographies[lang] = {**item.data, "source": item.data.get("source") or "apple_music"}
            if item.data.get("name"):
                apple_spellings.append({
                    "text": item.data["name"], "source": "apple_music", "lang": lang, "credited_release_id": "",
                })
    portrait = wd.get("portrait")
    if portrait and part_data(parts, "portrait", portrait["source_url"]).get("cached"):
        portrait = {
            **portrait,
            "remote_url": portrait["url"],
            "url": f"/api/library/artists/{quote(artist['id'], safe='')}/portrait",
        }
    spellings = [row for detail in details for row in detail.get("spellings", ()) if row["text"]] + apple_spellings
    amar = part_data(parts, "amar", amar_lookup(artist, spellings)[1]) if "amar" in parts else {}
    amar_spellings, amar_bio, amar_era = amar_evidence(amar)
    era = dict(mb.get("era", {}))
    for key, year in amar_era.items():
        if not era.get(key):
            era[key] = year
    if amar_bio:
        biographies["ar"] = amar_bio
    context_links = {
        provider: item.data["url"]
        for name, item in parts.items()
        if name.startswith("context_link:")
        and (provider := name.removeprefix("context_link:"))
        and provider != "amar"
        and isinstance(item.data, dict)
        and item.data.get("url")
    }
    if amar.get("url"):
        context_links["amar"] = amar["url"]
    if "marefa" in parts and not compound_credit(artist["name"]):
        marefa = part_data(parts, "marefa", marefa_lookup(artist, spellings)[1])
        if marefa.get("catalog_url"):
            context_links["marefa_catalog"] = marefa["catalog_url"]
        if not substantial_arabic_bio(wikipedia_ar) and marefa.get("bio") and not amar_bio:
            biographies["ar"] = marefa
        if not portrait and marefa.get("thumbnail"):
            portrait = {"url": marefa["thumbnail"], "source_url": marefa["url"]}
    arabic_context = {}
    if not compound_credit(artist["name"]) and ("arab_music_mag" in parts or "elcinema" in parts):
        _, editorial_basis = amar_lookup(artist, spellings)
        magazine = part_data(parts, "arab_music_mag", editorial_basis)
        if magazine.get("articles"):
            arabic_context["arab_music_mag"] = magazine["articles"]
        cinema = part_data(parts, "elcinema", editorial_basis)
        if url := cinema.get("url"):
            context_links["elcinema"] = url
            cinema_details = part_data(parts, "elcinema_details", url)
            if cinema_details.get("works"):
                arabic_context["elcinema"] = cinema_details["works"]
            if cinema_details.get("bio") and not substantial_arabic_bio(biographies.get("ar", {}).get("bio", "")):
                biographies["ar"] = {"bio": cinema_details["bio"], "url": url, "source": "elcinema"}
    return {
        "arabic_context": arabic_context,
        "amar_posts": amar.get("posts", []), "amar_era": amar_era,
        "ids": {key: sorted(values) for key, values in ids.items() if values},
        "mbid": confirmed_mbid, "type": mb.get("type"), "era": era,
        "spellings": spellings + amar_spellings,
        "neighbors": [row for detail in details for row in detail.get("neighbors", ())],
        "portrait": portrait, "biographies": biographies, "context_links": context_links,
    }


def _year(era, key):
    value = str(era.get(key) or "").split("-", 1)[0]
    return int(value) if value.isdecimal() else None


def _related(left, right):
    other = right["ids"]
    kinds = {"musicbrainz": "mbid", "wikidata": "qid", "discogs": "discogs"}
    return any(row["id"] in other.get(kinds[row["source"]], ())
               for row in left["neighbors"] if row["kind"] == "artist"
               and row.get("role") not in ("release credit", "instrument", "vocal"))


def _conflict(left, right):
    for kind in ("qid", "isni", "viaf"):
        a, b = set(left["ids"].get(kind, ())), set(right["ids"].get(kind, ()))
        if len(a) > 1 or len(b) > 1 or (a and b and a.isdisjoint(b)):
            return True
    if left["type"] and right["type"] and left["type"] != right["type"]:
        return True
    if _related(left, right) or _related(right, left):
        return True
    pairs = ((left["era"], right["era"]), (right["era"], left["era"]))
    for earlier, later in pairs:
        end, begin = _year(earlier, "end"), _year(later, "begin")
        if end is not None and begin is not None and end < begin:
            return True
    return False


@dataclass(frozen=True)
class ArtistIdentities:
    """Canonical links, backed by original Navidrome entries for reversible rendering."""

    canonical: dict[str, str] = field(default_factory=dict)
    groups: dict[str, tuple[str, ...]] = field(default_factory=dict)
    evidence: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def resolve(cls, evidence, decisions):
        """Join verified IDs only. Check vetoes across entire components before union."""
        canonical = {artist_id: artist_id for artist_id in evidence}
        groups = {artist_id: {artist_id} for artist_id in evidence}
        blocked = {frozenset((left, right)) for left, right, action, _ in decisions if action == "different"}
        preferred_ids = set()

        def merge(left, right, preferred=None):
            first, second = canonical[left], canonical[right]
            if first == second:
                return
            for a in groups[first]:
                for b in groups[second]:
                    if frozenset((a, b)) in blocked:
                        return
                    if preferred is None and _conflict(evidence[a], evidence[b]):
                        return
            winner = canonical[preferred] if preferred else min(
                (first, second), key=lambda ident: (ident not in preferred_ids, ident),
            )
            loser = second if winner == first else first
            groups[winner].update(groups.pop(loser))
            for ident in groups[winner]:
                canonical[ident] = winner
            if preferred:
                preferred_ids.add(winner)

        for left, right, action, preferred in decisions:
            if action == "same" and left in canonical and right in canonical:
                merge(left, right, preferred)
        tokens = defaultdict(list)
        for artist_id, item in sorted(evidence.items()):
            for kind in _ID_KINDS:
                if value := only(item["ids"].get(kind, ())):
                    tokens[kind, value].append(artist_id)
        for token in sorted(tokens):
            for left, right in combinations(tokens[token], 2):
                merge(left, right)
        return cls(canonical, {key: tuple(sorted(value)) for key, value in groups.items()}, evidence)


def aggregate_artist(entry, members, originals, by_artist, genres):
    """Project unified counts and a canonical route while retaining original credits."""
    if len(members) < 2:
        return entry
    albums = {album["id"]: album for ident in members for album in by_artist.get(ident, ())}
    return {
        **entry, "album_count": len(albums), "genre": genres(albums.values()) or entry["genre"],
        "plays": sum(originals[ident]["plays"] for ident in members),
        "added": max((originals[ident]["added"] or "" for ident in members), default="") or None,
    }


def page_identity(graph, canonical_id, originals):
    """Combine cache-only details across the canonical artist's Navidrome IDs."""
    members = graph.groups.get(canonical_id, ())
    if not members:
        return {}
    ordered = (canonical_id, *(ident for ident in members if ident != canonical_id))
    spellings, neighbors, biographies, context_links, portrait = {}, {}, {}, {}, None
    amar_posts, amar_era, arabic_context = {}, {}, {}
    for ident in ordered:
        item = graph.evidence[ident]
        local = {"text": originals[ident]["name"], "source": "navidrome", "lang": "", "credited_release_id": ""}
        for row in [local, *item["spellings"]]:
            spellings.setdefault((row["text"], row["source"], row["lang"], row["credited_release_id"]), row)
        for row in item["neighbors"]:
            neighbors.setdefault((row["source"], row["kind"], row["id"], row.get("role")), row)
        for lang, value in item["biographies"].items():
            biographies.setdefault(lang, value)
        for provider, url in item.get("context_links", {}).items():
            context_links.setdefault(provider, url)
        amar_era = amar_era or item.get("amar_era", {})
        for post in item.get("amar_posts", ()):
            amar_posts.setdefault(post["url"], post)
        for provider, entries in item.get("arabic_context", {}).items():
            links = arabic_context.setdefault(provider, {})
            for entry in entries:
                links.setdefault(entry["url"], entry)
        portrait = portrait or item["portrait"]
    return {
        "arabic_context": {provider: list(links.values()) for provider, links in arabic_context.items()},
        "canonical_id": canonical_id, "navidrome_ids": list(members),
        "library_entries": [{"id": ident, "name": originals[ident]["name"]} for ident in ordered],
        "credited_spellings": list(spellings.values()), "biographies": biographies,
        "context_links": context_links, "amar_posts": list(amar_posts.values()), "amar_era": amar_era,
        "portrait": portrait, "neighbors": list(neighbors.values()),
        "provider_ids": {kind: sorted(values) for kind, values in
                         combine_ids(*(graph.evidence[ident]["ids"] for ident in ordered)).items() if values},
    }
