"""Authenticated browsing and editing of Navidrome playlists."""

from contextlib import contextmanager
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

from app.api.dependencies import get_librarian
from discovery.search.index import song_entry
from discovery.search.query import artwork_url, playback_fields
from integrations.navidrome.playlists import PlaylistClient, PlaylistProviderError

router = APIRouter(prefix="/api/playlists")
_write_lock = Lock()

PlaylistName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
TrackID = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S+$")]


class CreatePlaylist(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: PlaylistName
    track_ids: list[TrackID] = Field(default_factory=list)


class EditPlaylist(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: PlaylistName | None = None
    track_ids: list[TrackID] | None = None
    public: StrictBool | None = None

    @model_validator(mode="after")
    def validate_edit(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Supply a name, track_ids, public, or several of them.")
        return self


def playlist_client(librarian=Depends(get_librarian)):
    try:
        return PlaylistClient(librarian._navidrome_config())
    except ValueError as error:
        raise HTTPException(503, "Navidrome is not configured.") from error


@contextmanager
def _provider_call():
    try:
        yield
    except PlaylistProviderError as error:
        raise HTTPException(502, "Navidrome did not confirm the playlist operation.") from error


def _summary(playlist):
    return {
        "id": playlist.id,
        "name": playlist.name,
        "owner": playlist.owner,
        "comment": playlist.comment,
        "public": playlist.public,
        "track_count": playlist.song_count,
        "duration": playlist.duration,
        "changed": playlist.changed,
        "artwork_url": artwork_url(playlist.cover_id),
    }


def _detail(playlist):
    if playlist.song_count != len(playlist.entries):
        raise PlaylistProviderError("Navidrome did not return every playlist track.")
    tracks = []
    for entry in playlist.entries:
        song = song_entry(entry)
        tracks.append({
            **playback_fields(song),
            "id": song["id"],
            "title": song["name"],
            "artist": song["artist"],
            "album": song["album"],
            "album_id": song["album_id"] or None,
        })
    return {**_summary(playlist), "tracks": tracks}


def _get(client, playlist_id, *, write=False):
    playlist = client.get(playlist_id)
    if playlist is None:
        raise HTTPException(404, "Playlist not found.")
    if write and playlist.owner != client.owner:
        raise HTTPException(403, "Only the playlist owner can edit or delete it.")
    return playlist


def _confirm_tracks(playlist, track_ids):
    if playlist is None or playlist.song_ids != track_ids or playlist.song_count != len(track_ids):
        raise PlaylistProviderError("Navidrome did not confirm the requested track sequence.")


@router.get("")
def list_playlists(response: Response, client=Depends(playlist_client)):
    response.headers["Cache-Control"] = "no-store"
    with _provider_call():
        return {"items": [_summary(playlist) for playlist in client.list()]}


@router.get("/{playlist_id}")
def get_playlist(playlist_id: str, response: Response, client=Depends(playlist_client)):
    response.headers["Cache-Control"] = "no-store"
    with _provider_call():
        return _detail(_get(client, playlist_id))


@router.post("", status_code=201)
def create_playlist(body: CreatePlaylist, response: Response, client=Depends(playlist_client)):
    response.headers["Cache-Control"] = "no-store"
    track_ids = tuple(body.track_ids)
    with _write_lock, _provider_call():
        playlist = client.create(body.name, track_ids)
        _confirm_tracks(playlist, track_ids)
        return _detail(playlist)


@router.patch("/{playlist_id}")
def edit_playlist(playlist_id: str, body: EditPlaylist, response: Response, client=Depends(playlist_client)):
    response.headers["Cache-Control"] = "no-store"
    with _write_lock, _provider_call():
        playlist = _get(client, playlist_id, write=True)
        if body.track_ids is not None:
            track_ids = tuple(body.track_ids)
            if playlist.song_ids != track_ids or playlist.song_count != len(track_ids):
                playlist = client.replace(playlist, track_ids)
            _confirm_tracks(playlist, track_ids)
        if body.name is not None and body.name != playlist.name:
            client.rename(playlist_id, body.name)
            playlist = _get(client, playlist_id)
            if playlist.name != body.name:
                raise PlaylistProviderError("Navidrome did not confirm the playlist name.")
        if body.public is not None and body.public != playlist.public:
            client.set_public(playlist_id, body.public)
            playlist = _get(client, playlist_id)
            if playlist.public != body.public:
                raise PlaylistProviderError("Navidrome did not confirm who can see the playlist.")
        return _detail(playlist)


@router.delete("/{playlist_id}", status_code=204)
def delete_playlist(playlist_id: str, client=Depends(playlist_client)):
    with _write_lock, _provider_call():
        _get(client, playlist_id, write=True)
        client.delete(playlist_id)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
