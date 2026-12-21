"""Pure helpers that pick an album's own page on each music service from search results.

A page is returned only when the service's artist and album names both match the request
exactly (ignoring case, accents of punctuation and edition suffixes). Anything less would send
the reader to the wrong record, so the caller keeps its search link instead.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.services.deezer_album_matching import exact_album_matches, normalize_catalog_name
from app.services.fallback_artwork import strip_edition_tags
from discovery.search.multilingual_norm import lookup_keys
from discovery.search.normalize import normalize_key


def matches(artist, album, name, title, lookup=None):
    """Require both titles and either the same artist or a unique owned crosswalk alias."""
    def key(value):
        return normalize_catalog_name(lookup_keys(str(value or "")).norm_key)

    if not key(album) or key(strip_edition_tags(album)) != key(strip_edition_tags(str(title or ""))):
        return False
    if not key(name) or key(name) in {"variousartists", "various"}:
        return False
    if key(name) == key(artist):
        return True
    if not lookup:
        return False
    ids = lookup.aliases.get(lookup_keys(artist).norm_key, ())
    return len(ids) == 1 and ids == lookup.aliases.get(lookup_keys(name).norm_key)


def discogs_url(release_id):
    """Build the public release link locally, never from an API resource URL."""
    return f"https://www.discogs.com/release/{release_id}" if str(release_id).isdigit() and int(release_id) else None


def apple_collection(results, artist, album, lookup=None, count=None):
    """Use the known track count and original title to break edition ties, never an artist collision."""
    candidates = [r for r in results if matches(artist, album, r.get("artistName"), r.get("collectionName"), lookup)]
    if not candidates:
        return {}
    if len({r.get("artistId") for r in candidates}) > 1:
        return None

    def rank(item):
        title = str(item["collectionName"]).casefold().removesuffix(" - ep").removesuffix(" - single")
        return bool(count and item.get("trackCount") != count), normalize_catalog_name(title) != normalize_catalog_name(album)

    return min(candidates, key=rank)


def apple_page(item):
    url = item.get("collectionViewUrl") if item else None
    if str(url).startswith("https://music.apple.com/"):
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return None


def apple_music_url(results: list[dict[str, Any]], artist: str, album: str) -> str | None:
    """The Apple Music page of an exactly matching iTunes Search collection, without tracking parameters."""
    return apple_page(apple_collection(results, artist, album))


def deezer_url(albums: list[dict[str, Any]], artist: str, album: str) -> str | None:
    matches = exact_album_matches(albums, artist, album)
    album_id = matches[0].get("id") if matches else None
    return f"https://www.deezer.com/album/{album_id}" if album_id else None


def _credit_matches(name, part):
    """Discogs marks alternate names with *. Allow an omitted middle name only on those aliases."""
    key = normalize_key(name)
    if not key:
        return False
    artist = part.get("artist") or {}
    if key in (normalize_key(part.get("name")), normalize_key(artist.get("name"))):
        return True
    for alias in artist.get("aliases") or []:
        candidate = normalize_key(alias.get("name"))
        if candidate == key:
            return True
        words = candidate.split()
        if name.rstrip().endswith("*") and len(words) > 2 and key == f"{words[0]} {words[-1]}":
            return True
    return False


def musicbrainz_group(groups, artist, album, *, normalize=normalize_key):
    """Prefer the full credit, otherwise require a unique title and ordered credit match."""
    artist_key, album_key = normalize(artist), normalize(album)
    if not artist_key or not album_key:
        return None
    names = artist.split(",")
    matches_by_id = {}
    for group in groups:
        if not group.get("id") or normalize(group.get("title")) != album_key:
            continue
        parts = [part for part in group.get("artist-credit") or [] if isinstance(part, dict)]
        credit = "".join(str(p.get("name") or "") + str(p.get("joinphrase") or "") for p in parts)
        if normalize(credit) == artist_key:
            return group
        if len(names) == len(parts) > 1 and all(_credit_matches(n, p) for n, p in zip(names, parts)):
            matches_by_id[group["id"]] = group
    return next(iter(matches_by_id.values())) if len(matches_by_id) == 1 else None


def musicbrainz_group_id(groups: list[dict[str, Any]], artist: str, album: str) -> str | None:
    """The release-group ID for the album link."""
    group = musicbrainz_group(groups, artist, album, normalize=normalize_catalog_name)
    return str(group["id"]) if group else None
