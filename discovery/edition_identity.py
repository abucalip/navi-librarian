"""Conservative decisions for owned editions and their distinct recordings."""

from dataclasses import dataclass
import re

from discovery.search.normalize import album_match_key, fold

BARCODE_WEIGHT = 150
CATALOG_LABEL_WEIGHT = 70
TRACKLIST_WEIGHT = 40
CONFIRM_SCORE = 70
CONFIRM_MARGIN = 20
DURATION_TOLERANCE_MS = 2000
FINGERPRINT_SECONDS = 120
LONG_RECORDING_SECONDS = 600
ACOUSTID_MIN_SCORE = 0.95


@dataclass(frozen=True)
class Track:
    disc: int
    position: int
    title: str
    duration_ms: int
    recording: str | None = None
    artist_ids: tuple = ()
    artist: str = ""
    isrcs: frozenset = frozenset()

    @property
    def slot(self):
        return self.disc, self.position


@dataclass(frozen=True)
class Edition:
    title: str
    artist: str
    tracks: tuple[Track, ...]
    artist_ids: tuple = ()
    barcode: str = ""
    catalog_labels: frozenset = frozenset()
    mbid: str | None = None


def barcode_key(value):
    """Normalize GTIN lengths without removing meaningful inner zeros."""
    digits = re.sub(r"[\s-]", "", str(value or ""))
    if re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", digits) and int(digits):
        return digits.zfill(14)
    return ""


def catalog_label(number, label):
    return fold(number).replace(" ", ""), fold(label)


def isrc_key(value):
    code = re.sub(r"[\s-]", "", str(value or "")).upper()
    return code if re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", code) else ""


def artist_matches(local, candidate):
    if local.artist_ids and candidate.artist_ids:
        return set(local.artist_ids) == set(candidate.artist_ids)
    return bool(fold(local.artist) and fold(local.artist) == fold(candidate.artist))


def duration_matches(a, b):
    return a > 0 and b > 0 and abs(a - b) <= DURATION_TOLERANCE_MS


def align(local, candidate):
    """Require the same complete layout, including disc boundaries and total track durations."""
    left, right = sorted(local, key=lambda t: t.slot), sorted(candidate, key=lambda t: t.slot)
    if not left or len(left) != len(right) or len({t.slot for t in left}) != len(left):
        return ()
    pairs = tuple(zip(left, right))
    if all(a.slot == b.slot and min(a.slot) > 0 and fold(a.title) and fold(a.title) == fold(b.title)
           and duration_matches(a.duration_ms, b.duration_ms) for a, b in pairs):
        return pairs
    return ()


def edition_score(local, candidate):
    """Return matching evidence, or None when the candidate conflicts with owned evidence."""
    if not album_match_key(local.title) or album_match_key(local.title) != album_match_key(candidate.title):
        return None
    if not artist_matches(local, candidate) or (local.mbid and local.mbid != candidate.mbid):
        return None
    evidence = {}
    if local.barcode and candidate.barcode:
        if local.barcode != candidate.barcode:
            return None
        evidence["barcode"] = BARCODE_WEIGHT
    if local.catalog_labels and candidate.catalog_labels:
        if local.catalog_labels.isdisjoint(candidate.catalog_labels):
            return None
        evidence["catalog_number_label"] = CATALOG_LABEL_WEIGHT
    if align(local.tracks, candidate.tracks):
        evidence["tracklist_durations"] = TRACKLIST_WEIGHT
    if local.mbid:
        evidence["tagged_release"] = BARCODE_WEIGHT
    return evidence


def select_edition(scored):
    """Confirm only a clear winner. A barcode takes precedence over catalog and layout alone."""
    ranked = sorted(scored.items(), key=lambda item: sum(item[1].values()), reverse=True)
    if ranked:
        release, evidence = ranked[0]
        score = sum(evidence.values())
        runner_up = sum(ranked[1][1].values()) if len(ranked) > 1 else 0
        if score >= CONFIRM_SCORE and score - runner_up >= CONFIRM_MARGIN:
            return release
    return None


def recording_evidence(local, candidate, hits):
    """Corroborate a recording inside an aligned release, with hard ID and ISRC vetoes."""
    if (not candidate.recording or not artist_matches(local, candidate)
            or not duration_matches(local.duration_ms, candidate.duration_ms)):
        return None
    if local.recording and local.recording != candidate.recording:
        return None
    same_isrc = not local.isrcs.isdisjoint(candidate.isrcs)
    if local.isrcs and candidate.isrcs and not same_isrc:
        return None
    if local.recording:
        return "tagged_recording"
    if hits.get(candidate.recording, 0) >= ACOUSTID_MIN_SCORE:
        # Long performances can share their opening with another performance or a split side.
        if local.duration_ms <= LONG_RECORDING_SECONDS * 1000 or same_isrc:
            return "acoustid_isrc" if same_isrc else "acoustid"
    if same_isrc and not any(score >= ACOUSTID_MIN_SCORE for score in hits.values()):
        return "isrc"
    return None


def select_recordings(local, candidates, hits, confirmed):
    """Prefer whole-release assignments and require consensus across equally viable editions."""
    mappings = []
    for release, candidate in candidates.items():
        if confirmed is not None and release != confirmed:
            continue
        pairs = align(local.tracks, candidate.tracks)
        matches = {}
        for owned, track in pairs:
            basis = recording_evidence(owned, track, hits.get(owned.slot, {}))
            if basis:
                matches[owned.slot] = (track.recording, basis, release)
        if pairs:
            mappings.append(matches)
    complete = [mapping for mapping in mappings if len(mapping) == len(local.tracks)]
    if complete:
        first = complete[0]
        return {slot: match for slot, match in first.items()
                if all(mapping[slot][0] == match[0] for mapping in complete)}
    # Publish partial results only inside a confirmed pressing.
    return mappings[0] if confirmed and mappings else {}
