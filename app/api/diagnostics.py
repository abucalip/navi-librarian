"""Runtime diagnostics route (docs/plans/efficiency.md M1).

HTTP adapter only; counters live in ``app.services.runtime_metrics``. Read-only, and behind the same
login as every other ``/api/`` route (``app_login_middleware``). Reports this web process's counters and
the worker's last saved snapshot and each worker schedule entry's last run (``schedule``, efficiency W1) and the owned prefetch's last coverage
counts (``prefetch``, efficiency K3; null until it has run);
no provider call is made. ``/api/diagnostics/worker`` is the worker's live status (``app/services/worker_status.py``),
made to be read every few seconds while a screen shows it.
"""
from fastapi import APIRouter, Depends

from app.api.dependencies import get_librarian
from app.api.insights import STORE_FILE
from app import worker_schedule
from app.services import prefetch_state, runtime_metrics, worker_status
from integrations.provider_gate import default_gate
from intelligence.store import open_readonly

router = APIRouter()


@router.get("/api/diagnostics/runtime")
def runtime_diagnostics(librarian=Depends(get_librarian)):
    worker, schedule, prefetch = None, {}, None
    try:
        db = open_readonly(librarian.DATA_DIR / STORE_FILE)
        try:
            worker = runtime_metrics.load_worker_snapshot(db)
            schedule = worker_schedule.last_runs(db)
            prefetch = prefetch_state.read_coverage(db)
        finally:
            db.close()
    except Exception:
        worker, schedule, prefetch = None, {}, None
    return {"web": runtime_metrics.snapshot(), "worker": worker, "schedule": schedule, "prefetch": prefetch}


@router.get("/api/diagnostics/worker")
def worker_diagnostics(librarian=Depends(get_librarian)):
    worker_status.mark_watched(librarian.DATA_DIR)
    prefetch = None
    try:
        db = open_readonly(librarian.DATA_DIR / STORE_FILE)
        try:
            prefetch = prefetch_state.read_coverage(db)
        finally:
            db.close()
    except Exception:
        pass     # no store yet: the rest of the answer does not need it
    return worker_status.report(librarian.DATA_DIR, gate=default_gate(librarian.DATA_DIR).snapshot(), prefetch=prefetch)
