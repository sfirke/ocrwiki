"""Request dependencies and helpers shared by the web routes: the signed-in user,
CSRF checks, page rendering with the base context, and pack reloading."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import jinja2
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from ocrwiki.appdb import AppDB, User
from ocrwiki.auth import SESSION_DAYS, session_user
from ocrwiki.config import Settings
from ocrwiki.index import Index
from ocrwiki.packs.loader import PackSet
from ocrwiki.state import AppState

log = logging.getLogger(__name__)

SESSION_COOKIE = "ocrwiki_session"
SESSION_MAX_AGE = SESSION_DAYS * 24 * 3600
PRELOGIN_COOKIE = "ocrwiki_prelogin"
PRELOGIN_MAX_AGE = 3600
PRELOGIN_PATHS = frozenset({"/setup", "/login"})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
LAST_PUSH_KEY = "last_push"

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(env=jinja2.Environment(
    loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
    autoescape=jinja2.select_autoescape(["html"]),
))

_NO_SESSION = object()


class LoginRequired(Exception):
    """Raised by ``current_user``; the app turns it into a redirect to ``location``."""

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


def get_state(request: Request) -> AppState:
    return request.app.state.ocr


# -- sessions -------------------------------------------------------------------------
def _session(request: Request) -> tuple[User, str] | None:
    """The signed-in user and their session CSRF token (looked up once per request)."""
    cached = getattr(request.state, "auth", _NO_SESSION)
    if cached is not _NO_SESSION:
        return cached
    raw = request.cookies.get(SESSION_COOKIE)
    got = session_user(get_state(request).db, raw) if raw else None
    request.state.auth = got
    return got


def signed_in(request: Request) -> bool:
    return _session(request) is not None


def current_user(request: Request) -> User:
    got = _session(request)
    if got is not None:
        return got[0]
    no_user = get_state(request).db.user_count() == 0
    raise LoginRequired("/setup" if no_user else "/login")


CurrentUser = Annotated[User, Depends(current_user)]
"""Route parameter type for pages that need a signed-in user."""


def redirect(request: Request, location: str) -> Response:
    """A 303, or for an HTMX request an ``HX-Redirect`` so the whole page moves."""
    if request.headers.get("HX-Request"):
        return Response(status_code=200, headers={"HX-Redirect": location})
    return RedirectResponse(location, status_code=303)


def set_session_cookie(response: Response, settings: Settings, raw: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, raw, max_age=SESSION_MAX_AGE, path="/",
        secure=not settings.insecure_cookies, httponly=True, samesite="lax",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        SESSION_COOKIE, path="/", secure=not settings.insecure_cookies,
        httponly=True, samesite="lax",
    )


# -- CSRF -------------------------------------------------------------------------------
def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _prelogin_sig(secret_key: str, nonce: str) -> str:
    msg = b"ocrwiki-prelogin:" + nonce.encode()
    return hmac.new(secret_key.encode(), msg, hashlib.sha256).hexdigest()


def _prelogin_valid(secret_key: str, token: str) -> bool:
    nonce, _, sig = token.partition(".")
    return bool(nonce and sig) and _same(sig, _prelogin_sig(secret_key, nonce))


def prelogin_token(request: Request) -> tuple[str, bool]:
    """The double-submit token for the /setup and /login forms: the visitor's current
    one if it is valid, else a new one. Returns (token, is_new)."""
    secret = get_state(request).settings.secret_key
    current = request.cookies.get(PRELOGIN_COOKIE, "")
    if current and _prelogin_valid(secret, current):
        return current, False
    nonce = secrets.token_urlsafe(24)
    return f"{nonce}.{_prelogin_sig(secret, nonce)}", True


def set_prelogin_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        PRELOGIN_COOKIE, token, max_age=PRELOGIN_MAX_AGE, path="/",
        secure=not settings.insecure_cookies, httponly=True, samesite="lax",
    )


async def _sent_token(request: Request) -> str:
    header = request.headers.get(CSRF_HEADER)
    if header:
        return header
    ctype = request.headers.get("content-type", "")
    if ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        value = (await request.form()).get(CSRF_FIELD)
        if isinstance(value, str):
            return value
    return ""


async def csrf_protect(request: Request) -> None:
    """Every state-changing request needs a CSRF token (403 otherwise).

    The /setup and /login forms use a signed double-submit token (cookie + field);
    any other request from a signed-in session needs the session's token in the
    ``csrf_token`` field or the ``X-CSRF-Token`` header. A request without a
    session is left to ``current_user``, which redirects it to sign in.
    """
    if request.method in SAFE_METHODS:
        return
    if request.url.path in PRELOGIN_PATHS:
        cookie = request.cookies.get(PRELOGIN_COOKIE, "")
        sent = await _sent_token(request)
        secret = get_state(request).settings.secret_key
        if not (cookie and sent and _same(sent, cookie) and _prelogin_valid(secret, cookie)):
            raise HTTPException(403, "CSRF token missing or invalid")
        return
    got = _session(request)
    if got is None:
        return
    sent = await _sent_token(request)
    if not (sent and _same(sent, got[1])):
        raise HTTPException(403, "CSRF token missing or invalid")


# -- last push --------------------------------------------------------------------------
def record_push(db: AppDB, ok: bool, error: str | None) -> None:
    """Store the outcome of the last push in meta ``last_push`` as JSON
    ``{"ok": bool, "error": str | null, "at": iso}``."""
    at = datetime.now(UTC).isoformat(timespec="seconds")
    db.meta_set(LAST_PUSH_KEY, json.dumps({"ok": ok, "error": error, "at": at}))


def last_push(db: AppDB) -> dict[str, Any] | None:
    try:
        value = json.loads(db.meta_get(LAST_PUSH_KEY) or "null")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# -- rendering --------------------------------------------------------------------------
def banners(request: Request) -> list[str]:
    state = get_state(request)
    out: list[str] = []
    if not state.settings.data_remote:
        out.append("Not backed up: set DATA_REMOTE")
    push = last_push(state.db)
    if push is not None and push.get("ok") is False:
        out.append(f"Last push failed: {push.get('error') or 'unknown error'}")
    out.extend(f"Pack error: {e}" for e in request.app.state.pack_errors)
    return out


def base_context(request: Request) -> dict[str, Any]:
    got = _session(request)
    if got is None:
        return {"user": None, "csrf": "", "ready_count": 0, "banners": []}
    user, csrf = got
    db = get_state(request).db
    return {
        "user": user,
        "csrf": csrf,
        "ready_count": db.count_proposals("ready"),
        "banners": banners(request),
    }


def render(
    request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> HTMLResponse:
    ctx = base_context(request)
    ctx.update(context or {})
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


# -- packs --------------------------------------------------------------------------
def rebuild_index(index: Index, root: Path, packs: PackSet) -> None:
    """Rebuild the query cache; a corrupt index.db is deleted and built again."""
    try:
        index.rebuild(root, packs)
    except sqlite3.DatabaseError as exc:
        log.warning("index.db is unreadable (%s); deleting and rebuilding it", exc)
        for suffix in ("", "-wal", "-shm"):
            index.path.with_name(index.path.name + suffix).unlink(missing_ok=True)
        index.rebuild(root, packs)


def load_packs(app: FastAPI, settings: Settings) -> PackSet:
    packs, errors = PackSet.load(settings.data_dir / "packs")
    for e in errors:
        log.warning("pack failed to load: %s", e)
    app.state.pack_errors = [str(e) for e in errors]
    return packs


def reload_packs(app: FastAPI) -> None:
    """Load the data repo's packs again (after enabling, hiding or editing one) and
    rebuild the index with them."""
    state: AppState = app.state.ocr
    packs = load_packs(app, state.settings)
    rebuild_index(state.ctx.index, state.settings.data_dir, packs)
    state.ctx.packs = packs
