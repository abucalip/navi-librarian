"""Build and query the offline artist spelling index."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from discovery.search.multilingual_norm import LookupKeys, exact_key, lookup_keys, optional_key


@dataclass(frozen=True)
class ArtistLookup:
    """Lookup keys point to owned artists by Navidrome ID."""

    exact: Mapping[str, frozenset[str]]
    aliases: Mapping[str, frozenset[str]]
    skeletons: Mapping[str, frozenset[str]]

    @classmethod
    def build(
        cls,
        names: Mapping[str, str],
        canonical: Mapping[str, LookupKeys],
        aliases: Iterable[tuple[str, LookupKeys]],
        redirects: Mapping[str, str] | None = None,
    ) -> "ArtistLookup":
        """Publish only keys for artists present in the same owned snapshot."""
        exact: dict[str, set[str]] = {}
        normalized: dict[str, set[str]] = {}
        skeletons: dict[str, set[str]] = {}
        redirects = redirects or {}
        for artist_id, name in names.items():
            target = redirects.get(artist_id, artist_id)
            exact.setdefault(exact_key(name), set()).add(target)
            _add_spelling(normalized, skeletons, target, canonical[name])
        for artist_id, keys in aliases:
            if artist_id in names:
                _add_spelling(normalized, skeletons, redirects.get(artist_id, artist_id), keys)
        return cls(_freeze(exact), _freeze(normalized), _freeze(skeletons))

    def match(self, text: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
        """Return exact, alias and unambiguous whole-name skeleton matches."""
        keys = lookup_keys(text)
        direct = self.aliases.get(keys.norm_key, frozenset())
        optional = self.aliases.get(optional_key(keys.norm_key), frozenset())
        skeleton = self.skeletons.get(keys.skeleton_key, frozenset())
        return (
            self.exact.get(exact_key(text), frozenset()),
            direct | optional,
            skeleton if len(skeleton) == 1 else frozenset(),
        )


def _freeze(index: dict[str, set[str]]) -> dict[str, frozenset[str]]:
    return {key: frozenset(ids) for key, ids in index.items()}


def _add_spelling(
    aliases: dict[str, set[str]], skeletons: dict[str, set[str]], artist_id: str, keys: LookupKeys,
) -> None:
    for key in (keys.norm_key, optional_key(keys.norm_key), keys.latin_key, optional_key(keys.latin_key)):
        if key:
            aliases.setdefault(key, set()).add(artist_id)
    if keys.skeleton_key:
        skeletons.setdefault(keys.skeleton_key, set()).add(artist_id)
