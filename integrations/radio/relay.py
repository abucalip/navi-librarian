"""Relay one station stream to one client while reading its song titles."""
from __future__ import annotations

from integrations.radio.icy import IcyParser, stream_title

USER_AGENT = "Discair-Radio/1.0"
UPSTREAM_REQUEST_HEADERS = {"Icy-MetaData": "1", "User-Agent": USER_AGENT, "Accept": "*/*"}
# A playlist or web page is not a stream; relaying it would hand the client a broken station.
REFUSED_TYPES = ("text/", "application/vnd.apple.mpegurl", "application/x-mpegurl",
                 "audio/x-mpegurl", "audio/mpegurl", "audio/x-scpls", "application/pls")


def stream_is_audio(content_type: str) -> bool:
    kind = (content_type or "").split(";")[0].strip().lower()
    return bool(kind) and not kind.startswith(REFUSED_TYPES)


def metaint_of(headers) -> int:
    try:
        return max(int(headers.get("icy-metaint", "0")), 0)
    except ValueError:
        return 0


async def relay_body(upstream, metaint: int, client_wants_metadata: bool, tracker, external_poll=None):
    """Yield the bytes for the client; report every title that passes to ``tracker``.

    A client that asked for metadata gets the stream untouched. One that did not gets the
    audio only, since it would play the metadata blocks as noise.
    """
    parser = IcyParser(metaint) if metaint else None
    saw_icy_title = False
    last_external_title: str | None = None
    last_external_cover: str | None = None
    last_external_album: str | None = None
    try:
        async for chunk in upstream.aiter_raw():
            if parser is None:
                if external_poll is not None:
                    track = await external_poll()
                    if track is not None:
                        tracker.set_title(
                            track.raw_title,
                            source=track.source,
                            cover_url=track.cover_url,
                            album=track.album,
                        )
                tracker.tick()
                yield chunk
                continue
            events = parser.feed(chunk)
            for kind, data in events:
                if kind == "meta":
                    title = stream_title(data)
                    if title:
                        saw_icy_title = True
                        matches_external = (
                            last_external_title is not None
                            and title.casefold() == last_external_title.casefold()
                        )
                        cover = last_external_cover if matches_external else None
                        album = last_external_album if matches_external else None
                        tracker.set_title(title, source="icy", cover_url=cover, album=album)
                    else:
                        tracker.set_title(title)
            if external_poll is not None:
                track = await external_poll()
                if track is not None:
                    last_external_title = track.raw_title
                    last_external_cover = track.cover_url
                    last_external_album = track.album
                    if not saw_icy_title or track.cover_url or track.album:
                        tracker.set_title(
                            track.raw_title,
                            source=track.source,
                            cover_url=track.cover_url,
                            album=track.album,
                        )
            tracker.tick()
            if client_wants_metadata:
                yield chunk
            else:
                audio = b"".join(data for kind, data in events if kind == "audio")
                if audio:
                    yield audio
    finally:
        tracker.close()
