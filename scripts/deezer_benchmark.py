"""D5 live comparison. Run with python -m scripts.deezer_benchmark."""

import argparse
from collections import Counter
import json
import math
from pathlib import Path
from time import perf_counter

import httpx
from dotenv import load_dotenv

from discovery.search.artist_lookup import ArtistLookup
from discovery.search.multilingual_norm import lookup_keys
from integrations.deezer import artist, gate
from integrations.keyed_artists import ATLAS, KeyedArtists, PROVIDERS, TASTE, TIDAL
from integrations.ytmusic.client import ArtistClient
from scripts.east_probe import open_navidrome

SEEDS = {
    "Western": ("Coldplay", "The Beatles"),
    "Arabic": ("أم كلثوم", "Cheb Mami"),
    "Amazigh": ("Idir", "Tinariwen"),
    "MBID-less": ("Salim Halali", "Radiohead"),
    "ambiguous": ("Khaled", "Phoenix"),
}


def owned_lookup():
    """Read only the artist index. Never emit the library or authentication URL."""
    with open_navidrome() as client:
        indexes = client.get("/rest/getArtists.view").json()["subsonic-response"]["artists"]["index"]
    names = {a["id"]: a["name"] for index in indexes for a in index["artist"]}
    if not names:
        raise ValueError("Empty index")
    return ArtistLookup.build(names, {n: lookup_keys(n) for n in names.values()}, [])


def deezer(name):
    """Use the production circuit and pacer, with per-query cache writes as completion signals."""
    if not gate.available():
        return "disabled", [], []
    writes = {}
    args = httpx.get, lambda *_, **kwargs: None, writes.__setitem__
    identifier = artist.search_artist_id(*args, name, timeout=4)
    if not identifier:
        return "empty" if writes else "failed", [], []
    related = artist.related_artists(*args, identifier, timeout=4)
    songs = artist.top_tracks(*args, identifier, timeout=4)
    return "ok" if len(writes) == 3 else "partial", related, songs


def youtube(name, lookup):
    """Avoid reading or warming the server's persistent metadata cache."""
    client = ArtistClient(read=lambda *_: None, write=lambda *_: None)
    result = client.artist(name, lookup=lookup)
    if not result:
        return "failed" if result is None else "empty", [], []
    tracks = client.tracks(result, lambda: 4)
    return "partial" if tracks is None else "ok", result["related"], tracks or []


def keyed(provider, name, lookup):
    """Isolate each lane so a hit cannot hide another provider's result."""
    client = KeyedArtists()
    if provider not in client.enabled:
        return "unconfigured", [], []
    client.enabled = (provider,)
    related = client.fetch(name, "related", lookup=lookup)
    top = client.fetch(name, "top", lookup=lookup) if provider == TIDAL else (None, [])
    if related is None or top is None:
        status = "partial" if provider == TIDAL and (related or top) else "failed"
    else:
        status = "ok" if related[1] or top[1] else "empty"
    return status, related[1] if related else [], top[1] if top else []


def guarded(provider, name, lookup):
    """Separate local ambiguity refusals from network misses."""
    count = len(lookup.aliases.get(key(name), ()))
    return provider != "deezer" and (count > 1 or (
        provider in (ATLAS, TASTE) and not count and len(name.split()) == 1))


def capture(lookup):
    """Time full provider work including pacing, shared login and duration batches."""
    for group, names in SEEDS.items():
        for name in names:
            for provider in ("deezer", "ytmusic", *PROVIDERS):
                start = perf_counter()
                if guarded(provider, name, lookup):
                    status, related, songs = "guarded", [], []
                elif provider == "deezer":
                    status, related, songs = deezer(name)
                elif provider == "ytmusic":
                    status, related, songs = youtube(name, lookup)
                else:
                    status, related, songs = keyed(provider, name, lookup)
                yield dict(group=group, seed=name, provider=provider, status=status,
                           ms=round(1000 * (perf_counter() - start)),
                           neighbors=[r["name"] for r in related[:15]],
                           songs=[s["name"] for s in songs])


# Small review lists, not exhaustive catalogs. Entries separated by / are aliases.
# A recognizable recording or two distinct peers corroborate the intended artist.
PEERS = {
    "Coldplay": "Keane|Snow Patrol|U2|The Killers|OneRepublic|The Fray|Imagine Dragons|Travis|Oasis|Muse",
    "The Beatles": "John Lennon|Paul McCartney|George Harrison|Ringo Starr|The Rolling Stones|The Beach Boys|"
                   "The Who|The Kinks|The Hollies|Bob Dylan|Wings",
    "أم كلثوم": "Fairuz/Fairouz/فيروز|Abdel Halim Hafez/عبد الحليم حافظ|Warda/وردة|"
                "Mohammed Abdel Wahab/محمد عبد الوهاب|Asmahan/أسمهان|Farid El Atrache/فريد الأطرش",
    "Cheb Mami": "Khaled/Cheb Khaled|Cheb Hasni|Cheb Bilal|Cheb Nasro|Cheb Akil|Rachid Taha|Raïna Raï|Zahouania",
    "Idir": "Lounès Matoub/Matoub Lounès|Djamel Allam|Slimane Azem|Aït Menguellet/Lounis Aït Menguellet|"
            "Takfarinas|Akli D|Djurdjura|Souad Massi|Cheikh Sidi Bémol",
    "Tinariwen": "Bombino|Mdou Moctar|Terakaft|Tamikrest|Imarhan|Ali Farka Touré|Afel Bocoum|Etran de L'Aïr|"
                 "Songhoy Blues|Samba Touré",
    "Salim Halali": "Lili Boniche|Line Monty|Reinette l'Oranaise|Enrico Macias|El Hachemi Guerouabi|"
                    "Dahmane El Harrachi|Cheikh Raymond|Maalem Mahmoud Guinia",
    "Radiohead": "Thom Yorke|The Smile|Atoms for Peace|Jonny Greenwood|Portishead|Massive Attack|Muse|"
                 "Jeff Buckley|The National|Pixies|Björk|Blur",
    "Khaled": "Cheb Mami|Cheb Hasni|Cheb Bilal|Cheb Nasro|Cheb Akil|Rachid Taha|Raïna Raï|Faudel|Zahouania",
    "Phoenix": "Air|Daft Punk|Two Door Cinema Club|MGMT|Passion Pit|The Strokes|Vampire Weekend|"
               "Foster The People|Empire of the Sun|Justice|The Whitest Boy Alive",
}

SONGS = {
    "Coldplay": "Yellow|Viva La Vida|The Scientist|Clocks",
    "The Beatles": "Let It Be|Here Comes The Sun|Hey Jude|Come Together",
    "أم كلثوم": "أنت عمري|إنت عمري|الأطلال|Enta Omri|Alf Leila Wa Leila",
    "Cheb Mami": "Parisien du nord|Haoulou|Meli Meli|Tzazae",
    "Idir": "A Vava Inouva|Ssendu|Avava Inouva",
    "Tinariwen": "Sastanàqqàm|Cler Achel|Nànnuflày|Ténéré Tàqqàl|Aldhechen Manin",
    "Salim Halali": "Sidi Hbibi|Sidi H'bibi|Mahani Zine|Mahanni ezzine|Dour Biha Ya Chibani",
    "Radiohead": "Creep|No Surprises|Karma Police|Let Down",
    "Khaled": "Aïcha|Didi|C'est la vie|Aicha|Abdel Kader",
    "Phoenix": "Lisztomania|1901|If I Ever Feel Better|Trying To Be Cool",
}

# Explicit contrast artists for homonyms. A missing positive is never a wrong match.
CONFLICTS = {
    "Khaled": ("DJ Khaled", "I'm the One|Wild Thoughts|All I Do Is Win"),
    "Phoenix": ("Transsylvania Phoenix", "Mugur de fluier|Fata verde|Nunta"),
}


def key(name):
    """Match on the same normalized spelling as the provider clients."""
    return lookup_keys(name).norm_key


def score(row, lookup):
    """Count independent peer anchors and unique owned candidates in the original top 15."""
    seed = row["seed"]
    neighbors = {key(n) for n in row["neighbors"][:15]} - {"", key(seed)}
    owned = set()
    for neighbor in neighbors:
        ids = lookup.aliases.get(neighbor, ())
        if len(ids) == 1:
            owned.update(ids)
    owned.difference_update(lookup.aliases.get(key(seed), ()))
    useful = sum(bool(neighbors.intersection(map(key, group.split("/")))) for group in PEERS[seed].split("|"))
    titles = {key(s.split(" (")[0]) for s in row["songs"]} - {""}
    positive = titles.intersection(map(key, SONGS[seed].split("|"))) or useful >= 2
    conflict = seed in CONFLICTS and titles.intersection(map(key, CONFLICTS[seed][1].split("|")))
    identity = "wrong" if conflict else "confirmed" if positive else "unknown"
    return dict(identity=identity, useful=useful, owned=len(owned), tracks=len(titles))


def summarize(rows):
    """Nearest-rank p95 includes failed attempts. Rates use the full configured seed panel."""
    statuses = Counter(r["status"] for r in rows)
    if statuses["unconfigured"] == len(rows):
        return {"status": "unconfigured"}
    timed = sorted(r["ms"] for r in rows if r["status"] in ("ok", "empty", "failed", "partial"))
    counts = Counter(r["identity"] for r in rows)
    judged = counts["confirmed"] + counts["wrong"]
    return dict(
        seeds=len(rows), statuses=dict(statuses), confirmed=counts["confirmed"],
        seed_accuracy=counts["confirmed"] / len(rows), unknown=counts["unknown"],
        wrong=counts["wrong"], wrong_identity_rate=(
            counts["wrong"] / judged if judged and rows[0]["provider"] not in (ATLAS, TASTE) else None
        ),
        useful_at_15=sum(r["useful"] for r in rows) / len(rows),
        owned_radio_hits=sum(r["owned"] for r in rows),
        song_coverage=None if rows[0]["provider"] in (ATLAS, TASTE) else
        sum(bool(r["tracks"]) for r in rows) / len(rows),
        p95_ms=timed[math.ceil(.95 * len(timed)) - 1] if timed else None,
    )


def report(observations, lookup):
    """Simulate first nonempty fallback per facet without more calls or changing the switch."""
    rows = []
    for group, names in SEEDS.items():
        for seed in names:
            panel = [r for r in observations if r["seed"] == seed]
            replacements = [r for r in panel if r["provider"] != "deezer"]
            fallback = dict(group=group, seed=seed, provider="fallback", status="simulated",
                            neighbors=next((r["neighbors"] for r in replacements if r["neighbors"]), []),
                            songs=next((r["songs"] for r in replacements if r["songs"]), []))
            for row in [*panel, fallback]:
                rows.append({k: row[k] for k in ("group", "seed", "provider", "status", "ms") if k in row}
                            | score(row, lookup))
    summary = {p: summarize([r for r in rows if r["provider"] == p])
               for p in ("deezer", "ytmusic", *PROVIDERS, "fallback")}
    return {"summary": summary, "observations": rows}


def main():
    """Only emit scores, never raw requests, provider payloads or library contents."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="Workspace config.env")
    args = parser.parse_args()
    if args.env_file:
        load_dotenv(args.env_file, interpolate=False)
    try:
        lookup = owned_lookup()
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        parser.error("Cannot read Navidrome artist index. Check NAVIDROME_URL, user and password.")
    print(json.dumps(report(list(capture(lookup)), lookup), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
