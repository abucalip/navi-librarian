"""Navidrome internet-radio stations: list them and point them at, or away from, the relay."""
from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from integrations.navidrome.client import items
from integrations.radio import safe_fetch

STREAM_PATH = "/radio/stream/"
_UNSET = object()


class StationError(ValueError):
    """The request cannot be applied; the message is safe to show to the owner."""


def _http_url(value: str) -> bool:
    parts = urlsplit(value or "")
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def fetch_stations(api_call) -> list[dict]:
    root = api_call("getInternetRadioStations")
    rows = (root.get("internetRadioStations") or {}).get("internetRadioStation")
    return [
        {"id": str(row.get("id")), "name": str(row.get("name") or ""),
         "stream_url": str(row.get("streamUrl") or ""), "homepage_url": str(row.get("homepageUrl") or "")}
        for row in items(rows) if row.get("id") is not None
    ]


def _is_proxied(station: dict, local: dict | None) -> bool:
    return bool(local and local["enabled"] and f"{STREAM_PATH}{local['token']}" in station["stream_url"])


MAX_TAGS = 10
MAX_TAG_LENGTH = 24


def logo_path(station_id: str) -> str:
    return f"/api/radio/stations/{station_id}/logo"


def clean_tags(value) -> list[str]:
    """Owner tags: short strings, no duplicates (case-insensitive), at most MAX_TAGS."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(tag, str) for tag in value):
        raise StationError("Tags must be a list of text values.")
    cleaned: list[str] = []
    for tag in value:
        tag = " ".join(tag.split())
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            raise StationError(f"Each tag can be at most {MAX_TAG_LENGTH} characters.")
        if tag.casefold() not in {existing.casefold() for existing in cleaned}:
            cleaned.append(tag)
    if len(cleaned) > MAX_TAGS:
        raise StationError(f"A station can have at most {MAX_TAGS} tags.")
    return cleaned


def list_stations(api_call, store) -> list[dict]:
    """Every Navidrome station with the fields the clients need. Favourites first, then most recently
    played, then name. Stations that are not relayed are listed and playable, with proxied false."""
    prefs = store.station_prefs()
    last_played = store.last_played_map()
    result = []
    for station in fetch_stations(api_call):
        local = store.get_station(station["id"])
        proxied = _is_proxied(station, local)
        if proxied and (local.get("homepage_url") or "") != (station["homepage_url"] or ""):
            store.set_homepage_url(station["id"], station["homepage_url"])
        own = prefs.get(station["id"], {})
        played = last_played.get(station["id"])
        result.append({
            "id": station["id"],
            "name": station["name"],
            "proxied": proxied,
            "stream_url": local["original_url"] if proxied else station["stream_url"],
            "playable_url": station["stream_url"],
            "homepage_url": station["homepage_url"] or None,
            "metadata_url": own.get("metadata_url") or None,
            "logo_url": logo_path(station["id"]),
            "favourite": bool(own.get("favourite", False)),
            "tags": list(own.get("tags", [])),
            "last_played_at": played,
        })
    result.sort(key=lambda s: (not s["favourite"], -(s["last_played_at"] or 0), s["name"].casefold()))
    return result


def logo_subject(api_call, store, station_id: str) -> dict:
    """What the logo resolver needs: name, the original stream address and the homepage."""
    station = _find(api_call, station_id)
    local = store.get_station(station_id)
    proxied = _is_proxied(station, local)
    return {
        "id": station_id, "name": station["name"],
        "stream_url": local["original_url"] if proxied else station["stream_url"],
        "homepage_url": station["homepage_url"] or None,
    }


def set_favourite(api_call, store, station_id: str, favourite) -> dict:
    if not isinstance(favourite, bool):
        raise StationError("Favourite must be true or false.")
    _find(api_call, station_id)
    store.set_favourite(station_id, favourite)
    return {"id": station_id, "favourite": favourite}


def set_tags(api_call, store, station_id: str, tags) -> dict:
    cleaned = clean_tags(tags)
    _find(api_call, station_id)
    store.set_tags(station_id, cleaned)
    return {"id": station_id, "tags": cleaned}


def _update(api_call, station: dict, stream_url: str) -> None:
    params = {"id": station["id"], "streamUrl": stream_url, "name": station["name"]}
    if station["homepage_url"]:
        params["homepageUrl"] = station["homepage_url"]
    api_call("updateInternetRadioStation", **params)


def update_station(
    api_call, store, station_id: str, name, stream_url, homepage_url, metadata_url=_UNSET,
) -> dict:
    if not all(isinstance(value, str) for value in (name, stream_url, homepage_url)):
        raise StationError("Station details must be text.")
    name, stream_url, homepage_url = (value.strip() for value in (name, stream_url, homepage_url))
    if not name:
        raise StationError("Enter a station name.")
    try:
        valid_urls = _http_url(stream_url) and (not homepage_url or _http_url(homepage_url))
    except ValueError:
        valid_urls = False
    if not valid_urls:
        raise StationError("Enter valid HTTP or HTTPS station addresses.")

    cleaned_metadata_url: str | None = None
    if metadata_url is not _UNSET:
        if metadata_url is None:
            cleaned_metadata_url = None
        elif isinstance(metadata_url, str):
            cleaned_metadata_url = metadata_url.strip() or None
        else:
            raise StationError("Metadata URL must be text.")
        if cleaned_metadata_url is not None:
            try:
                safe_fetch.check_url(cleaned_metadata_url)
            except (safe_fetch.UnsafeURL, safe_fetch.FetchFailed) as exc:
                raise StationError("Enter a valid public HTTP or HTTPS metadata URL.") from exc

    station = _find(api_call, station_id)
    local = store.get_station(station_id)
    proxied = _is_proxied(station, local)
    if proxied and STREAM_PATH + local["token"] in stream_url:
        raise StationError("Enter the station’s original stream address.")
    api_call("updateInternetRadioStation", id=station_id, name=name,
             streamUrl=station["stream_url"] if proxied else stream_url, homepageUrl=homepage_url)
    if proxied:
        store.save_station(station_id, local["token"], name, stream_url, homepage_url)
    if metadata_url is not _UNSET:
        store.set_metadata_url(station_id, cleaned_metadata_url)
    return {"id": station_id}


def delete_station(api_call, store, station_id: str) -> dict:
    _find(api_call, station_id)
    api_call("deleteInternetRadioStation", id=station_id)
    store.disable_station(station_id)
    return {"id": station_id}


def _find(api_call, station_id: str) -> dict:
    found = next((s for s in fetch_stations(api_call) if s["id"] == station_id), None)
    if found is None:
        raise StationError("Navidrome has no such radio station.")
    return found


APP_URL_KEY = "app_url"


def clean_app_url(value: str) -> str:
    """A plain http(s) address for this app (no credentials, query or fragment), or ''."""
    value = (value or "").strip().rstrip("/")
    if not value:
        return ""
    parts = urlsplit(value)
    if not _http_url(value) or parts.query or parts.fragment or parts.username or parts.password:
        raise StationError("The app address must be a plain http(s) address.")
    return value


def effective_app_url(store, browser_url: str) -> str:
    """The saved app address if there is one, else the address the browser reached the app at."""
    return store.get_setting(APP_URL_KEY) or browser_url


def set_app_url(api_call, store, value: str) -> dict:
    """Save the address Navidrome clients reach this app at and move relayed stations onto it."""
    url = clean_app_url(value)
    store.set_setting(APP_URL_KEY, url)
    moved = 0
    if url:
        current = {s["id"]: s for s in fetch_stations(api_call)}
        for local in store.enabled_stations():
            station = current.get(local["station_id"])
            wanted = f"{url}{STREAM_PATH}{local['token']}"
            if station and _is_proxied(station, local) and station["stream_url"] != wanted:
                _update(api_call, station, wanted)
                moved += 1
    return {"app_url": url, "moved": moved}


def enable(api_call, store, station_id: str, base_url: str) -> dict:
    """Point the station at this app's relay. The station's own URL is kept for the way back."""
    base_url = clean_app_url(effective_app_url(store, base_url))
    if not base_url:
        raise StationError("The app address must be a plain http(s) address.")
    station = _find(api_call, station_id)
    local = store.get_station(station_id)
    if _is_proxied(station, local):
        return {"id": station_id, "proxied": True}
    if not _http_url(station["stream_url"]):
        raise StationError("This station's stream address is not an http(s) address.")
    token = secrets.token_urlsafe(24)
    # Saved first: if the Navidrome update fails the original URL is still known.
    store.save_station(station_id, token, station["name"], station["stream_url"], station["homepage_url"])
    try:
        _update(api_call, station, f"{base_url}{STREAM_PATH}{token}")
    except Exception:
        store.disable_station(station_id)
        raise
    return {"id": station_id, "proxied": True}


def disable(api_call, store, station_id: str) -> dict:
    """Give the station its own stream address back."""
    station = _find(api_call, station_id)
    local = store.get_station(station_id)
    if not local:
        return {"id": station_id, "proxied": False}
    if _is_proxied(station, local):
        _update(api_call, station, local["original_url"])
    store.disable_station(station_id)
    return {"id": station_id, "proxied": False}
