"""Grab the radio routes. HTTP adapter only: relay, logging and matching live in integrations/radio."""
from __future__ import annotations

import asyncio
import threading

import httpx
from typing import Literal
from uuid import UUID
from urllib.parse import urljoin
from pydantic import BaseModel, Field
from fastapi import BackgroundTasks, Query, APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from acquisition import track_service
from app.api.dependencies import get_librarian
from discovery.search.query import artwork_url
from integrations.musicbrainz.recording_album import lookup_recording_album
from integrations.radio import explore, explore_station, metadata_feed, safe_fetch
from integrations.radio.icy import IcyParser
from integrations.radio import library_match, logos, relay, scrobble, stations
from integrations.radio import now as radio_now
from integrations.radio.listening import ListenTracker
from integrations.radio.store import RadioStore

router = APIRouter()

_STORES: dict[str, RadioStore] = {}
_STORES_LOCK = threading.Lock()
_STATION_WRITE_LOCK = threading.Lock()
_UPSTREAM_TIMEOUT = httpx.Timeout(10.0, read=30.0)
# Replaced in tests so the relay can be exercised without a network.
client_factory = httpx.AsyncClient
FEED_POLLER = metadata_feed.MetadataFeedPoller()


def get_store(librarian=Depends(get_librarian)) -> RadioStore:
    path = str(librarian.DATA_DIR / "radio.sqlite3")
    with _STORES_LOCK:
        if path not in _STORES:
            _STORES[path] = RadioStore(path)
        return _STORES[path]


def _station_call(action):
    try:
        return action()
    except stations.StationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=502, detail="Could not reach Navidrome's radio stations.")


@router.get("/api/radio/stations")
def radio_stations(librarian=Depends(get_librarian), store=Depends(get_store)):
    return {"items": _station_call(lambda: stations.list_stations(librarian.api_call, store))}


@router.put("/api/radio/stations/{station_id}")
def radio_update_station(station_id: str, payload: dict, librarian=Depends(get_librarian), store=Depends(get_store)):
    metadata_kwarg = {"metadata_url": payload.get("metadata_url")} if "metadata_url" in payload else {}
    with _STATION_WRITE_LOCK:
        result = _station_call(lambda: stations.update_station(
            librarian.api_call, store, station_id, payload.get("name"), payload.get("stream_url"),
            payload.get("homepage_url", ""), **metadata_kwarg))
    FEED_POLLER.clear(station_id)
    store.delete_discovered_feed(station_id)
    radio_now.LIVE_COVERS.clear(station_id)
    return result


@router.delete("/api/radio/stations/{station_id}")
def radio_delete_station(station_id: str, librarian=Depends(get_librarian), store=Depends(get_store)):
    with _STATION_WRITE_LOCK:
        result = _station_call(lambda: stations.delete_station(librarian.api_call, store, station_id))
    FEED_POLLER.clear(station_id)
    store.delete_discovered_feed(station_id)
    radio_now.LIVE_COVERS.clear(station_id)
    return result


@router.get("/api/radio/settings")
def radio_settings(store=Depends(get_store)):
    return {"app_url": store.get_setting(stations.APP_URL_KEY)}


@router.put("/api/radio/settings")
def radio_save_settings(payload: dict, librarian=Depends(get_librarian), store=Depends(get_store)):
    """The address Navidrome clients (a phone on Tailscale, say) reach this app at."""
    with _STATION_WRITE_LOCK:
        return _station_call(lambda: stations.set_app_url(librarian.api_call, store, str(payload.get("app_url") or "")))


@router.post("/api/radio/stations/{station_id}/enable")
def radio_enable(station_id: str, payload: dict, librarian=Depends(get_librarian), store=Depends(get_store)):
    base_url = str(payload.get("base_url") or "")
    with _STATION_WRITE_LOCK:
        return _station_call(lambda: stations.enable(librarian.api_call, store, station_id, base_url))


@router.post("/api/radio/stations/{station_id}/disable")
def radio_disable(station_id: str, librarian=Depends(get_librarian), store=Depends(get_store)):
    with _STATION_WRITE_LOCK:
        return _station_call(lambda: stations.disable(librarian.api_call, store, station_id))


LOGO_CACHE_CONTROL = "private, max-age=300"


@router.put("/api/radio/stations/{station_id}/favourite")
def radio_favourite(station_id: str, payload: dict, librarian=Depends(get_librarian), store=Depends(get_store)):
    return _station_call(lambda: stations.set_favourite(
        librarian.api_call, store, station_id, payload.get("favourite")))


@router.put("/api/radio/stations/{station_id}/tags")
def radio_tags(station_id: str, payload: dict, librarian=Depends(get_librarian), store=Depends(get_store)):
    return _station_call(lambda: stations.set_tags(librarian.api_call, store, station_id, payload.get("tags")))


@router.get("/api/radio/stations/{station_id}/logo")
def radio_logo(station_id: str, size: int = 128, librarian=Depends(get_librarian), store=Depends(get_store)):
    """A station's logo: the cached image, or a generated PNG tile. Resolved on first request."""
    if size not in logos.LOGO_SIZES:
        raise HTTPException(status_code=400, detail="size must be 128 or 512")
    try:
        cached = logos.cached_logo(store, librarian.DATA_DIR, station_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid station id")
    if cached is not None:
        return Response(cached.path.read_bytes(), media_type=cached.media_type,
                        headers={"Cache-Control": LOGO_CACHE_CONTROL})
    subject = _station_call(lambda: stations.logo_subject(librarian.api_call, store, station_id))
    body, media_type = logos.image_bytes(subject, store, librarian.DATA_DIR, size)
    return Response(body, media_type=media_type, headers={"Cache-Control": LOGO_CACHE_CONTROL})


def _save_logo(station_id: str, body: bytes, librarian, store) -> dict:
    _station_call(lambda: stations.logo_subject(librarian.api_call, store, station_id))
    try:
        logos.set_override(store, librarian.DATA_DIR, station_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"id": station_id, "logo_url": stations.logo_path(station_id), "source": logos.OVERRIDE}


@router.put("/api/radio/stations/{station_id}/logo")
async def radio_put_logo(station_id: str, request: Request, librarian=Depends(get_librarian),
                         store=Depends(get_store)):
    """The owner's own image for a station (PNG, JPEG, GIF, WebP or ICO, up to 2 MB)."""
    body = await request.body()
    if len(body) > logos.MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The image is too large.")
    return await run_in_threadpool(_save_logo, station_id, body, librarian, store)


@router.delete("/api/radio/stations/{station_id}/logo")
def radio_delete_logo(station_id: str, librarian=Depends(get_librarian), store=Depends(get_store)):
    """Clear the stored logo; the next request resolves it again from the sources."""
    _station_call(lambda: stations.logo_subject(librarian.api_call, store, station_id))
    try:
        logos.clear(store, librarian.DATA_DIR, station_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid station id")
    return {"ok": True, "logo_url": stations.logo_path(station_id)}


def _library_lookup(librarian, station_id: str):
    """Looks a parsed song up in the library once per song; a failed lookup is not kept, so it is retried."""
    def lookup(raw: str, artist: str, title: str):
        cached = radio_now.NOW.library(station_id, raw)
        if cached is not None:
            return cached
        try:
            song = library_match.find_song(librarian.api_call, artist, title)
        except Exception:
            return None
        result = {"in_library": song is not None,
                  "album": song.get("album") if song else None,
                  "cover_url": artwork_url(song.get("coverArt")) if song else None}
        radio_now.NOW.remember_library(station_id, raw, result)
        return result
    return lookup


def _resolve_feed_spec(
    store,
    station_id: str,
    stream_url: str,
    *,
    homepage_url: str | None = None,
    station_name: str | None = None,
) -> metadata_feed.FeedSpec | None:
    custom_url = store.get_metadata_url(station_id)
    if custom_url:
        try:
            return metadata_feed.resolve_custom_metadata_url(
                custom_url, station_name=station_name, stream_url=stream_url,
            )
        except (safe_fetch.UnsafeURL, safe_fetch.FetchFailed):
            return None
    return metadata_feed.detect_from_stream_url(
        stream_url,
        homepage_url=homepage_url,
        station_name=station_name,
    )


def _resolve_album_in_background(station_id: str, raw: str, artist: str, title: str) -> None:
    """Resolve an ICY-only song's album via MusicBrainz once per song without blocking /now."""
    if not radio_now.NOW.claim_album_lookup(station_id, raw):
        return

    def _run() -> None:
        try:
            found = lookup_recording_album(artist, title)
        except Exception:
            radio_now.NOW.release_album_lookup(station_id, raw)
            return
        album = str(found["album"]).strip() or None if found and found.get("album") else None
        radio_now.NOW.remember_resolved_album(station_id, raw, album)

    threading.Thread(target=_run, daemon=True).start()


def _now_for(librarian, store, station_id: str) -> dict:
    local = store.get_station(station_id)
    snapshot = radio_now.NOW.live(station_id)
    if snapshot is not None:
        FEED_POLLER.touch(station_id)
    result = radio_now.view(
        snapshot, _library_lookup(librarian, station_id),
        proxied=bool(local and local["enabled"]), unreachable=radio_now.NOW.unreachable(station_id),
        station_id=station_id)
    if (
        result["state"] == "ok"
        and not result.get("album")
        and result.get("raw_title")
        and result.get("artist")
        and result.get("title")
    ):
        known, resolved = radio_now.NOW.resolved_album(station_id, result["raw_title"])
        if known:
            result["album"] = resolved
        else:
            _resolve_album_in_background(station_id, result["raw_title"], result["artist"], result["title"])
    return result


@router.get("/api/radio/stations/{station_id}/now")
def radio_station_now(station_id: str, librarian=Depends(get_librarian), store=Depends(get_store)):
    """The song a station is playing right now, from the relay's in-memory holder (no upstream call)."""
    return _now_for(librarian, store, station_id)


@router.get("/api/radio/stations/{station_id}/now-cover")
def radio_station_now_cover(station_id: str, v: str | None = None):
    """Proxy the current live track's cover art through safe_fetch with a bounded in-memory LRU."""
    try:
        image = radio_now.LIVE_COVERS.get(station_id, v)
    except (safe_fetch.UnsafeURL, safe_fetch.FetchFailed):
        raise HTTPException(status_code=404, detail="No live track cover available.")
    if image is None:
        raise HTTPException(status_code=404, detail="No live track cover available.")
    body, media_type = image
    return Response(body, media_type=media_type, headers={"Cache-Control": LOGO_CACHE_CONTROL})


@router.get("/api/radio/now")
def radio_now_all(librarian=Depends(get_librarian), store=Depends(get_store)):
    """The live song of every relayed station; a station nobody is listening to is 'idle'."""
    return {"items": [{"id": local["station_id"], **_now_for(librarian, store, local["station_id"])}
                      for local in store.enabled_stations()]}


@router.get("/api/radio/plays")
def radio_plays(limit: int = 100, librarian=Depends(get_librarian), store=Depends(get_store)):
    """The Heard list: each logged play plus ``in_library`` (cached per song, one search the first time)."""
    if not 1 <= limit <= 500:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 500")
    return {"items": [{**play, "in_library": library_match.OWNED.owned(librarian.api_call, play.get("artist"),
                                                                    play.get("title"))}
                      for play in store.list_plays(limit)]}


@router.delete("/api/radio/plays")
def radio_clear_plays(store=Depends(get_store)):
    return {"ok": True, "removed": store.clear_plays()}


@router.delete("/api/radio/plays/{play_id}")
def radio_delete_play(play_id: int, store=Depends(get_store)):
    if not store.delete_play(play_id):
        raise HTTPException(status_code=404, detail="No such song in the radio log.")
    return {"ok": True}


def _known_play_album(play):
    """Reuse Now Playing evidence only for the same station and raw song."""
    station, raw = play["station_id"], play["raw_title"]
    library = radio_now.NOW.library(station, raw) or {}
    live = radio_now.NOW.live(station) or {}
    feed_album = live.get("album") if live.get("raw") == raw else None
    return library.get("album") or feed_album or radio_now.NOW.resolved_album(station, raw)[1]


@router.post("/api/radio/plays/{play_id}/get")
def radio_get_play(play_id: int, librarian=Depends(get_librarian), store=Depends(get_store)):
    """Download a logged song with the song-only Get, once its album is known."""
    play = store.get_play(play_id)
    if play is None:
        raise HTTPException(status_code=404, detail="No such song in the radio log.")
    if not play["artist"]:
        return {"ok": False, "message": "The station did not name an artist for this song."}
    album, year = play["album"] or _known_play_album(play), play["year"]
    if not album:
        try:
            found = lookup_recording_album(play["artist"], play["title"])
        except Exception:
            raise HTTPException(status_code=502, detail="Could not look up this song's album.")
        if not found:
            return {"ok": False, "message": "Could not find which album this song is on."}
        album, year = found["album"], found["year"]
    if not play["album"]:
        store.set_album(play_id, album, year)
    try:
        result = track_service.request_track(
            librarian.acquisition_runtime, play["artist"], album, play["title"], None, year, None,
        )
    except Exception:
        raise HTTPException(status_code=502, detail="Could not search slskd for this song.")
    if result.get("ok") and result.get("status") != "no_matches":
        store.mark_grabbed(play_id)
    return {**result, "album": album}


def _scrobble_in_background(store, play_id: int) -> None:
    """Scrobbling is a network call, so it runs on its own thread and never on the audio path."""
    threading.Thread(target=scrobble.submit_quietly, args=(store, play_id), daemon=True).start()


@router.get("/api/radio/scrobbling")
def radio_scrobbling(store=Depends(get_store)):
    """Whether radio songs are scrobbled to ListenBrainz (default off), and whether ListenBrainz is set up."""
    return {"enabled": scrobble.enabled(store), "configured": scrobble.credentials_from_env().ready}


@router.put("/api/radio/scrobbling")
def radio_set_scrobbling(payload: dict, store=Depends(get_store)):
    on = payload.get("enabled")
    if not isinstance(on, bool):
        raise HTTPException(status_code=400, detail="enabled must be true or false")
    creds = scrobble.credentials_from_env()
    try:
        scrobble.set_enabled(store, creds, on)
    except scrobble.ScrobbleError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"enabled": on, "configured": creds.ready}


@router.post("/api/radio/plays/{play_id}/love")
def radio_love(play_id: int, store=Depends(get_store)):
    """Love a logged song on ListenBrainz. An explicit request, so it works whether or not scrobbling is on."""
    try:
        scrobble.love(store, play_id, creds=scrobble.credentials_from_env())
    except LookupError:
        raise HTTPException(status_code=404, detail="No such song in the radio log.")
    except scrobble.ScrobbleError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except scrobble.ScrobbleFailed as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True, "loved": True}


@router.get("/radio/stream/{token}")
async def radio_stream(token: str, request: Request, store=Depends(get_store)):
    """The relay a station's Navidrome address points at. The token is the credential: Subsonic
    clients cannot send the web session cookie, so this path is public to the login gate."""
    station = store.station_by_token(token)
    if station is None:
        raise HTTPException(status_code=404, detail="Unknown radio stream.")
    wants_metadata = request.headers.get("icy-metadata") == "1"
    public_stream = store.get_setting("explore_stream:" + station["station_id"]) == station["original_url"]
    client = _public_client() if public_stream else client_factory(
        timeout=_UPSTREAM_TIMEOUT, follow_redirects=True, max_redirects=5)
    try:
        if public_stream:
            upstream = await _public_stream(client, station["original_url"])
        else:
            upstream = await client.send(
                client.build_request("GET", station["original_url"], headers=relay.UPSTREAM_REQUEST_HEADERS),
                stream=True)
    except Exception:
        await client.aclose()
        radio_now.NOW.mark_unreachable(station["station_id"])
        raise HTTPException(status_code=502, detail="The station is unreachable.")
    content_type = upstream.headers.get("content-type", "")
    if upstream.status_code != 200 or not relay.stream_is_audio(content_type):
        await upstream.aclose()
        await client.aclose()
        radio_now.NOW.mark_unreachable(station["station_id"])
        raise HTTPException(status_code=502, detail="The station did not return an audio stream.")

    metaint = relay.metaint_of(upstream.headers)
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if upstream.headers.get("icy-name"):
        headers["icy-name"] = upstream.headers["icy-name"]
    if wants_metadata and metaint:
        headers["icy-metaint"] = str(metaint)
    tracker = ListenTracker(store, station["station_id"], station["name"],
                            holder=radio_now.NOW, has_metadata=bool(metaint),
                            on_logged=lambda play_id: _scrobble_in_background(store, play_id))
    station_id = station["station_id"]
    feed_spec: metadata_feed.FeedSpec | None = None
    feed_spec_resolved = False
    poll_task: asyncio.Task | None = None

    def _poll_once() -> None:
        nonlocal feed_spec, feed_spec_resolved
        if not feed_spec_resolved:
            feed_spec = _resolve_feed_spec(
                store,
                station_id,
                station["original_url"],
                homepage_url=station.get("homepage_url"),
                station_name=station.get("name"),
            )
            feed_spec_resolved = True
        if feed_spec is not None:
            FEED_POLLER.poll_if_due(station_id, feed_spec, store=store)

    async def poll_external():
        nonlocal poll_task
        FEED_POLLER.touch(station_id)
        needs_poll = (not feed_spec_resolved) or (
            feed_spec is not None and FEED_POLLER.is_due(station_id, feed_spec)
        )
        if needs_poll and (poll_task is None or poll_task.done()):
            poll_task = asyncio.create_task(run_in_threadpool(_poll_once))
        return FEED_POLLER.cached(station_id)

    async def body():
        try:
            async for chunk in relay.relay_body(
                upstream, metaint, wants_metadata, tracker,
                external_poll=poll_external,
            ):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(body(), media_type=content_type, headers=headers)


directory = explore.Directory(httpx.Client(trust_env=False))
preview_tokens = explore_station.PreviewTokens()


def _directory_call(action, *args, **kwargs):
    try:
        return action(*args, **kwargs)
    except LookupError as exc:
        raise HTTPException(404, "Unknown directory station.") from exc
    except (httpx.HTTPError, ValueError, RuntimeError) as exc:
        raise HTTPException(502, "Could not reach Radio Browser.") from exc


def _mark_owned(items, owned):
    for item in items:
        row = _directory_call(directory.lookup, item["stationuuid"])
        station = explore_station.match(row, owned)
        item.update(already_added=bool(station), owned_station_id=station["id"] if station else None)


@router.get("/api/radio/explore/hub")
def explore_hub(librarian=Depends(get_librarian), store=Depends(get_store)):
    hub = _directory_call(directory.hub)
    owned = _station_call(lambda: stations.list_stations(librarian.api_call, store))
    _mark_owned(hub["trending"] + hub["high_bitrate"], owned)
    return hub


@router.get("/api/radio/explore/facets")
def explore_facets():
    return _directory_call(directory.facets)


@router.get("/api/radio/explore/search")
def explore_search(q: str = "", tag: str = "", country_code: str = "", language: str = "",
                   bitrate_min: int = 0, relay_ready: bool = True,
                   sort: Literal["trend", "votes", "clicks", "bitrate", "name", "random"] = "trend",
                   limit: int = Query(30, ge=1, le=50), offset: int = Query(0, ge=0),
                   librarian=Depends(get_librarian), store=Depends(get_store)):
    if bitrate_min not in (0, 128, 192):
        raise HTTPException(422, "Unsupported minimum bitrate.")
    page = _directory_call(directory.search, q=q, tag=tag, country_code=country_code,
                           language=language, bitrate_min=bitrate_min, relay_ready=relay_ready,
                           sort=sort, limit=limit, offset=offset)
    _mark_owned(page["items"], _station_call(lambda: stations.list_stations(librarian.api_call, store)))
    return page


@router.get("/api/radio/explore/logo/{stationuuid}")
def explore_logo(stationuuid: UUID, librarian=Depends(get_librarian)):
    data, kind = _directory_call(explore_station.logo, directory, str(stationuuid), librarian.DATA_DIR)
    return Response(data, media_type=kind, headers={"Cache-Control": LOGO_CACHE_CONTROL})


class PreviewRequest(BaseModel):
    stationuuid: UUID


class AddRequest(PreviewRequest):
    enable_relay: bool = True
    auto_tag: bool = True
    tags: list[str] = Field(default_factory=list)


def _checked_station(uid):
    row = _directory_call(directory.lookup, str(uid))
    try:
        safe_fetch.check_url(explore_station.stream_url(row))
    except (ValueError, safe_fetch.FetchFailed) as exc:
        raise HTTPException(400, "Station has no usable public stream address.") from exc
    return row


@router.post("/api/radio/explore/preview")
def explore_preview(payload: PreviewRequest, background: BackgroundTasks):
    row = _checked_station(payload.stationuuid)
    uid = str(payload.stationuuid)
    token = preview_tokens.issue(uid, explore_station.stream_url(row))
    background.add_task(directory.click, uid)
    return dict(preview_url=f"/radio/preview/{token}", stationuuid=uid)


@router.post("/api/radio/explore/add")
def explore_add(payload: AddRequest, librarian=Depends(get_librarian), store=Depends(get_store)):
    row = _checked_station(payload.stationuuid)
    auto = explore.normalize_tags(row.get("tags")) if payload.auto_tag else []
    tags = _station_call(lambda: stations.clean_tags(auto + payload.tags))
    with _STATION_WRITE_LOCK:
        return _station_call(lambda: explore_station.add(librarian.api_call, store, row, tags, payload.enable_relay))


async def _public_stream(client, url):
    for _ in range(safe_fetch.MAX_REDIRECTS + 1):
        target = httpx.URL(url)
        address = await run_in_threadpool(safe_fetch.check_url, str(target))
        request = httpx.Request("GET", target.copy_with(host=address),
                                headers={**relay.UPSTREAM_REQUEST_HEADERS,
                                         "Host": target.netloc.decode("ascii")},
                                extensions={"sni_hostname": target.raw_host.decode("ascii")})
        upstream = await client.send(request, stream=True)
        if upstream.status_code not in safe_fetch.REDIRECT_STATUSES:
            return upstream
        await upstream.aclose()
        url = urljoin(url, upstream.headers["location"])
    raise ValueError("Too many redirects")


def _public_client():
    return client_factory(timeout=_UPSTREAM_TIMEOUT, follow_redirects=False, trust_env=False,
                          limits=httpx.Limits(max_keepalive_connections=0))


@router.get("/radio/preview/{token}")
async def play_preview(token: str):
    url = preview_tokens.resolve(token)
    if url is None:
        raise HTTPException(404, "Unknown or expired preview.")
    client = _public_client()
    try:
        upstream = await _public_stream(client, url)
        kind = upstream.headers.get("content-type", "")
        if upstream.status_code != 200 or not relay.stream_is_audio(kind):
            await upstream.aclose()
            raise ValueError("Invalid stream")
    except (KeyError, ValueError, httpx.HTTPError, safe_fetch.FetchFailed) as exc:
        await client.aclose()
        raise HTTPException(502, "Could not connect to this stream.") from exc

    interval = relay.metaint_of(upstream.headers)

    async def audio():
        parser = IcyParser(interval) if interval else None
        try:
            async for chunk in upstream.aiter_raw():
                if parser is None:
                    yield chunk
                else:
                    for event, data in parser.feed(chunk):
                        if event == "audio":
                            yield data
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(audio(), media_type=kind, headers={
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "X-Discair-Icy-Metaint": str(int(bool(interval)))})
