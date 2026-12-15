"""The FastAPI app: startup (repo, packs, index, app.db, job runner), security headers,
static files and the routes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ocrwiki.ai.provider import Provider, provider_for
from ocrwiki.appdb import AppDB
from ocrwiki.auth import LoginLimiter, ensure_setup_token
from ocrwiki.config import Settings
from ocrwiki.datarepo.bootstrap import bootstrap
from ocrwiki.index import Index
from ocrwiki.jobs import JobRunner
from ocrwiki.proposals.apply import RepoContext
from ocrwiki.state import AppState
from ocrwiki.web.deps import (
    CsrfFailed,
    CurrentUser,
    LoginRequired,
    csrf_protect,
    load_packs,
    redirect,
    render,
    startup_index,
    templates,
)
from ocrwiki.web.flash import flash_message
from ocrwiki.web.routes import auth, edit, files, home, ingest, ledger, review, subjects

log = logging.getLogger(__name__)

# the ?approved=/?kept= notice that _flash.html shows
templates.env.globals["flash_message"] = flash_message

STATIC_DIR = Path(__file__).parent / "static"
SHUTDOWN_JOB_WAIT_S = 10
USER_MAX_FAILURES = 25
CSRF_MESSAGE = "CSRF token missing or invalid."
CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": CSP,
}


class SecurityHeaders:
    """Adds SECURITY_HEADERS to every HTTP response (static files and errors too)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    # a route may set a stricter value of its own (served files do)
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(
    settings: Settings, provider_factory: Callable[[], Provider] | None = None
) -> FastAPI:
    """Build the app. The provider factory is called per job, so a missing API key
    fails jobs, not startup."""
    factory = provider_factory or (lambda: provider_for(settings))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        repo = bootstrap(settings)
        packs = load_packs(app, settings)
        index = Index(settings.index_db_path)
        db = AppDB(settings.app_db_path)
        db.migrate()
        ctx = RepoContext(repo=repo, settings=settings, packs=packs, index=index)
        state = AppState(settings=settings, db=db, ctx=ctx, provider_factory=factory)
        app.state.ocr = state
        # undo (or finish) an interrupted approval and requeue interrupted jobs first,
        # so the index is built from the recovered tree; all before serving requests
        state.startup_recovery()
        app.state.index_errors = startup_index(index, settings.data_dir, packs)
        token = ensure_setup_token(db)
        if token:
            log.warning("Setup token: %s  (open /setup)", token)
        runner = JobRunner(state)
        app.state.runner = runner
        runner.start()
        try:
            yield
        finally:
            await runner.stop()
            await _close_db_when_idle(state)

    app = FastAPI(
        lifespan=lifespan,
        dependencies=[Depends(csrf_protect)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # per (username, client ip), plus a per-username cap a rotating client ip can't dodge
    app.state.login_limiter = LoginLimiter()
    app.state.user_login_limiter = LoginLimiter(max_failures=USER_MAX_FAILURES)
    app.state.pack_errors = []
    app.state.index_errors = []
    app.add_middleware(SecurityHeaders)

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired) -> Response:
        return redirect(request, exc.location)

    @app.exception_handler(CsrfFailed)
    async def _csrf_failed(request: Request, exc: CsrfFailed) -> Response:
        if request.headers.get("HX-Request"):
            return PlainTextResponse(CSRF_MESSAGE, status_code=403)
        message = f"{CSRF_MESSAGE} Reload the page and try again."
        context = {"title": "Forbidden", "message": message}
        return render(request, "error.html", context, status_code=403)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        # browsers get the error page, HTMX the bare detail, other clients FastAPI's JSON
        if exc.status_code < 400:
            return await http_exception_handler(request, exc)
        detail = str(exc.detail)
        if request.headers.get("HX-Request"):
            return PlainTextResponse(detail, status_code=exc.status_code,
                                     headers=exc.headers)
        if "text/html" in request.headers.get("accept", ""):
            context = {"title": _phrase(exc.status_code), "message": detail}
            response = render(request, "error.html", context, status_code=exc.status_code)
            response.headers.update(exc.headers or {})
            return response
        return await http_exception_handler(request, exc)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(auth.router)
    app.include_router(subjects.router)
    app.include_router(ledger.router)
    app.include_router(files.router)
    app.include_router(home.router)
    app.include_router(ingest.router)
    app.include_router(review.router)
    app.include_router(edit.router)

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> str:
        return "ok"

    @app.get("/")
    def home_menu(request: Request, user: CurrentUser) -> Response:
        return render(request, "home.html")

    return app


def _phrase(status_code: int) -> str:
    try:
        return HTTPStatus(status_code).phrase
    except ValueError:
        return "Error"


async def _close_db_when_idle(state: AppState) -> None:
    """Close app.db once no job thread is writing to it; if a job is still running
    after a short wait, leave the connection open for that thread."""
    got = await asyncio.to_thread(state.job_lock.acquire, True, SHUTDOWN_JOB_WAIT_S)
    if not got:
        log.warning("a job is still running at shutdown; it will be requeued at next start")
        return
    try:
        state.db.close()
    finally:
        state.job_lock.release()
