"""Refresh scoped artist evidence in bounded, paced worker batches."""

from collections import defaultdict
from contextlib import closing
import logging
import os
import time

import httpx

from app import worker_schedule
from app.services import worker_status
from discovery.library_resync import SETTLE_SECONDS
from app.services.album_review_sources import SOURCE_FAILURE_TTL
from app.services.similar_precompute import snapshot_lists
from discovery import store as discovery_store
from discovery.context_links import CONTEXT_LINK_SPECS, eligible_context_providers
from discovery.identity import load_identities
from discovery.recommendations import is_various_artists
from discovery.search.artist_identity import (
    ArtistIdentities, artist_evidence, candidate_mbid, compound_credit, edition_mbids, lookup_basis, only, part_data, root_ids, wikidata_qid,
)
from integrations.arab_music_mag import ArabMusicMagazineClient
from integrations.elcinema import ElCinemaClient
from integrations.amar import AmarFoundationClient
from integrations.arabic_mediawiki import MarefaClient
from integrations.apple_storefront import APPLE_BIO_LANGUAGES, AppleStorefrontClient
from integrations.artist_crosswalk import (
    LANGUAGES, ArtistCrosswalk, amar_lookup, marefa_lookup, wikidata_artist,
)
from integrations.context_links import CONTEXT_LINK_PROVIDERS, ContextLinkResolver, candidate_slugs
from intelligence.store import open_writer
from intelligence.store.artist_crosswalk import (
    CachePart, finish_refresh, pending_refresh, read_anchors, read_decisions, read_parts, write_part, write_portrait,
)
from settings.service import discogs_token_and_source, navidrome_generation

_LOG = logging.getLogger(__name__)
_REFRESH = 180 * 86400
_RETRY = 6 * 3600
_BATCH = 12
_REQUEST_LIMIT = 64
_INTERVAL = 300


class _BatchEnded(Exception):
    """The batch spent its allowance or received a shutdown signal."""


class _Run:
    def __init__(self, db, generation, stop, now):
        self.db, self.generation, self.stop, self.now = db, generation, stop, now
        self.parts = read_parts(db, generation)
        self.requests = 0
        self.refused = 0      # link checks a site answered with neither a page nor "not found"
        self.finished = 0     # artists completed in this batch
        self.fetched = {}

    def take_request(self):
        if self.requests >= _REQUEST_LIMIT or self.stop.is_set():
            raise _BatchEnded
        self.requests += 1

    def fetch(self, ident, part, basis, fetch):
        if not basis or not self.due(ident, part, basis):
            return
        if part == "tag":
            self.save(ident, part, basis, fetch())
            return
        key = part, basis
        if key not in self.fetched:
            self.fetched[key] = fetch()
        self.save(ident, part, basis, self.fetched[key])

    def due(self, ident, part, basis):
        current = self.parts[ident].get(part)
        return current is None or current.basis != basis or current.retry_at <= self.now

    def save(self, ident, part, basis, data):
        old = self.parts[ident].get(part)
        if data is None:
            previous = old if old and old.basis == basis else CachePart(basis, {}, 0, 0)
            retry = SOURCE_FAILURE_TTL if part == "arab_music_mag" else _RETRY
            item = CachePart(basis, previous.data, previous.refreshed_at, self.now + retry)
        else:
            item = CachePart(basis, data, self.now, self.now + _REFRESH)
        write_part(self.db, self.generation, ident, part, item)
        self.parts[ident][part] = item

    def attended(self, ident):
        self.save(ident, "scan", "artist", {})


def _albums_by_artist(artists, albums):
    active = {artist["id"] for artist in artists}
    by_artist = defaultdict(list)
    for album in albums:
        if album.get("artist_id") in active:
            by_artist[album["artist_id"]].append(album)
    return by_artist


def _scope(artists, by_artist, parts):
    active = {artist["id"] for artist in artists}
    editions = {ident: edition_mbids(by_artist[ident]) for ident in active}
    keep = {}
    for ident in active:
        current = parts[ident]
        releases = {f"release:{release}" for release in editions[ident]}
        linked_editions = {f"discogs_release:{linked}" for release in releases if release in current
                           for linked in current[release].data.get("discogs_releases", ())}
        keep[ident] = releases | linked_editions | {
            "scan", "tag", "credit_check", "musicbrainz", "reverse_musicbrainz", "qid", "wikidata", "viaf", "discogs",
            "portrait", "amar", "marefa", "arab_music_mag", "elcinema", "elcinema_details",
            *(f"bio:{lang}" for lang in LANGUAGES),
            *(f"apple_bio:{lang}" for lang in APPLE_BIO_LANGUAGES),
            *(f"context_link:{provider}" for provider in CONTEXT_LINK_SPECS),
        }
    return editions, keep


def _tag(librarian, ident):
    try:
        value = librarian.api_call("getArtist", id=ident).get("artist", {}).get("musicBrainzId")
    except Exception:
        return None
    return {"mbid": value}


def _prepare(run, client, librarian, artist, identity, anchor, editions):
    ident = artist["id"]
    if not artist.get("mbid") and identity.get("source") not in ("manual", "navidrome"):
        run.fetch(ident, "tag", artist["name"], lambda: _tag(librarian, ident))
    # Read the tagged editions even when the artist is already identified, for credited names.
    for release in editions:
        def read_release(release=release):
            result = client.release(release)
            return None if result is None else {**result, "release_id": release}

        run.fetch(ident, f"release:{release}", release, read_release)
    candidate = candidate_mbid(artist, identity, run.parts[ident])
    if candidate and compound_credit(artist["name"]):
        run.fetch(ident, "credit_check", candidate, lambda: client.musicbrainz(candidate))
    roots = root_ids(artist, identity, anchor, editions, run.parts[ident])
    mbid = roots["mbid"]
    if mbid and mbid == candidate and part_data(run.parts[ident], "credit_check", candidate):
        cached = run.parts[ident]["credit_check"]
        if run.due(ident, "musicbrainz", mbid):
            run.save(ident, "musicbrainz", mbid, cached.data)
    else:
        run.fetch(ident, "musicbrainz", mbid, lambda: client.musicbrainz(mbid))
    mb = part_data(run.parts[ident], "musicbrainz", mbid)
    basis, discogs = lookup_basis(roots, mb)
    return ident, roots, mb, basis, discogs


def _match_qids(run, client, candidates):
    pending = [item for item in candidates if any(item[1].values()) and run.due(item[0], "qid", item[3])]
    matches = client.qids((roots["mbid"] for _, roots, _, _, _ in pending if roots["mbid"]),
                          (discogs for _, _, _, _, discogs in pending if discogs))
    for ident, roots, _, basis, discogs in pending:
        keys = [(kind, value) for kind, value in (("mbid", roots["mbid"]), ("discogs", discogs)) if value]
        found = ({"qid": sorted({qid for key in keys for qid in matches[key]})}
                 if all(key in matches for key in keys) else None)
        run.save(ident, "qid", basis, found)

    qids = {}
    for ident, roots, mb, basis, _ in candidates:
        qids[ident], _ = wikidata_qid(roots, mb, part_data(run.parts[ident], "qid", basis))
    entities = client.entities(qid for ident, qid in qids.items() if qid and run.due(ident, "wikidata", qid))
    for ident, qid in qids.items():
        entity = entities.get(qid)
        if qid and run.due(ident, "wikidata", qid):
            run.save(ident, "wikidata", qid, wikidata_artist(entity, qid) if entity else None)
    return qids


def _enrich(run, client, artist, identity, anchor, editions, qid, apple_client=None, context_resolver=None, amar_client=None,
            marefa_client=None, arabic_clients=()):
    ident = artist["id"]
    parts = run.parts[ident]
    evidence = artist_evidence(artist, identity, anchor, editions, parts)
    ids = evidence["ids"]
    viaf = only(ids.get("viaf", ()))
    discogs = only(ids.get("discogs", ()))
    if not root_ids(artist, identity, anchor, editions, parts)["mbid"]:
        mbid = only(ids.get("mbid", ()))
        run.fetch(ident, "reverse_musicbrainz", mbid, lambda: client.musicbrainz(mbid))
    run.fetch(ident, "viaf", viaf, lambda: client.viaf(viaf))
    if client.token:
        run.fetch(ident, "discogs", discogs, lambda: client.discogs(discogs))
        for release in editions:
            data = part_data(parts, f"release:{release}", release)
            if any(row["id"] == evidence["mbid"] for row in data.get("credits", ())):
                for linked in data.get("discogs_releases", ()):
                    run.fetch(ident, f"discogs_release:{linked}", discogs, lambda: client.discogs(discogs, linked))
    portrait = evidence["portrait"]
    if portrait and run.due(ident, "portrait", portrait["source_url"]):
        _refresh_portrait(run, client, ident, portrait)
    for lang, title in part_data(parts, "wikidata", qid).get("titles", {}).items():
        run.fetch(ident, f"bio:{lang}", qid, lambda lang=lang, title=title: client.biography(lang, title, qid))
    apple_id = only(ids.get("apple", ()))
    if apple_client is not None and apple_id:
        for lang in APPLE_BIO_LANGUAGES:
            run.fetch(ident, f"apple_bio:{lang}", apple_id, lambda lang=lang: apple_client.biography(apple_id, lang))
    evidence = artist_evidence(artist, identity, anchor, editions, parts)
    _refresh_marefa(run, artist, evidence, marefa_client)
    _refresh_context(run, artist, evidence, amar_client, context_resolver, arabic_clients)


def _refresh_marefa(run, artist, evidence, client):
    if client is not None and not compound_credit(artist["name"]):
        names, basis = marefa_lookup(artist, evidence["spellings"])
        run.fetch(artist["id"], "marefa", basis, lambda: client.artist(names))


def _refresh_context(run, artist, evidence, amar_client, context_resolver, arabic_clients=()):
    providers = eligible_context_providers(
        artist_name=artist["name"],
        genre=artist.get("genre"),
        spellings=evidence["spellings"],
        biographies=evidence["biographies"],
        artist_type=evidence["type"],
    )
    ident = artist["id"]
    if not compound_credit(artist["name"]) and "amar" in providers:
        names, basis = amar_lookup(artist, evidence["spellings"])
        if amar_client is not None:
            run.fetch(ident, "amar", basis, lambda: amar_client.artist(names))
        for provider, client in arabic_clients:
            if provider not in providers:
                continue
            run.fetch(ident, provider, basis, lambda client=client: client.artist(names))
            if provider == "elcinema" and (url := part_data(run.parts[ident], provider, basis).get("url")):
                run.fetch(ident, "elcinema_details", url, lambda client=client, url=url: client.details(url))
    if context_resolver is None:
        return
    slugs = candidate_slugs(artist["name"], evidence["spellings"])
    if not slugs:
        return
    slug_basis = "|".join(slugs)
    for provider in providers:
        if provider in CONTEXT_LINK_PROVIDERS:
            run.fetch(
                ident, f"context_link:{provider}", slug_basis,
                lambda provider=provider: context_resolver.resolve(provider, slugs, artist_type=evidence["type"]),
            )


def _refresh_portrait(run, client, ident, portrait):
    basis = portrait["source_url"]
    result = client.portrait(portrait["url"])
    if result is not None:
        media_type, image = result
        write_portrait(run.db, run.generation, ident, basis, media_type, image)
    run.save(ident, "portrait", basis, {"cached": True} if result else None)


def refresh_once(librarian, path, stop, *, now=time.time):
    """Run one bounded batch. Older/unvisited artists go first across worker restarts."""
    generation = navidrome_generation(librarian._discovery_settings_read)
    try:
        with closing(open_writer(path)) as db:
            pending = pending_refresh(db, generation)
            if pending is not None and now() < pending + SETTLE_SECONDS:
                return worker_schedule.NOT_READY
            artists, albums = snapshot_lists(librarian, generation, force=pending is not None)
            active = [artist for artist in artists if artist.get("id") and artist.get("name")
                      and not is_various_artists(artist["name"])]
            run = _Run(db, generation, stop, now())
            anchors = read_anchors(db, generation)
            by_artist = _albums_by_artist(active, albums)
            editions, _ = _scope(active, by_artist, run.parts)
            identities = load_identities(
                lambda prefix: discovery_store.read_prefix(librarian.DISCOVERY_DB, prefix), generation,
            )
            selected = sorted(active, key=lambda artist: (
                run.parts[artist["id"]].get("scan", CachePart("", {}, 0, 0)).refreshed_at, artist["id"],
            ))[:_BATCH]
            args = [({**a, "genre": " ".join(filter(None, (
                a.get("genre"), a.get("region"), *(album.get("genre") for album in by_artist[a["id"]]),
            )))}, identities.get(f"artist:{a['id']}", {}), anchors.get(a["id"]), editions[a["id"]])
                    for a in selected]
            _refresh_batch(librarian, run, args)
            _, keep = _scope(active, by_artist, run.parts)
            if not stop.is_set() and generation == navidrome_generation(librarian._discovery_settings_read):
                evidence = {a["id"]: artist_evidence(
                    a, identities.get(f"artist:{a['id']}", {}), anchors.get(a["id"]), editions[a["id"]],
                    run.parts[a["id"]],
                ) for a in active}
                links = ArtistIdentities.resolve(evidence, read_decisions(db, generation)).canonical
                finish_refresh(db, generation, pending, links, keep)
            _report(run)
    except Exception as exc:
        _LOG.warning("Artist crosswalk refresh failed (%s)", type(exc).__name__)
        return worker_schedule.NOT_READY
    return None


def _report(run):
    detail = f"Checked {worker_status.count(run.finished, 'artist')}."
    if run.refused:
        detail += f" {worker_status.count(run.refused, 'reference link check')} failed."
    worker_status.outcome("partial" if run.refused else "done", detail)


def _refresh_batch(librarian, run, args):
    token = discogs_token_and_source(librarian._discovery_settings_read, os.environ)[0]
    with httpx.Client() as http:
        bounded = _BoundedClient(run, http)
        client = ArtistCrosswalk(bounded, token)
        apple_client = AppleStorefrontClient(bounded)
        amar_client = AmarFoundationClient(bounded)
        marefa_client = MarefaClient(bounded)
        context_resolver = ContextLinkResolver(bounded)
        arabic_clients = (("arab_music_mag", ArabMusicMagazineClient(bounded)), ("elcinema", ElCinemaClient(bounded)))
        try:
            worker_status.progress(step="Identifying artists", done=0, total=len(args))
            candidates = [_prepare(run, client, librarian, *item) for item in args]
            qids = _match_qids(run, client, candidates)
            for item in args:
                ident = item[0]["id"]
                worker_status.progress(step="Checking sources", item=item[0]["name"], done=run.finished)
                _enrich(
                    run, client, *item, qids[ident],
                    apple_client=apple_client,
                    context_resolver=context_resolver,
                    amar_client=amar_client,
                    marefa_client=marefa_client,
                    arabic_clients=arabic_clients,
                )
                run.attended(ident)
                run.finished += 1
        except _BatchEnded:
            # Completed requests have already been committed. The unfinished artist resumes next time.
            pass


class _BoundedClient:
    def __init__(self, run, client):
        self.run, self.client = run, client

    def get(self, *args, **kwargs):
        self.run.take_request()
        return self.client.get(*args, **kwargs)

    def head(self, *args, **kwargs):
        self.run.take_request()
        try:
            response = self.client.head(*args, **kwargs)
        except httpx.HTTPError:
            self.run.refused += 1
            raise
        self.run.refused += response.status_code not in (200, 404, 410)
        return response

    def stream(self, *args, **kwargs):
        self.run.take_request()
        return self.client.stream(*args, **kwargs)


def entry(librarian, path, stop):
    """Wake promptly after an import as well as on the regular refresh interval."""
    interval = worker_schedule.interval(_INTERVAL)

    def due(now, last_run):
        generation = navidrome_generation(librarian._discovery_settings_read)
        with closing(open_writer(path)) as db:
            pending = pending_refresh(db, generation)
        if pending is not None:
            return now >= pending + SETTLE_SECONDS
        return interval(now, last_run)

    return worker_schedule.Entry("artist_crosswalk", due, lambda: refresh_once(librarian, path, stop),
                                 retry_seconds=_INTERVAL, every_seconds=_INTERVAL)
