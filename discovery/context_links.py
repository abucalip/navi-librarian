"""Verified artist-specific archival, encyclopedic, database, and press links (East E4).

All providers expose verifiable per-artist pages resolved in the background crosswalk worker
and served offline from cached crosswalk parts, grouped into four categories:
``archive``, ``encyclopedia``, ``database``, and ``editorial``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re
from typing import Any
import unicodedata


@dataclass(frozen=True)
class ContextLinkSpec:
    id: str
    title: str
    category: str
    region: str
    description: str


CONTEXT_LINK_SPECS: dict[str, ContextLinkSpec] = {
    "marefa_catalog": ContextLinkSpec(
        id="marefa_catalog",
        title="Marefa work catalog",
        category="database",
        region="arab",
        description="Arabic catalog of works credited to the artist.",
    ),
    "arab_music_mag": ContextLinkSpec(
        id="arab_music_mag", title="Arab Music Magazine", category="editorial", region="arab",
        description="Arab Academy of Music articles about the artist.",
    ),
    "elcinema": ContextLinkSpec(
        id="elcinema", title="ElCinema", category="database", region="arab",
        description="Arabic film and television credits.",
    ),
    # Archives & Broadcasts
    "amar": ContextLinkSpec(
        id="amar",
        title="AMAR Foundation",
        category="archive",
        region="arab",
        description="Foundation for Arab Music Archiving & Research: historical recordings and essays.",
    ),
    "radio_france": ContextLinkSpec(
        id="radio_france",
        title="Radio France",
        category="archive",
        region="global",
        description="Radio France artist page with podcasts, documentaries, and broadcasts.",
    ),
    "rockhall": ContextLinkSpec(
        id="rockhall",
        title="Rock & Roll Hall of Fame",
        category="archive",
        region="global",
        description="Induction essays, historical timelines, and curated archival notes.",
    ),
    "cmhof": ContextLinkSpec(
        id="cmhof",
        title="Country Music Hall of Fame",
        category="archive",
        region="country",
        description="Archival biographies and oral history for country and roots artists.",
    ),
    "nts_shows": ContextLinkSpec(
        id="nts_shows",
        title="NTS Radio",
        category="archive",
        region="global",
        description="Resident radio show archives, mixes, and tracklists on NTS.",
    ),
    "imslp": ContextLinkSpec(
        id="imslp",
        title="IMSLP",
        category="archive",
        region="classical",
        description="Petrucci Music Library: public-domain scores, recordings, and work catalogues.",
    ),
    # Encyclopedias
    "britannica": ContextLinkSpec(
        id="britannica",
        title="Encyclopædia Britannica",
        category="encyclopedia",
        region="global",
        description="Authoritative biography, historical eras, and career overview.",
    ),
    "universalis": ContextLinkSpec(
        id="universalis",
        title="Encyclopædia Universalis",
        category="encyclopedia",
        region="global",
        description="In-depth French encyclopedic entry and career analysis.",
    ),
    "treccani": ContextLinkSpec(
        id="treccani",
        title="Treccani",
        category="encyclopedia",
        region="global",
        description="Italian encyclopedia biography and cultural context.",
    ),
    "music_in_africa": ContextLinkSpec(
        id="music_in_africa",
        title="Music In Africa",
        category="encyclopedia",
        region="african",
        description="Pan-African music encyclopedia, artist profile, and regional history.",
    ),
    "all_about_jazz": ContextLinkSpec(
        id="all_about_jazz",
        title="All About Jazz",
        category="encyclopedia",
        region="jazz",
        description="Jazz biography, discography, album reviews, and collaborators.",
    ),
    "trouser_press": ContextLinkSpec(
        id="trouser_press",
        title="Trouser Press",
        category="encyclopedia",
        region="global",
        description="Classic critical discography and alternative music career guide.",
    ),
    "cravo_albin": ContextLinkSpec(
        id="cravo_albin",
        title="Dicionário Cravo Albin",
        category="encyclopedia",
        region="brazil",
        description="Authoritative encyclopedia of Brazilian popular music (MPB, samba, bossa nova).",
    ),
    "musica_popular_cl": ContextLinkSpec(
        id="musica_popular_cl",
        title="MusicaPopular.cl",
        category="encyclopedia",
        region="latin",
        description="Encyclopedia of Chilean popular music, biographies, and discographies.",
    ),
    "rock_com_ar": ContextLinkSpec(
        id="rock_com_ar",
        title="Rock.com.ar",
        category="encyclopedia",
        region="latin",
        description="Encyclopedia of Argentine rock, biographies, and discographies.",
    ),
    # Databases
    "genius": ContextLinkSpec(
        id="genius",
        title="Genius",
        category="database",
        region="global",
        description="Annotated lyrics, song credits, and artist biography.",
    ),
    "concert_archives": ContextLinkSpec(
        id="concert_archives",
        title="Concert Archives",
        category="database",
        region="global",
        description="Live tour history, venues, setlists, and concert posters.",
    ),
    "songfacts": ContextLinkSpec(
        id="songfacts",
        title="Songfacts",
        category="database",
        region="global",
        description="Stories behind the songs, artist interviews, and recording trivia.",
    ),
    "mubi_cast": ContextLinkSpec(
        id="mubi_cast",
        title="MUBI",
        category="database",
        region="global",
        description="Filmography, soundtrack credits, and curated film lists.",
    ),
    # Criticism & Press
    "the_quietus": ContextLinkSpec(
        id="the_quietus",
        title="The Quietus",
        category="editorial",
        region="global",
        description="Long-form criticism, retrospectives, and interviews.",
    ),
    "new_yorker": ContextLinkSpec(
        id="new_yorker",
        title="The New Yorker",
        category="editorial",
        region="global",
        description="Profiles, cultural criticism, and archival essays.",
    ),
    "pan_african_music": ContextLinkSpec(
        id="pan_african_music",
        title="Pan African Music",
        category="editorial",
        region="african",
        description="Features, retrospectives, and mixes across African and diaspora music.",
    ),
    "jazztimes": ContextLinkSpec(
        id="jazztimes",
        title="JazzTimes",
        category="editorial",
        region="jazz",
        description="Jazz interviews, features, and archival reviews.",
    ),
    "rolling_stone": ContextLinkSpec(
        id="rolling_stone",
        title="Rolling Stone",
        category="editorial",
        region="global",
        description="Features, interviews, and archival album reviews.",
    ),
    "popmatters": ContextLinkSpec(
        id="popmatters",
        title="PopMatters",
        category="editorial",
        region="global",
        description="Cultural criticism, essays, and album reviews.",
    ),
    "crack_mag": ContextLinkSpec(
        id="crack_mag",
        title="Crack Magazine",
        category="editorial",
        region="global",
        description="Features, mixes, and contemporary music coverage.",
    ),
    "fact_mag": ContextLinkSpec(
        id="fact_mag",
        title="Fact Magazine",
        category="editorial",
        region="global",
        description="Electronic and underground features, interviews, and mixes.",
    ),
    "consequence": ContextLinkSpec(
        id="consequence",
        title="Consequence",
        category="editorial",
        region="global",
        description="Artist features, album reviews, and tour coverage.",
    ),
}

_GLOBAL_PROVIDERS: tuple[str, ...] = (
    "radio_france",
    "rockhall",
    "nts_shows",
    "britannica",
    "universalis",
    "treccani",
    "trouser_press",
    "genius",
    "concert_archives",
    "songfacts",
    "mubi_cast",
    "the_quietus",
    "new_yorker",
    "rolling_stone",
    "popmatters",
    "crack_mag",
    "fact_mag",
    "consequence",
)

_ARABIC_SCRIPT = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]")
_ETHIOPIC_OR_TIFINAGH = re.compile(r"[\u1200-\u137F\u2D30-\u2D7F]")

_ARAB_GENRE_HINTS = (
    "arab", "rai", "chaabi", "shaabi", "tarab", "maqam", "oud", "gnawa",
    "malouf", "andalus", "maghreb", "egypt", "leban", "alger", "morocc",
    "tunis", "levant", "khaleeji", "dabke", "middle east", "iraq", "syria",
    "palestin", "jordan", "saudi", "yemen", "libya", "sudan", "bahrain", "kuwait", "qatar",
)
_AFRICAN_GENRE_HINTS = (
    "africa", "ethio", "afrobeat", "tuareg", "desert blues", "sahrawi",
    "highlife", "mali", "senegal", "ghana", "nigeria", "congo", "soukous",
    "mbalax", "kora", "griot", "wassoulou", "chimurenga", "mbaqanga",
    "taarab", "zamrock",
)
_JAZZ_GENRE_HINTS = (
    "jazz", "bebop", "hard bop", "swing", "fusion", "bossa", "afrobeat", "ethio",
)
_CLASSICAL_GENRE_HINTS = (
    "classical", "baroque", "romantic", "opera", "chamber", "symphon",
    "orchestr", "piano", "violin", "cello", "choral", "contemporary classical",
)
_COUNTRY_GENRE_HINTS = (
    "country", "americana", "bluegrass", "honky tonk", "outlaw country", "nashville",
)
_BRAZIL_GENRE_HINTS = (
    "brazil", "brasil", "mpb", "bossa", "samba", "choro", "tropicalia", "forro",
)
_LATIN_GENRE_HINTS = (
    "latin", "chile", "argentin", "rock en espanol", "nueva cancion", "tango", "cumbia",
)


def _fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    ascii_like = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", ascii_like)).strip()


def eligible_context_providers(
    *,
    artist_name: str = "",
    genre: str | None = None,
    spellings: Iterable[Mapping[str, Any]] = (),
    biographies: Mapping[str, Any] = (),
    artist_type: str | None = None,
) -> tuple[str, ...]:
    """Return the provider IDs worth probing for artist-specific pages."""
    texts = [str(artist_name or "")]
    for row in spellings:
        if isinstance(row, Mapping) and row.get("text"):
            texts.append(str(row["text"]))
    combined_text = "\n".join(texts)

    folded_genre = _fold(genre or "")
    bio_langs = set(biographies.keys()) if isinstance(biographies, Mapping) else set()
    kind = str(artist_type or "").strip().casefold()

    is_arab = (
        bool(_ARABIC_SCRIPT.search(combined_text))
        or "ar" in bio_langs
        or any(hint in folded_genre for hint in _ARAB_GENRE_HINTS)
    )
    is_african = (
        bool(_ETHIOPIC_OR_TIFINAGH.search(combined_text))
        or "am" in bio_langs
        or any(hint in folded_genre for hint in _AFRICAN_GENRE_HINTS)
    )
    is_jazz = any(hint in folded_genre for hint in _JAZZ_GENRE_HINTS)
    is_classical = kind != "group" and any(hint in folded_genre for hint in _CLASSICAL_GENRE_HINTS)
    is_country = any(hint in folded_genre for hint in _COUNTRY_GENRE_HINTS)
    is_brazil = any(hint in folded_genre for hint in _BRAZIL_GENRE_HINTS)
    is_latin = any(hint in folded_genre for hint in _LATIN_GENRE_HINTS)

    eligible: set[str] = set(_GLOBAL_PROVIDERS)
    if is_arab:
        eligible.update({"amar", "arab_music_mag", "elcinema"})
    if is_african:
        eligible.update({"music_in_africa", "pan_african_music"})
    if is_jazz:
        eligible.update({"all_about_jazz", "jazztimes"})
    if is_classical:
        eligible.add("imslp")
    if is_country:
        eligible.add("cmhof")
    if is_brazil:
        eligible.add("cravo_albin")
    if is_latin:
        eligible.update({"musica_popular_cl", "rock_com_ar"})

    return tuple(pid for pid in CONTEXT_LINK_SPECS if pid in eligible)


def artist_context_links(
    *,
    resolved_links: Mapping[str, str] = (),
    amar_posts: Iterable[Mapping[str, str]] = (),
    arabic_context: Mapping[str, Iterable[Mapping[str, str]]] = (),
) -> list[dict[str, str]]:
    """Return verified artist-specific context links in deterministic provider order."""
    if not isinstance(resolved_links, Mapping):
        return []
    result: list[dict[str, str]] = []
    for provider_id, spec in CONTEXT_LINK_SPECS.items():
        url = str(resolved_links.get(provider_id) or "").strip()
        if not url.startswith("https://"):
            continue
        result.append({
            "id": spec.id,
            "title": spec.title,
            "category": spec.category,
            "region": spec.region,
            "url": url,
            "description": spec.description,
        })
    for number, post in enumerate(amar_posts, start=1):
        result.append({
            "id": f"amar_post_{number}", "title": post["title"], "category": "archive",
            "region": "arab", "url": post["url"], "description": "AMAR Foundation",
        })
    for provider, entries in dict(arabic_context).items():
        spec = CONTEXT_LINK_SPECS[provider]
        for number, entry in enumerate(entries, start=1):
            result.append({
                "id": provider if number == 1 and provider == "arab_music_mag" else f"{provider}_{number}",
                "title": entry["title"], "category": spec.category, "region": spec.region,
                "url": entry["url"], "description": spec.title,
            })
    return result
