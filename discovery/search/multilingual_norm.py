"""Versioned lookup keys for artist names. URL keys and display names stay separate."""

from __future__ import annotations

import logging
import re
import subprocess
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

NORM_VERSION = 1
_ARTICLE = "ال"
_PARTICLES = frozenset("el al ul cheikh sheikh shaykh cheb hadj hajj ustad".split())
_INVISIBLE = re.compile(r"[\u061c\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")
_ETHIOPIC = re.compile(r"[\u1200-\u137f\u1380-\u139f\u2d80-\u2ddf\uab00-\uab2f]")
_ARABIC_FOLD = str.maketrans("أإآٱىیکؤئة", "ااااييكويه", "ـ")
_ETHIOPIC_FOLD = {
    ord(other) + order: ord(first) + order
    for first, *alternates in ("ሀሐኀ", "ሰሠ", "አዐ", "ጸፀ")
    for other in alternates
    for order in range(7)
}
_DIGRAPHS = {"ou": "u", "oo": "u", "kh": "k", "ch": "k", "dj": "j", "ph": "f"}
_SKELETON_FOLD = str.maketrans("gqc", "jkk", "aeiouy")
_DIGRAPH_PATTERN = re.compile("|".join(_DIGRAPHS))
_DOUBLES = re.compile(r"(.)\1+")
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class LookupKeys:
    """The stored v1 keys of a single spelling."""

    norm_key: str
    skeleton_key: str
    script: str
    latin_key: str = ""


def exact_key(text: str) -> str:
    """Fold Unicode compatibility, invisible controls, case and spacing."""
    return " ".join(unicodedata.normalize("NFKC", _INVISIBLE.sub("", text)).casefold().split())


def _unmark(text: str) -> str:
    return "".join(char for char in text if not unicodedata.category(char).startswith("M"))


def _lookup_key(text: str) -> str:
    folded = exact_key(text).translate(_ARABIC_FOLD).translate(_ETHIOPIC_FOLD)
    # Fold Arabic precomposed letters above before decomposition so their marks
    # don't split a word. Keep marks in scripts whose spelling depends on them.
    characters = []
    previous_script = ""
    for char in unicodedata.normalize("NFC", folded):
        name = unicodedata.name(char, "")
        script = name.split(" ", 1)[0]
        if unicodedata.category(char).startswith("M"):
            if script == "ARABIC" or previous_script in ("LATIN", "ARABIC"):
                continue
        else:
            previous_script = script
            if script == "LATIN":
                char = _unmark(unicodedata.normalize("NFD", char))
        characters.append(char)
    # Keep letters, digits and any marks belonging to other scripts. Punctuation
    # (including different apostrophe and hyphen forms) delimits tokens.
    return " ".join("".join(
        char if char.isalnum() or unicodedata.category(char).startswith("M") else " "
        for char in characters
    ).split())


def optional_key(key: str) -> str:
    """Allow whole particles and the Arabic definite article to be omitted."""
    return " ".join(
        word.removeprefix(_ARTICLE) if len(word) > len(_ARTICLE) + 1 else word
        for word in key.split() if word not in _PARTICLES and word != _ARTICLE
    )


def skeleton_key(key: str) -> str:
    """Return a whole-name Latin consonant key only if at least five remain."""
    words = optional_key(key).split()
    if not words or any(not re.fullmatch("[a-z]+", word) for word in words):
        return ""
    tokens = []
    for word in words:
        word = _DIGRAPH_PATTERN.sub(lambda match: _DIGRAPHS[match[0]], word)
        tokens.append(_DOUBLES.sub(r"\1", word.translate(_SKELETON_FOLD)))
    return " ".join(filter(None, tokens)) if sum(map(len, tokens)) >= 5 else ""


def lookup_keys(text: str, latin_key: str = "") -> LookupKeys:
    """Build primary, optional fallback and script metadata for one spelling."""
    key = _lookup_key(text)
    supported = {"ARABIC": "Arab", "ETHIOPIC": "Ethi", "LATIN": "Latn"}
    scripts = {
        supported[script] for char in key if char.isalpha()
        if (script := unicodedata.name(char, "").split(" ", 1)[0]) in supported
    }
    script = next(iter(scripts)) if len(scripts) == 1 else "Zmix" if scripts else "Zyyy"
    return LookupKeys(key, skeleton_key(latin_key or key), script, latin_key)


def index_keys(names: Iterable[str]) -> dict[str, LookupKeys]:
    """Build keys in a batch. ICU runs only during index builds and reindexing."""
    keys = {name: lookup_keys(name) for name in dict.fromkeys(names)}
    ethiopic = [name for name, key in keys.items() if _ETHIOPIC.search(key.norm_key)]
    if not ethiopic:
        return keys

    try:
        result = subprocess.run(
            ["uconv", "-f", "UTF-8", "-t", "UTF-8", "-x", "Ethiopic-Latin"],
            input="\n".join(keys[name].norm_key for name in ethiopic) + "\n",
            encoding="utf-8", capture_output=True, check=True, timeout=10,
        ).stdout.split("\n")[:-1]
    except (OSError, subprocess.SubprocessError):
        _LOG.warning("ICU transliteration unavailable while building the owned artist index")
        return keys
    if len(result) == len(ethiopic):
        for name, transliteration in zip(ethiopic, result, strict=True):
            previous = keys[name]
            latin = _lookup_key(transliteration.replace("ǝ", "e"))
            if latin and not _ETHIOPIC.search(latin):
                keys[name] = LookupKeys(previous.norm_key, skeleton_key(latin), previous.script, latin)
    return keys
