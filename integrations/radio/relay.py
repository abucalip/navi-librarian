"""Relay one station stream to one client while reading its song titles."""
from __future__ import annotations

from integrations.radio.icy import IcyParser, split_artist_title, stream_title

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
    icy_title = None
    previous = None
    try:
        async for chunk in upstream.aiter_raw():
            events = parser.feed(chunk) if parser else ()
            for kind, data in events:
                if kind == "meta":
                    title = stream_title(data)
                    if title is not None:
                        icy_title = title
            track = await external_poll() if external_poll else None
            # Resolve once per change so cached artwork cannot roll back an ICY transition.
            if (icy_title, track) != previous:
                previous = (icy_title, track)
                artist, _ = split_artist_title(icy_title or "")
                if artist:
                    matches = track and icy_title.casefold() == track.raw_title.casefold()
                    tracker.set_title(
                        icy_title, source="icy",
                        cover_url=track.cover_url if matches else None,
                        album=track.album if matches else None,
                    )
                elif track:
                    tracker.set_title(
                        track.raw_title, source=track.source,
                        cover_url=track.cover_url, album=track.album,
                    )
                elif icy_title is not None:
                    tracker.set_title(icy_title, source="icy")
            tracker.tick()
            if parser is None or client_wants_metadata:
                yield chunk
            else:
                audio = b"".join(data for kind, data in events if kind == "audio")
                if audio:
                    yield audio
    finally:
        tracker.close()
