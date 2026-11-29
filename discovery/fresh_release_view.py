"""Personal Fresh Releases projection; no provider requests or library mutations."""

from calendar import monthrange
from datetime import date

from discovery.fresh_releases import date_precision
from discovery.search.normalize import normalize_key, normalize_mbid


def _bounds(value):
    precision = date_precision(value)
    if precision == "unknown":
        return None
    parts = [int(part) for part in value.split("-")]
    year = parts[0]
    month = parts[1] if len(parts) > 1 else 1
    first = date(year, month, parts[2] if len(parts) > 2 else 1)
    last = (date(year, 12, 31) if precision == "year" else
            date(year, month, monthrange(year, month)[1]) if precision == "month" else first)
    return precision, first, last


def _ownership_index(owned):
    groups, releases, names = {}, {}, {}
    for album in owned.albums if owned is not None else ():
        if not album.get("id"):
            continue
        group = normalize_mbid(album.get("release_group_mbid"))
        release = normalize_mbid(album.get("release_mbid"))
        if group:
            groups.setdefault(group, []).append(album)
        if release:
            releases.setdefault(release, []).append(album)
        if not group:
            key = normalize_key(album.get("artist")), normalize_key(album.get("name"))
            names.setdefault(key, []).append(album)
    return groups, releases, names


def _owner(row, editions, index):
    groups, releases, names = index
    exact = list(groups.get(row["release_group_mbid"], ()))
    for release in editions:
        exact.extend(releases.get(release, ()))
    if exact:
        return sorted(exact, key=lambda album: album["id"])[0]
    # Untagged albums need a unique full artist/title pair. Conflicting group
    # tags must never be overridden by spelling alone.
    matches = names.get((normalize_key(row["artist"]), normalize_key(row["album"])), ())
    return matches[0] if len(matches) == 1 else None


def release_view(rows, owned, *, today, view="personal", release_type=None, count=30):
    """Collapse editions, retain precise dates and rejoin the current owned index.

    Personal includes released and future entries; upcoming includes only dates
    whose earliest possible day is future. A partial current-period date is not
    proof of availability: downloads stay disabled until its latest possible day.
    """
    unique, editions = {}, {}
    for row in rows:
        group = normalize_mbid(row.get("release_group_mbid"))
        bounds = _bounds(row.get("release_date"))
        if (not group or not bounds or not row.get("artist") or not row.get("album")
                or row.get("primary_type") not in ("Album", "EP", "Single")):
            continue
        release = normalize_mbid(row.get("release_mbid"))
        if release:
            editions.setdefault(group, set()).add(release)
        previous = unique.get(group)
        if previous is None or len(row["release_date"]) > len(previous["release_date"]):
            unique[group] = {**row, "release_group_mbid": group}
    items = []
    index = _ownership_index(owned)
    for group, row in unique.items():
        precision, first, last = _bounds(row["release_date"])
        upcoming = first > today
        if (view == "upcoming" and not upcoming or
                release_type and row["primary_type"] != release_type):
            continue
        owner = _owner(row, editions.get(group, set()), index)
        is_owned = bool(owner) if owned is not None else None
        items.append({**row, "date_precision": precision,
                      "owned": is_owned, "album_id": owner["id"] if owner else None,
                      "label": "Owned" if owner else "Upcoming" if upcoming else "Out now",
                      "upcoming": upcoming,
                      "acquisition_available": is_owned is False and last <= today})
    # Source order is stable, including equal-precision edition ties.
    return {"total_count": len(items), "items": items[:count]}
