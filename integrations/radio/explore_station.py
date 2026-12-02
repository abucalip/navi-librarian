"""Owned station matching, Explore artwork and audition capabilities."""
import secrets
import threading
from collections import OrderedDict
from time import monotonic, time
from urllib.parse import urlsplit
from uuid import UUID

from integrations.radio import safe_fetch, stations
from integrations.radio.tile import tile_png

_logo_lock = threading.Lock()


def stream_url(row):
    return row.get("url_resolved") or row.get("url") or ""


def match(row, owned):
    url = urlsplit(stream_url(row))
    for station in owned:
        candidate = urlsplit(station["stream_url"])
        if url == candidate or (station["name"].casefold() == (row.get("name") or "").casefold()
                and url._replace(scheme="", path=url.path.rstrip("/"))
                == candidate._replace(scheme="", path=candidate.path.rstrip("/"))):
            return station
    return None


def add(api_call, store, row, tags, enable_relay):
    owned = stations.list_stations(api_call, store)
    station = match(row, owned)
    if station is None:
        api_call("createInternetRadioStation", name=row["name"], streamUrl=stream_url(row),
                 homepageUrl=row.get("homepage") or "")
        station = match(row, stations.list_stations(api_call, store))
        if station is None:
            raise stations.StationError("Navidrome did not return the added station.")
    tags = stations.clean_tags(station["tags"] + tags)
    store.set_setting("explore_stream:" + station["id"], station["stream_url"])
    store.set_tags(station["id"], tags)
    note = None
    enabled = station["proxied"]
    if enable_relay and not enabled:
        if str(row.get("hls")).lower() in {"1", "true"}:
            note = "HLS stations support direct playback only."
        elif not store.get_setting(stations.APP_URL_KEY):
            note = "Set the app address to enable relay."
        else:
            try:
                enabled = stations.enable(api_call, store, station["id"], "")["proxied"]
            except Exception:
                note = "Added to Navidrome. Relay could not be enabled."
    public = {k: v for k, v in station.items() if k not in {"stream_url", "playable_url"}}
    return dict(station=dict(public, tags=tags, proxied=enabled), relay_enabled=enabled, relay_note=note)


def logo(directory, uid, data_dir):
    folder = data_dir / "radio-explore-logos"
    path = folder / str(UUID(uid))
    if folder.is_symlink() or path.is_symlink():
        raise ValueError("Invalid logo cache path")
    with _logo_lock:
        if path.exists() and time() - path.stat().st_mtime < 7 * 86400:
            data = path.read_bytes()
            kind = safe_fetch.sniff_image(data)
            if kind:
                return data, kind
    row = directory.lookup(uid)
    try:
        data, kind = safe_fetch.fetch_image(row.get("favicon") or "")
    except (ValueError, safe_fetch.FetchFailed):
        data, kind = tile_png(row.get("name") or "?", 128), "image/png"
    with _logo_lock:
        folder.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
        files = sorted((f for f in folder.iterdir() if f.is_file() and not f.is_symlink()), key=lambda file: file.stat().st_mtime)
        for file in files[:-500]:
            file.unlink()
    return data, kind


class PreviewTokens:
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def issue(self, uid, url):
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.entries[token] = self.clock() + 900, uid, url
            if len(self.entries) > 32:
                self.entries.popitem(last=False)
        return token

    def resolve(self, token):
        with self.lock:
            entry = self.entries.get(token)
            if entry and self.clock() < entry[0]:
                return entry[2]
            return None
