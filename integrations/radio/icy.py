"""Shoutcast/Icecast in-stream metadata (ICY): block parsing and title splitting."""
from __future__ import annotations

import re

_STREAM_TITLE = re.compile(r"StreamTitle='(.*?)'(?:;|$)", re.DOTALL)
SEPARATOR = " - "

# English and French articles kept lowercase when not the first word.
_ARTICLES = frozenset({
    "a", "an", "the",
    "le", "la", "les", "un", "une", "des", "du", "au", "aux",
})
_ELIDED_PREFIXES = frozenset({"l", "d", "n", "s", "j", "c", "m", "t", "qu"})
_LEADING_PUNCT_RE = re.compile(r"^([^\w]*)(.*)$", re.UNICODE)
_ALPHA_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+")


def _title_word(word: str, *, is_first: bool) -> str:
    """Title-case a single whitespace-delimited token, preserving punctuation and articles."""
    if "-" in word:
        parts = word.split("-")
        return "-".join(
            _title_word(part, is_first=(is_first and idx == 0))
            for idx, part in enumerate(parts)
        )

    match = _LEADING_PUNCT_RE.match(word)
    prefix, core = (match.group(1), match.group(2)) if match else ("", word)
    if not core:
        return word

    # Handle elided prefixes like l'Amour / d'Argent vs contractions like Don't / It's.
    for sep in ("'", "\u2019"):
        if sep in core:
            head, tail = core.split(sep, 1)
            if head.lower() in _ELIDED_PREFIXES and tail:
                head_out = head.capitalize() if is_first else head.lower()
                tail_out = _title_word(tail, is_first=True)
                return f"{prefix}{head_out}{sep}{tail_out}"
            break

    alpha_only = "".join(_ALPHA_RE.findall(core)).lower()
    starts_after_open = bool(prefix and prefix[-1] in "([{\"\u00ab")
    if not is_first and not starts_after_open and alpha_only in _ARTICLES:
        return f"{prefix}{core.lower()}"

    lowered = core.lower()
    for idx, ch in enumerate(lowered):
        if ch.isalpha():
            return f"{prefix}{lowered[:idx]}{ch.upper()}{lowered[idx + 1:]}"
    return word


def _is_preserved_mixed_word(core: str) -> bool:
    """True for intentional internal camel/mixed case such as McCartney, iPod, YouTube."""
    letters = [ch for ch in core if ch.isalpha()]
    if len(letters) < 2:
        return False
    return any(ch.isupper() for ch in letters[1:]) and any(ch.islower() for ch in letters)


def normalize_metadata_text(text: str | None) -> str | None:
    """Normalize radio metadata casing: capitalize each word's first letter (except articles)."""
    if text is None:
        return None
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return None

    letters = [ch for ch in cleaned if ch.isalpha()]
    if not letters:
        return cleaned

    all_upper = len(letters) >= 2 and all(ch.isupper() for ch in letters)
    tokens = cleaned.split(" ")

    out: list[str] = []
    for idx, tok in enumerate(tokens):
        is_first = idx == 0
        if not all_upper:
            tok_letters = [ch for ch in tok if ch.isalpha()]
            # Preserve short acronyms (DJ, MC, UK, FIP, II, etc.) in non-ALL-CAPS strings.
            if 1 <= len(tok_letters) <= 3 and all(ch.isupper() for ch in tok_letters):
                out.append(tok)
                continue
            if _is_preserved_mixed_word(tok):
                out.append(tok)
                continue
        out.append(_title_word(tok, is_first=is_first))
    return " ".join(out)


class IcyParser:
    """Split an ICY stream into audio bytes and metadata blocks.

    The server sends ``metaint`` audio bytes, one length byte (times 16), then that many
    metadata bytes, and repeats. ``feed`` accepts arbitrary chunk boundaries and returns
    ``("audio", bytes)`` and ``("meta", bytes)`` events in order. An empty block (length 0,
    meaning "unchanged") produces no event.
    """

    def __init__(self, metaint: int):
        if metaint <= 0:
            raise ValueError("metaint must be positive")
        self.metaint = metaint
        self._audio_left = metaint
        self._expect_length = False
        self._meta_left: int | None = None
        self._meta = bytearray()

    def feed(self, data: bytes) -> list[tuple[str, bytes]]:
        events: list[tuple[str, bytes]] = []
        index, size = 0, len(data)
        while index < size:
            if self._expect_length:
                self._meta_left = data[index] * 16
                self._expect_length = False
                self._meta.clear()
                index += 1
                if self._meta_left == 0:
                    self._finish_block(events)
            elif self._meta_left is not None:
                take = min(self._meta_left, size - index)
                self._meta += data[index:index + take]
                self._meta_left -= take
                index += take
                if self._meta_left == 0:
                    self._finish_block(events)
            else:
                take = min(self._audio_left, size - index)
                events.append(("audio", data[index:index + take]))
                self._audio_left -= take
                index += take
                if self._audio_left == 0:
                    self._expect_length = True
        return events

    def _finish_block(self, events: list[tuple[str, bytes]]) -> None:
        if self._meta:
            events.append(("meta", bytes(self._meta)))
        self._meta_left = None
        self._meta.clear()
        self._audio_left = self.metaint


def stream_title(block: bytes) -> str | None:
    """The ``StreamTitle`` of one metadata block, or None when the block carries none."""
    try:
        text = block.decode("utf-8")
    except UnicodeDecodeError:
        text = block.decode("latin-1")
    found = _STREAM_TITLE.search(text.rstrip("\x00"))
    return found.group(1).strip() if found else None


def split_artist_title(raw: str) -> tuple[str | None, str]:
    """``"Artist - Title"`` into its parts; ``(None, raw)`` when it has no separator."""
    artist, separator, title = raw.partition(SEPARATOR)
    if separator and artist.strip() and title.strip():
        return (
            normalize_metadata_text(artist) or artist.strip(),
            normalize_metadata_text(title) or title.strip(),
        )
    return None, normalize_metadata_text(raw) or raw.strip()
