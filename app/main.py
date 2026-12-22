import hmac
import json
import os
import secrets
import time
from html import escape
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.api.dependencies import get_librarian
from app.api.settings import router as settings_router
from app.api.auth import (
    AUTH_LOCK, _LOGIN_ATTEMPTS, _LOGIN_MAX_ATTEMPTS,
    create_auth_router,
)
from app.security.auth import (
    AUTH_COOKIE_NAME,
    AUTH_PASSWORD_ITERATIONS,
    AUTH_SESSION_SECONDS,
    load_auth_secret,
    make_session_token as _make_session_token_impl,
    password_digest as _password_digest,
    session_username as _session_username_impl,
    valid_auth_password as _valid_auth_password,
    valid_auth_username as _valid_auth_username,
)
from app.api.acquisitions import router as acquisitions_router
from app.api.discovery import router as discovery_router
from app.api.capabilities import router as capabilities_router
from app.api.feedback import router as feedback_router
from app.api.smart_playlists import router as smart_playlists_router
from app.api.docker_update import router as docker_update_router
from app.api.diagnostics import router as diagnostics_router
from app.api.artist_insights import router as artist_insights_router
from app.api.insights import router as insights_router
from app.api.paths_warm import router as paths_warm_router
from app.api.popularity import router as popularity_router
from app.api.taste_playlist import router as taste_playlist_router
from app.api.taste_refresh import router as taste_refresh_router
from app.api.insight_lens_status import router as insight_lens_status_router
from app.api.knowledge import router as knowledge_router
from app.api.knowledge_update import router as knowledge_update_router
from app.api.waveform import router as waveform_router
from app.api.sonic import router as sonic_router
from app.api.album_marks import router as album_marks_router
from app.api.song_favourite import router as song_favourite_router
from app.api.library import router as library_router
from app.api.library_shuffle import router as library_shuffle_router
from app.api.library_summary import router as library_summary_router
from app.api.artist_radio import router as artist_radio_router
from app.api.lb_radio import router as lb_radio_router
from app.api.fresh_releases import router as fresh_releases_router
from app.api.cover_color import router as cover_color_router
from app.api.radio_mixes import router as radio_mixes_router
from app.api.playlist_inbox import router as playlist_inbox_router
from app.api.playlists import router as playlists_router
from app.api.owned_artwork import router as owned_artwork_router
from app.api.artwork import router as artwork_router
from app.api.radio import router as radio_router
from app.api.search import router as search_router
from app.api.http_cache import add_cache_headers
from app.api.metadata import router as metadata_router
from app.api.metadata_edit import router as metadata_edit_router
from app.services import persistent_metadata
from app.api.dashboard import router as dashboard_router
from app.api.pages import create_pages_router
from app.security.app_login_middleware import create_app_login_middleware
from app.security.auth_cookie import set_auth_cookie as _set_auth_cookie_impl
from app.security.auth_configuration import auth_is_configured
from app.security.auth_secret import AuthSecretProvider
from app.security.auth_settings import AuthSettingsReader



app = FastAPI(
    title="Discair",
    description="A read-only web interface for your music library.",
    version="0.1.0",
)

def _bump_discogs_generation_at_startup(librarian):
    """Separate Discogs cache entries written under an earlier DISCOGS_TOKEN value (contract 5.2)."""
    import os

    from settings.service import bump_discogs_generation_for_environment

    bump_discogs_generation_for_environment(
        librarian._discovery_settings_read, librarian._discovery_settings_write, os.environ
    )


@app.on_event("startup")
def _install_runtime_metrics():
    """Count provider gate slots and store opens for GET /api/diagnostics/runtime."""
    from app.services import runtime_metrics

    runtime_metrics.install()


@app.on_event("startup")
def _prepare_knowledge_store():
    """Migrate the knowledge store once, so request handlers open it read-only or write-only (no migration)."""
    import logging

    from app.api.insights import STORE_FILE
    from intelligence.store import ensure_store

    from discovery import refresh_guard

    try:
        ensure_store(get_librarian().DATA_DIR / STORE_FILE)
        # List refreshes this process left running when it stopped are over (efficiency W3).
        refresh_guard.recover_process(get_librarian().DATA_DIR / STORE_FILE, "web")
    except Exception:
        logging.getLogger(__name__).exception("Could not prepare the knowledge store")


@app.on_event("startup")
def _install_library_resync():
    """Resync the library copy shortly after each import (setting ``library_resync_after_import``)."""
    from app import library_resync

    library_resync.install(get_librarian)


@app.on_event("startup")
def _discovery_startup():
    """Bump the Discogs generation and start the owned-index warm-up. Starts no periodic work.

    The discovery list and lens list refreshes run in the worker (efficiency W3), the similar-artist
    precompute too (W2). The warm-up is one background build, so the first search does not wait for it.
    """
    import logging

    from app.api.search import owned_view

    librarian = get_librarian()
    try:
        _bump_discogs_generation_at_startup(librarian)
    except Exception as exc:
        logging.getLogger(__name__).error("Discogs generation bump failed (%s)", type(exc).__name__)
    try:
        owned_view(librarian)
    except Exception:
        pass    # a warm-up only: the first search starts the build again

_APP_ROOT = Path(__file__).resolve().parent.parent
_STATIC_DIR = _APP_ROOT / "static"
_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


# Authentication settings remain in the existing persistent settings store.

_AUTH_SECRET = None  # Retained as a compatibility seam for auth integration tests.
_AUTH_SECRET_PROVIDER = AuthSecretProvider(
    data_dir_getter=lambda: get_librarian().DATA_DIR,
    secret_loader=load_auth_secret,
)


def _auth_secret():
    """Load the persistent signing key only when an auth operation needs it."""
    global _AUTH_SECRET
    if _AUTH_SECRET is None:
        _AUTH_SECRET = _AUTH_SECRET_PROVIDER.get()
    return _AUTH_SECRET


_AUTH_SETTINGS_READER = AuthSettingsReader(
    settings_getter=lambda: get_librarian()._discovery_settings_read(),
)


def _auth_settings():
    return _AUTH_SETTINGS_READER.get()


def _auth_configured():
    return auth_is_configured(_auth_settings())


def _make_session_token(username, now=None):
    return _make_session_token_impl(username, _auth_secret(), now=now)


def _session_username(token, now=None):
    return _session_username_impl(token, _auth_secret(), _auth_settings, now=now)


def _set_auth_cookie(response, request, username):
    _set_auth_cookie_impl(
        response,
        request,
        username,
        make_session_token=_make_session_token,
        cookie_name=AUTH_COOKIE_NAME,
        max_age=AUTH_SESSION_SECONDS,
    )


app.middleware("http")(create_app_login_middleware(
    auth_configured=_auth_configured,
    session_username=lambda token: _session_username(token),
    cookie_name=AUTH_COOKIE_NAME,
))



@app.middleware("http")
async def server_timing_header(request, call_next):
    """Report how long the server spent on an API request, so a slow request can be told apart
    from one that waited in the browser's connection queue (read from the resource timing
    entry's `serverTiming`)."""
    started = time.perf_counter()
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - started) * 1000:.0f}"
    return response


LOGIN_PAGE = (_TEMPLATE_DIR / "login.html").read_text(encoding="utf-8")


app.include_router(create_auth_router(
    settings_read=_auth_settings,
    settings_write=lambda values: get_librarian()._discovery_settings_write(values),
    auth_configured=_auth_configured,
    session_username=lambda token: _session_username(token),
    set_auth_cookie=_set_auth_cookie,
    valid_username=_valid_auth_username,
    valid_password=_valid_auth_password,
    password_digest=lambda password, salt: _password_digest(password, salt),
    cookie_name=AUTH_COOKIE_NAME,
    login_page_html=LOGIN_PAGE,
))
app.include_router(settings_router)
app.include_router(acquisitions_router)
app.include_router(lb_radio_router)
app.include_router(fresh_releases_router)
app.include_router(cover_color_router)
app.include_router(radio_mixes_router)
app.include_router(discovery_router)
app.include_router(search_router)
app.include_router(library_router)
app.include_router(album_marks_router)
app.include_router(song_favourite_router)
app.include_router(library_summary_router)
app.include_router(library_shuffle_router)
app.include_router(playlist_inbox_router)
app.include_router(artist_radio_router)
app.include_router(feedback_router)
app.include_router(smart_playlists_router)
app.include_router(taste_playlist_router)
app.include_router(playlists_router)
app.include_router(insights_router)
app.include_router(artist_insights_router)
app.include_router(diagnostics_router)
app.include_router(docker_update_router)
app.include_router(popularity_router)
app.include_router(taste_refresh_router)
app.include_router(insight_lens_status_router)
app.include_router(paths_warm_router)
app.include_router(knowledge_router)
app.include_router(knowledge_update_router)
app.include_router(sonic_router)
app.include_router(waveform_router)
app.include_router(capabilities_router)
app.include_router(owned_artwork_router)
app.include_router(artwork_router)
app.middleware("http")(add_cache_headers)
app.include_router(metadata_router)
app.include_router(metadata_edit_router)
persistent_metadata.attach(
    lambda key, ttl: get_librarian()._metadata_cache_get(key, ttl),
    lambda key, value: get_librarian()._metadata_cache_set(key, value),
    # Efficiency K2: ages for stale-while-revalidate, read from the same store.
    get_with_age=lambda key, max_age: get_librarian()._metadata_cache.get_with_age(key, max_age),
)
app.include_router(dashboard_router)
app.include_router(radio_router)

from app.version import app_version

PAGE = (_TEMPLATE_DIR / "index.html").read_text(encoding="utf-8").replace("__APP_VERSION__", escape(app_version()))
app.include_router(create_pages_router(
    page_html=PAGE,
    cassette_icon_path=_APP_ROOT / "cassette.png",
))
