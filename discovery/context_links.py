"""Static Tier 3 curated archival and reissue-label context links (East E4).

All links are static external references built from already-verified local and
crosswalk evidence. This module performs zero network requests and never scrapes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re
import unicodedata
from typing import Any


@dataclass(frozen=True)
class ContextLinkSpec:
    id: str
    title: str
    category: str
    region: str
    url: str
    description: str
    match_tokens: tuple[str, ...] = ()


ARAB_ARCHIVE_LINKS: tuple[ContextLinkSpec, ...] = (
    ContextLinkSpec(
        id="amar",
        title="AMAR Foundation",
        category="archive",
        region="arab",
        url="https://www.amar-foundation.org/",
        description="Foundation for Arab Music Archiving & Research: historical recordings and essays.",
    ),
    ContextLinkSpec(
        id="maqamworld",
        title="MaqamWorld",
        category="archive",
        region="arab",
        url="https://www.maqamworld.com/",
        description="Reference guide to Arabic maqam, forms, composers, and classical recordings.",
    ),
    ContextLinkSpec(
        id="qdl",
        title="Qatar Digital Library",
        category="archive",
        region="arab",
        url="https://www.qdl.qa/en",
        description="Bilingual archival records and historical audio context from the Gulf and Arab world.",
    ),
    ContextLinkSpec(
        id="ia_arab",
        title="Internet Archive — Arab Music Collections",
        category="archive",
        region="arab",
        url="https://archive.org/details/audio?query=arab+music+78rpm",
        description="Digitized archival Arab music recordings and 78rpm collections.",
    ),
)

AFRICAN_ARCHIVE_LINKS: tuple[ContextLinkSpec, ...] = (
    ContextLinkSpec(
        id="ilam",
        title="ILAM (International Library of African Music)",
        category="archive",
        region="african",
        url="https://www.ru.ac.za/ilam/",
        description="Archival field recordings, instruments, and African music research.",
    ),
    ContextLinkSpec(
        id="music_in_africa",
        title="Music In Africa",
        category="archive",
        region="african",
        url="https://www.musicinafrica.net/",
        description="Pan-African music encyclopedia, artist profiles, and regional histories.",
    ),
    ContextLinkSpec(
        id="british_library_world",
        title="British Library — World and Traditional Music",
        category="archive",
        region="african",
        url="https://sounds.bl.uk/World-and-traditional-music",
        description="Archival ethnomusicology recordings and liner notes.",
    ),
    ContextLinkSpec(
        id="radio_france_ocora",
        title="Radio France / Ocora",
        category="archive",
        region="african",
        url="https://www.radiofrance.fr/musique/ocora",
        description="Ocora Radio France traditional and world music catalog.",
    ),
    ContextLinkSpec(
        id="ia_78rpm",
        title="Internet Archive — The Great 78 Project",
        category="archive",
        region="african",
        url="https://archive.org/details/78rpm",
        description="Historical 78rpm disc transfers and period discographical metadata.",
    ),
)

REISSUE_LABEL_LINKS: tuple[ContextLinkSpec, ...] = (
    ContextLinkSpec(
        id="buda_musique",
        title="Buda Musique (Éthiopiques)",
        category="reissue_label",
        region="african",
        url="https://www.budamusique.com/",
        description="Éthiopiques series and East African archival reissues.",
        match_tokens=("buda musique", "buda", "ethiopiques"),
    ),
    ContextLinkSpec(
        id="habibi_funk",
        title="Habibi Funk",
        category="reissue_label",
        region="arab",
        url="https://habibifunkrecords.bandcamp.com/",
        description="Archival reissues of Arab funk, soul, jazz, and pop.",
        match_tokens=("habibi funk",),
    ),
    ContextLinkSpec(
        id="analog_africa",
        title="Analog Africa",
        category="reissue_label",
        region="african",
        url="https://analogafrica.bandcamp.com/",
        description="Archival reissues of African and Latin funk, afrobeat, and dance music.",
        match_tokens=("analog africa",),
    ),
    ContextLinkSpec(
        id="sahel_sounds",
        title="Sahel Sounds",
        category="reissue_label",
        region="african",
        url="https://sahelsounds.bandcamp.com/",
        description="Sahelian and West African archival and contemporary releases.",
        match_tokens=("sahel sounds",),
    ),
    ContextLinkSpec(
        id="ostinato",
        title="Ostinato Records",
        category="reissue_label",
        region="african",
        url="https://ostinatorecords.bandcamp.com/",
        description="Archival reissues from East Africa, the Horn of Africa, and the Sahel.",
        match_tokens=("ostinato", "ostinato records"),
    ),
    ContextLinkSpec(
        id="sublime_frequencies",
        title="Sublime Frequencies",
        category="reissue_label",
        region="global",
        url="https://sublimefrequencies.bandcamp.com/",
        description="Archival compilations and folk/pop recordings from North Africa, Middle East, and Asia.",
        match_tokens=("sublime frequencies",),
    ),
    ContextLinkSpec(
        id="strut",
        title="Strut Records",
        category="reissue_label",
        region="african",
        url="https://strut.bandcamp.com/",
        description="Archival jazz, afrobeat, and global groove reissues.",
        match_tokens=("strut", "strut records"),
    ),
    ContextLinkSpec(
        id="awesome_tapes",
        title="Awesome Tapes From Africa",
        category="reissue_label",
        region="african",
        url="https://awesometapesfromafrica.bandcamp.com/",
        description="Reissues of African cassette recordings with liner notes.",
        match_tokens=("awesome tapes from africa",),
    ),
    ContextLinkSpec(
        id="teranga_beat",
        title="Teranga Beat",
        category="reissue_label",
        region="african",
        url="https://terangabeat.bandcamp.com/",
        description="Senegalese and West African archival reissues.",
        match_tokens=("teranga beat",),
    ),
    ContextLinkSpec(
        id="bongo_joe",
        title="Les Disques Bongo Joe",
        category="reissue_label",
        region="global",
        url="https://bongojoe.bandcamp.com/",
        description="Archival reissues from North Africa, the Indian Ocean, and beyond.",
        match_tokens=("bongo joe", "les disques bongo joe"),
    ),
    ContextLinkSpec(
        id="smithsonian_folkways",
        title="Smithsonian Folkways",
        category="reissue_label",
        region="global",
        url="https://folkways.si.edu/",
        description="Nonprofit archival record label with detailed liner notes.",
        match_tokens=("smithsonian folkways", "folkways records", "folkways"),
    ),
    ContextLinkSpec(
        id="ocora",
        title="Ocora / Radio France",
        category="reissue_label",
        region="global",
        url="https://www.radiofrance.fr/musique/ocora",
        description="Ocora archival world and traditional music editions.",
        match_tokens=("ocora", "ocora radio france"),
    ),
)

_ARABIC_SCRIPT = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_ETHIOPIC_OR_TIFINAGH = re.compile(r"[\u1200-\u137F\u2D30-\u2D7F]")

_ARAB_GENRE_HINTS = (
    "arab", "rai", "chaabi", "shaabi", "tarab", "maqam", "oud", "gnawa",
    "malouf", "andalus", "maghreb", "egypt", "leban", "alger", "morocc",
    "tunis", "levant", "khaleeji", "dabke", "middle east",
)
_AFRICAN_GENRE_HINTS = (
    "africa", "ethio", "afrobeat", "tuareg", "desert blues", "sahrawi",
    "highlife", "mali", "senegal", "ghana", "nigeria", "congo", "soukous",
    "mbalax", "kora", "griot", "wassoulou", "chimurenga", "mbaqanga",
    "taarab", "zamrock",
)


def _fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    ascii_like = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", ascii_like)).strip()


def _to_payload(spec: ContextLinkSpec) -> dict[str, str]:
    return {
        "id": spec.id,
        "title": spec.title,
        "category": spec.category,
        "region": spec.region,
        "url": spec.url,
        "description": spec.description,
    }


def _contains_token(haystack: str, token: str) -> bool:
    if not haystack or not token:
        return False
    return f" {token} " in f" {haystack} "


def artist_context_links(
    *,
    artist_name: str = "",
    genre: str | None = None,
    spellings: Iterable[Mapping[str, Any]] = (),
    biographies: Mapping[str, Any] = (),
    neighbors: Iterable[Mapping[str, Any]] = (),
    owned_albums: Iterable[Mapping[str, Any]] = (),
) -> list[dict[str, str]]:
    """Return deduplicated static Tier 3 context links relevant to an owned artist."""
    texts = [str(artist_name or "")]
    for row in spellings:
        if isinstance(row, Mapping) and row.get("text"):
            texts.append(str(row["text"]))
    combined_text = "\n".join(texts)

    label_texts = [
        _fold(str(row.get("name") or ""))
        for row in neighbors
        if isinstance(row, Mapping) and row.get("kind") == "label" and row.get("name")
    ]
    album_texts = [
        _fold(str(row.get("name") or row.get("album") or ""))
        for row in owned_albums
        if isinstance(row, Mapping)
    ]

    matched_labels: list[ContextLinkSpec] = []
    for spec in REISSUE_LABEL_LINKS:
        if any(
            _contains_token(label, token)
            for label in label_texts
            for token in spec.match_tokens
        ) or (
            spec.id == "buda_musique"
            and any(_contains_token(title, "ethiopiques") for title in album_texts)
        ):
            matched_labels.append(spec)

    folded_genre = _fold(genre or "")
    bio_langs = set(biographies.keys()) if isinstance(biographies, Mapping) else set()

    is_arab = (
        bool(_ARABIC_SCRIPT.search(combined_text))
        or "ar" in bio_langs
        or any(hint in folded_genre for hint in _ARAB_GENRE_HINTS)
        or any(spec.region == "arab" for spec in matched_labels)
    )
    is_african = (
        bool(_ETHIOPIC_OR_TIFINAGH.search(combined_text))
        or "am" in bio_langs
        or any(hint in folded_genre for hint in _AFRICAN_GENRE_HINTS)
        or any(spec.region == "african" for spec in matched_labels)
    )

    ordered: list[ContextLinkSpec] = list(matched_labels)
    if is_arab:
        ordered.extend(ARAB_ARCHIVE_LINKS)
    if is_african:
        ordered.extend(AFRICAN_ARCHIVE_LINKS)

    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for spec in ordered:
        if spec.id in seen:
            continue
        seen.add(spec.id)
        result.append(_to_payload(spec))
    return result
