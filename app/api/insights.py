"""Insight card routes (Server V2 Phase 3, docs/contracts/SERVER_V2_CONTRACT.md).

HTTP adapters only: bodies come from ``intelligence.api.build_insights_body`` and the dismiss,
restore and accept actions are the existing service functions in ``intelligence.insights``.
Reads and writes touch only the dedicated Server V2 SQLite file (D-026); no provider traffic,
no ownership flags, no recommendation weights. A lens returns cards only when listed in the
``NAVI_INSIGHT_LENSES`` environment variable (comma separated lens kinds). All five lenses are on
when the variable is unset (owner decision, 2026-11-06, Phase 3 exit); setting it to an empty
string switches every lens off, and a list switches on only those kinds.
"""
import os
import threading

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.dashboard import _week_reader
from app.api.dependencies import get_librarian
from discovery.faded_favorites import (
    DEFAULT_LIMIT as FADED_DEFAULT_LIMIT,
    MAX_LIMIT as FADED_MAX_LIMIT,
    QUIET_DAYS as FADED_QUIET_DAYS,
    WINDOW_DAYS as FADED_WINDOW_DAYS,
    FadedFavoritesCache,
)
from intelligence.api import INSIGHTS_DEFAULT_LIMIT, INSIGHTS_MAX_LIMIT, build_insights_body, build_taste_body
from intelligence.insights import (
    accept_card, dismiss_anniversary, dismiss_blind_spot, dismiss_canon, dismiss_gem, dismiss_series,
    restore_anniversary, restore_blind_spot, restore_canon, restore_gem, restore_series, unaccept_card,
)
from intelligence.insights.anniversaries import CARD_KIND as ANNIVERSARY_KIND
from intelligence.insights.blind_spots import CARD_KIND as BLIND_SPOT_KIND
from intelligence.insights.forgotten_gems import CARD_KIND as GEM_KIND
from intelligence.insights.hidden_canon import CARD_KIND as CANON_KIND
from intelligence.insights.missing_roots import MissingRootsConfig, find_missing_roots
from intelligence.insights.series_completion import CARD_KIND as SERIES_KIND
from intelligence.store import open_readonly, open_writer

router = APIRouter()

STORE_FILE = "intelligence.sqlite3"
LENSES_ENV = "NAVI_INSIGHT_LENSES"
DEFAULT_LENSES = (GEM_KIND, BLIND_SPOT_KIND, SERIES_KIND, CANON_KIND, ANNIVERSARY_KIND)

def _set_key(key):
    """Blind-spot card keys are ``blind_spot:<set key>``; the service functions add that prefix themselves."""
    return key[len(BLIND_SPOT_KIND) + 1:] if key.startswith(BLIND_SPOT_KIND + ":") else key


_ACTIONS = {
    GEM_KIND: (dismiss_gem, restore_gem),
    BLIND_SPOT_KIND: (lambda db, key: dismiss_blind_spot(db, _set_key(key)),
                      lambda db, key: restore_blind_spot(db, _set_key(key))),
    SERIES_KIND: (dismiss_series, restore_series),
    CANON_KIND: (dismiss_canon, restore_canon),
    ANNIVERSARY_KIND: (dismiss_anniversary, restore_anniversary),
}
_LOCK = threading.Lock()
_FADED_FAVORITES = FadedFavoritesCache()


class CardKey(BaseModel):
    key: str


def enabled_lenses(environ=None):
    """Lens kinds switched on: all five when the variable is unset, else the listed ones (unknown names are ignored)."""
    raw = (os.environ if environ is None else environ).get(LENSES_ENV)
    if raw is None:
        return list(DEFAULT_LENSES)
    return [part.strip() for part in raw.split(",") if part.strip()]


def _store(librarian):
    return open_writer(librarian.DATA_DIR / STORE_FILE)


def _read_store(librarian):
    return open_readonly(librarian.DATA_DIR / STORE_FILE)


def _kind(kind):
    if kind not in _ACTIONS:
        raise HTTPException(status_code=404, detail="Unknown insight kind.")
    return kind


@router.get("/api/insights")
def insights(limit: int = INSIGHTS_DEFAULT_LIMIT, librarian=Depends(get_librarian)):
    if not 1 <= limit <= INSIGHTS_MAX_LIMIT:
        raise HTTPException(status_code=400, detail=f"limit must be between 1 and {INSIGHTS_MAX_LIMIT}")
    try:
        db = _read_store(librarian)
        try:
            return build_insights_body(db, enabled=enabled_lenses(), limit=limit)
        finally:
            db.close()
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read insights.")


@router.get("/api/insights/taste")
def insights_taste(librarian=Depends(get_librarian)):
    try:
        db = _read_store(librarian)
        try:
            return build_taste_body(db)
        finally:
            db.close()
    except Exception:
        raise HTTPException(status_code=502, detail="Could not read taste profiles.")


def _owned_view(librarian):
    from app.api.search import owned_view  # pylint: disable=import-outside-toplevel
    return owned_view(librarian)


@router.get("/api/insights/faded-favorites")
def insights_faded_favorites(limit: int = FADED_DEFAULT_LIMIT, librarian=Depends(get_librarian)):
    """True time-windowed heavy-rotation albums gone quiet (MacHome Slice 7)."""
    if not 1 <= limit <= FADED_MAX_LIMIT:
        raise HTTPException(status_code=400, detail=f"limit must be between 1 and {FADED_MAX_LIMIT}")
    view = _owned_view(librarian)
    if view.data is None:
        return {
            "items": [],
            "source": "library_unavailable",
            "window_days": FADED_WINDOW_DAYS,
            "quiet_days": FADED_QUIET_DAYS,
        }
    return _FADED_FAVORITES.response(_week_reader(librarian), view.data.albums, limit=limit)


def _change(librarian, kind, action):
    try:
        with _LOCK:
            db = _store(librarian)
            try:
                return {"changed": bool(action(db))}
            finally:
                db.close()
    except Exception:
        raise HTTPException(status_code=502, detail="Could not update insights.")


@router.get("/api/insights/missing-roots")
def missing_roots(min_influenced: int = 2, limit: int = 20, librarian=Depends(get_librarian)):
    """Unowned artists who influenced multiple artists in the owned library."""
    store_path = librarian.DATA_DIR / STORE_FILE
    if not store_path.exists():
        return {"cards": [], "total": 0}
    try:
        db = open_readonly(store_path)
        try:
            config = MissingRootsConfig(
                min_influenced_owned=max(1, min(min_influenced, 50)),
                limit=max(1, min(limit, INSIGHTS_MAX_LIMIT)),
            )
            cards = find_missing_roots(db, config=config)
            return {"cards": cards, "total": len(cards)}
        finally:
            db.close()
    except Exception:
        return {"cards": [], "total": 0}


@router.post("/api/insights/{kind}/dismiss")
def dismiss(kind: str, body: CardKey, librarian=Depends(get_librarian)):
    fn = _ACTIONS[_kind(kind)][0]
    return _change(librarian, kind, lambda db: fn(db, body.key))


@router.post("/api/insights/{kind}/restore")
def restore(kind: str, body: CardKey, librarian=Depends(get_librarian)):
    fn = _ACTIONS[_kind(kind)][1]
    return _change(librarian, kind, lambda db: fn(db, body.key))


@router.post("/api/insights/{kind}/accept")
def accept(kind: str, body: CardKey, librarian=Depends(get_librarian)):
    return _change(librarian, _kind(kind), lambda db: accept_card(db, kind, body.key))


@router.post("/api/insights/{kind}/unaccept")
def unaccept(kind: str, body: CardKey, librarian=Depends(get_librarian)):
    return _change(librarian, _kind(kind), lambda db: unaccept_card(db, kind, body.key))
