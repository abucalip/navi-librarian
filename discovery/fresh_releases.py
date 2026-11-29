"""Pure aggregate LB-22 comparison; leaves the MusicBrainz New Releases list intact."""

from collections import Counter
from datetime import date
import re

from discovery.search.normalize import normalize_mbid


def date_precision(value):
    """Validate a calendar date without inventing missing month/day components."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value):
        return "unknown"
    try:
        date.fromisoformat(value + {4: "-01-01", 7: "-01", 10: ""}[len(value)])
    except ValueError:
        return "unknown"
    return {4: "year", 7: "month", 10: "day"}[len(value)]


def _eligible(rows, *, personal):
    unique = {}
    invalid = 0
    precisions = Counter()
    for row in rows:
        if not isinstance(row, dict):
            invalid += 1
            continue
        mbid = normalize_mbid(row.get("release_group_mbid") if personal else row.get("mbid"))
        released = row.get("release_date") if personal else row.get("first_release_date")
        precision = date_precision(released)
        precisions[precision] += 1
        if (not mbid or not row.get("artist") or not row.get("album")
                or row.get("primary_type") not in ("Album", "EP", "Single") or precision == "unknown"):
            invalid += 1
            continue
        old = unique.get(mbid)
        if old is None or len(released) > len(old["date"]):
            unique[mbid] = {"date": released, "type": row["primary_type"]}
    return unique, invalid, {key: precisions[key] for key in ("year", "month", "day", "unknown")}


def compare_releases(personal, musicbrainz, *, today):
    """Count overlap by release-group MBID, never by a fuzzy artist/title match.

    Eligibility here means a usable identity, display metadata, Album/EP/Single
    and a valid date. It does not apply the older MusicBrainz library-artist,
    unowned-album or 730-day policy to the personal feed. Precision counts refer
    to source rows; overlap counts deduplicate editions by release-group MBID.
    A partial date is only definitely upcoming when its earliest day is future.
    """
    lb, lb_invalid, lb_precision = _eligible(personal, personal=True)
    mb, mb_invalid, mb_precision = _eligible(musicbrainz, personal=False)
    lb_ids, mb_ids = set(lb), set(mb)
    upcoming = sum(row["date"] + {4: "-01-01", 7: "-01", 10: ""}[len(row["date"])]
                   > today.isoformat() for row in lb.values())
    return {
        "as_of": today.isoformat(),
        "identity": "release_group_mbid",
        "personal": {"source_rows": len(personal), "unique_eligible": len(lb),
                     "ineligible_rows": lb_invalid, "date_precision": lb_precision,
                     "definitely_upcoming": upcoming,
                     "types": dict(sorted(Counter(row["type"] for row in lb.values()).items()))},
        "musicbrainz": {"source_rows": len(musicbrainz), "unique_eligible": len(mb),
                        "ineligible_rows": mb_invalid, "date_precision": mb_precision},
        "overlap": len(lb_ids & mb_ids),
        "personal_only": len(lb_ids - mb_ids),
        "musicbrainz_only": len(mb_ids - lb_ids),
    }
