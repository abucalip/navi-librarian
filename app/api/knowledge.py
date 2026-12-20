"""Knowledge page routes (Server V2 Phase 4, docs/contracts/SERVER_V2_CONTRACT.md).

HTTP adapters only: every body comes from ``intelligence.knowledge.KnowledgeReader`` (dossier,
person, label, work, place and event pages), which reads the Server V2 SQLite file (D-026) and nothing else.
Work pages can add optional DiArMaqAr data after the knowledge-store read. An entity the store does not know answers
``404``; a store with no MusicBrainz slice loaded still answers for known entities and says so in
the page's own coverage field.
"""
from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.dependencies import get_librarian
from app.api.insights import STORE_FILE
from discovery.library_snapshot import AlbumInventorySnapshot
from intelligence.graph import Limits
from intelligence.graph.paths import PATH_KINDS
from intelligence.knowledge import KnowledgeReader
from intelligence.insights import album_to_record
from intelligence.knowledge.path_pages import gaps_page, path_page
from integrations.diarmaqar import explicit_maqam, read_maqam_card
from intelligence.store import open_readonly, open_writer
from settings.service import navidrome_generation

router = APIRouter()

MAX_LIMIT = 500
ALBUM_TYPES = ("release", "release_group")
PERSON_TYPES = ("artist", "person", "group")
GAPS_KIND = "album_gaps"


MAX_DEPTH = 3
DIRECTIONS = ("out", "in", "both")


def _read(librarian, call):
    """Run ``call(reader)`` against the store; unknown entity is 404, any other failure 502."""
    try:
        db = open_readonly(librarian.DATA_DIR / STORE_FILE)
        try:
            page = call(KnowledgeReader(db, cache_get=getattr(librarian, "_metadata_cache_get", None)))
        finally:
            db.close()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read the knowledge store.")
    if page is None:
        raise HTTPException(status_code=404, detail="Unknown entity.")
    return page


def _need_id(mbid, navidrome_id=None):
    if not mbid and not navidrome_id:
        raise HTTPException(status_code=400, detail="give an mbid or a navidrome_id")


@router.get("/api/knowledge/album")
def album(mbid: str | None = None, navidrome_id: str | None = None,
          type: str = Query("release"), limit: int = Query(100, ge=1, le=MAX_LIMIT),
          librarian=Depends(get_librarian)):
    _need_id(mbid, navidrome_id)
    if type not in ALBUM_TYPES:
        raise HTTPException(status_code=400, detail=f"type must be one of {', '.join(ALBUM_TYPES)}")
    return _read(librarian, lambda r: r.album_dossier(mbid=mbid, navidrome_id=navidrome_id, type=type, limit=limit))


@router.get("/api/knowledge/person")
def person(mbid: str | None = None, navidrome_id: str | None = None,
           type: str = Query("artist"), limit: int = Query(200, ge=1, le=MAX_LIMIT),
           librarian=Depends(get_librarian)):
    _need_id(mbid, navidrome_id)
    if type not in PERSON_TYPES:
        raise HTTPException(status_code=400, detail=f"type must be one of {', '.join(PERSON_TYPES)}")
    return _read(librarian, lambda r: r.person_page(mbid=mbid, navidrome_id=navidrome_id, type=type, limit=limit))


@router.get("/api/knowledge/label")
def label(mbid: str, limit: int = Query(200, ge=1, le=MAX_LIMIT), librarian=Depends(get_librarian)):
    return _read(librarian, lambda r: r.label_page(mbid=mbid, limit=limit))


def work_maqam(page, data_dir):
    """Look up explicitly labeled maqām titles and aliases after the store read."""
    labels = [page["work"]["canonical_name"], *(alias["alias"] for alias in page["aliases"])]
    return read_maqam_card(data_dir, [label for label in labels if label and explicit_maqam(label)])


@router.get("/api/knowledge/work")
def work(mbid: str, limit: int = Query(200, ge=1, le=MAX_LIMIT), librarian=Depends(get_librarian)):
    generation = navidrome_generation(librarian._discovery_settings_read)
    page = _read(librarian, lambda r: r.work_page(mbid=mbid, limit=limit, generation=generation))
    maqam_info = work_maqam(page, librarian.DATA_DIR)
    if maqam_info:
        page["maqam_info"] = maqam_info
    return page


@router.get("/api/knowledge/place")
def place(mbid: str, limit: int = Query(200, ge=1, le=MAX_LIMIT), librarian=Depends(get_librarian)):
    return _read(librarian, lambda r: r.place_page(mbid=mbid, limit=limit))


@router.get("/api/knowledge/atlas")
def atlas(limit: int = Query(500, ge=1, le=2000), librarian=Depends(get_librarian)):
    return _read(librarian, lambda r: r.atlas_page(limit=limit))


@router.get("/api/knowledge/timeline")
def timeline(mbid: str | None = None, navidrome_id: str | None = None,
             type: str = Query("artist"), limit: int = Query(200, ge=1, le=MAX_LIMIT),
             librarian=Depends(get_librarian)):
    _need_id(mbid, navidrome_id)
    if type not in PERSON_TYPES:
        raise HTTPException(status_code=400, detail=f"type must be one of {', '.join(PERSON_TYPES)}")
    return _read(librarian, lambda r: r.timeline_page(mbid=mbid, navidrome_id=navidrome_id, type=type, limit=limit))


@router.get("/api/knowledge/event")
def event(mbid: str, limit: int = Query(200, ge=1, le=MAX_LIMIT), librarian=Depends(get_librarian)):
    return _read(librarian, lambda r: r.event_page(mbid=mbid, limit=limit))


@router.get("/api/knowledge/recording-works")
def recording_works(mbid: str | None = None, navidrome_id: str | None = None,
                    limit: int = Query(50, ge=1, le=MAX_LIMIT), librarian=Depends(get_librarian)):
    _need_id(mbid, navidrome_id)
    return _read(librarian, lambda r: r.works_of_recording(mbid=mbid, navidrome_id=navidrome_id, limit=limit))


@router.get("/api/knowledge/song-facts")
def song_facts(mbid: str | None = None, navidrome_id: str | None = None, album_mbid: str | None = None,
               album_type: str = Query("release"), artist_mbid: str | None = None, artist_type: str = Query("artist"),
               limit: int = Query(200, ge=1, le=MAX_LIMIT), librarian=Depends(get_librarian)):
    """One-line facts for the song that is playing, its album and its artist (store only, each with its source)."""
    _need_id(mbid, navidrome_id)
    if album_type not in ALBUM_TYPES:
        raise HTTPException(status_code=400, detail=f"album_type must be one of {', '.join(ALBUM_TYPES)}")
    if artist_type not in PERSON_TYPES:
        raise HTTPException(status_code=400, detail=f"artist_type must be one of {', '.join(PERSON_TYPES)}")
    return _read(librarian, lambda r: r.song_facts(mbid=mbid, navidrome_id=navidrome_id, album_mbid=album_mbid,
                                                    album_type=album_type, artist_mbid=artist_mbid,
                                                    artist_type=artist_type, limit=limit))


@router.get("/api/knowledge/connections")
def connections(mbid: str | None = None, navidrome_id: str | None = None, type: str | None = None,
                credits_only: bool = False, relation: list[str] | None = Query(None),
                direction: str = Query("both"), depth: int = Query(1, ge=1, le=MAX_DEPTH),
                limit: int = Query(50, ge=1, le=MAX_LIMIT), cursor: str | None = None,
                collapse_tracks: bool = False, include_graph: bool = False, librarian=Depends(get_librarian)):
    """Bounded walk (depth, rows, time) from one entity, paged with an opaque cursor.

    ``include_graph=true`` adds ``edges``, ``album_dates`` and ``graph_coverage`` for the nodes of the page.
    """
    _need_id(mbid, navidrome_id)
    if direction not in DIRECTIONS:
        raise HTTPException(status_code=400, detail=f"direction must be one of {', '.join(DIRECTIONS)}")
    if not type:
        raise HTTPException(status_code=400, detail="give the entity type")
    limits = Limits(max_depth=depth, max_rows=MAX_LIMIT, page_size=limit)
    return _read(librarian, lambda r: r.connections_page(
        mbid=mbid, navidrome_id=navidrome_id, type=type, credits_only=credits_only, relations=relation,
        direction=direction, limits=limits, cursor=cursor, collapse_tracks=collapse_tracks,
        include_graph=include_graph))


# Album inventory for the gaps path: re-paged when the scan marker changes or after 5 minutes (play data).
_INVENTORY = AlbumInventorySnapshot()


def _play_records(librarian):
    """Album play records from Navidrome, or None when they cannot be read (the path then says so)."""
    try:
        albums = _INVENTORY.get(librarian.api_call, librarian.items)
    except Exception:
        return None
    return [r for r in (album_to_record(a) for a in albums) if r is not None]


@router.get("/api/knowledge/paths")
def paths(kind: str, mbid: str | None = None, navidrome_id: str | None = None, type: str | None = None,
          librarian=Depends(get_librarian)):
    """Discovery path from one artist or album: ordered stops, each with its reasons and evidence (built on demand, cached)."""
    _need_id(mbid, navidrome_id)
    if not type:
        raise HTTPException(status_code=400, detail="give the entity type")
    if type not in PERSON_TYPES + ALBUM_TYPES:
        raise HTTPException(status_code=400, detail=f"type must be one of {', '.join(PERSON_TYPES + ALBUM_TYPES)}")
    records = _play_records(librarian) if kind == GAPS_KIND else None
    try:
        # Reads use a read-only connection; a cache miss opens a writer just for the cache write.
        db = open_readonly(librarian.DATA_DIR / STORE_FILE)
        try:
            if kind == GAPS_KIND:
                page = gaps_page(db, records, mbid=mbid, navidrome_id=navidrome_id, type=type)
            else:
                page = path_page(db, kind=kind, mbid=mbid, navidrome_id=navidrome_id, type=type,
                                 save_db=lambda: open_writer(librarian.DATA_DIR / STORE_FILE))
        finally:
            db.close()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read the knowledge store.")
    if page is None:
        raise HTTPException(status_code=404, detail="Unknown entity.")
    return page
