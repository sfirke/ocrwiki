"""Request dependencies and helpers shared by the web routes: the signed-in user,
CSRF checks, page rendering with the base context, and pack reloading."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import jinja2
from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from ocrwiki.appdb import AppDB, User
from ocrwiki.auth import SESSION_DAYS, session_user
from ocrwiki.config import Settings
from ocrwiki.datarepo.git import redact
from ocrwiki.index import Index
from ocrwiki.packs.loader import PackSet
from ocrwiki.state import AppState

log = logging.getLogger(__name__)

SESSION_COOKIE = "ocrwiki_session"
SESSION_MAX_AGE = SESSION_DAYS * 24 * 3600
PRELOGIN_COOKIE = "ocrwiki_prelogin"
PRELOGIN_MAX_AGE = 3600
PRELOGIN_REUSE_S = 1800  # hand out a fresh token once the current one is half used up
PRELOGIN_CLOCK_SKEW_S = 60
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
LAST_PUSH_KEY = "last_push"
FLASH_KEY = "flash"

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
class CsrfFailed(Exception):
    """A state-changing request without a valid CSRF token (the app answers 403)."""


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _now() -> float:
    return time.time()


def prelogin_cookie_name(settings: Settings) -> str:
    """``__Host-`` prefixed when the cookie is Secure (it is always Path=/, no Domain)."""
    return PRELOGIN_COOKIE if settings.insecure_cookies else "__Host-" + PRELOGIN_COOKIE


def _prelogin_sig(secret_key: str, nonce: str, issued: str) -> str:
    msg = f"ocrwiki-prelogin:{nonce}|{issued}".encode()
    return hmac.new(secret_key.encode(), msg, hashlib.sha256).hexdigest()


def _prelogin_age(secret_key: str, token: str) -> float | None:
    """Seconds since a validly signed token was issued; None if forged or expired."""
    parts = token.split(".")
    if len(parts) != 3 or not all(parts) or not parts[1].isdigit():
        return None
    nonce, issued, sig = parts
    if not _same(sig, _prelogin_sig(secret_key, nonce, issued)):
        return None
    age = _now() - int(issued)
    if age < -PRELOGIN_CLOCK_SKEW_S or age > PRELOGIN_MAX_AGE:
        return None
    return age


def prelogin_token(request: Request) -> tuple[str, bool]:
    """The double-submit token for the /setup and /login forms: the visitor's current
    one while it is fresh, else a new one. Returns (token, is_new)."""
    settings = get_state(request).settings
    current = request.cookies.get(prelogin_cookie_name(settings), "")
    age = _prelogin_age(settings.secret_key, current) if current else None
    if age is not None and age < PRELOGIN_REUSE_S:
        return current, False
    nonce, issued = secrets.token_urlsafe(24), str(int(_now()))
    return f"{nonce}.{issued}.{_prelogin_sig(settings.secret_key, nonce, issued)}", True


def set_prelogin_cookie(response: Response, settings: Settings, token: str) -> None:
    response.set_cookie(
        prelogin_cookie_name(settings), token, max_age=PRELOGIN_MAX_AGE, path="/",
        secure=not settings.insecure_cookies, httponly=True, samesite="lax",
    )


def clear_prelogin_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        prelogin_cookie_name(settings), path="/", secure=not settings.insecure_cookies,
        httponly=True, samesite="lax",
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


async def prelogin_csrf(request: Request) -> None:
    """Route dependency for the forms used before sign-in (/setup, /login): a signed,
    at most 1 h old double-submit token (cookie + ``csrf_token`` field)."""
    if request.method in SAFE_METHODS:
        return
    settings = get_state(request).settings
    cookie = request.cookies.get(prelogin_cookie_name(settings), "")
    sent = await _sent_token(request)
    if not (cookie and sent and _same(sent, cookie)
            and _prelogin_age(settings.secret_key, cookie) is not None):
        raise CsrfFailed()


def _uses_prelogin_csrf(request: Request) -> bool:
    route = request.scope.get("route")
    return any(getattr(d, "dependency", None) is prelogin_csrf
               for d in getattr(route, "dependencies", ()))


async def csrf_protect(request: Request) -> None:
    """App-wide dependency: every state-changing request needs a signed-in session
    and its CSRF token in the ``csrf_token`` field or the ``X-CSRF-Token`` header.

    Without a session the request is redirected to sign in (it fails closed). Routes
    that declare ``Depends(prelogin_csrf)`` are checked by that dependency instead.
    """
    if request.method in SAFE_METHODS or _uses_prelogin_csrf(request):
        return
    _, csrf = _session(request) or (None, None)
    if csrf is None:
        current_user(request)  # raises LoginRequired
        raise CsrfFailed()  # unreachable: no session means no user
    sent = await _sent_token(request)
    if not (sent and _same(sent, csrf)):
        raise CsrfFailed()


# -- last push --------------------------------------------------------------------------
def record_push(db: AppDB, ok: bool, error: str | None) -> None:
    """Store the outcome of the last push in meta ``last_push`` as JSON
    ``{"ok": bool, "error": str | null, "at": iso}``."""
    at = datetime.now(UTC).isoformat(timespec="seconds")
    error = redact(error) if error else error  # strip credentials from remote URLs
    db.meta_set(LAST_PUSH_KEY, json.dumps({"ok": ok, "error": error, "at": at}))


def last_push(db: AppDB) -> dict[str, Any] | None:
    try:
        value = json.loads(db.meta_get(LAST_PUSH_KEY) or "null")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# -- flash messages -----------------------------------------------------------------
def flash(db: AppDB, message: str) -> None:
    """Queue a one-time message for the next full page (shown in the banner area)."""
    with db.transaction():
        queued = _flash_list(db)
        queued.append(message)
        db.meta_set(FLASH_KEY, json.dumps(queued))


def take_flashes(db: AppDB) -> list[str]:
    with db.transaction():
        queued = _flash_list(db)
        if queued:
            db.meta_delete(FLASH_KEY)
    return queued


def _flash_list(db: AppDB) -> list[str]:
    try:
        value = json.loads(db.meta_get(FLASH_KEY) or "[]")
    except ValueError:
        return []
    return [str(m) for m in value] if isinstance(value, list) else []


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
    out.extend(getattr(request.app.state, "index_errors", []))
    return out


def base_context(request: Request) -> dict[str, Any]:
    got = _session(request)
    if got is None:
        return {"user": None, "csrf": "", "ready_count": 0, "banners": [], "flashes": list}
    user, csrf = got
    db = get_state(request).db
    return {
        "user": user,
        "csrf": csrf,
        "ready_count": db.count_proposals("ready"),
        "banners": banners(request),
        # called by base.html only, so a partial rendered with render() keeps them
        "flashes": lambda: take_flashes(db),
    }


def render(
    request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> HTMLResponse:
    ctx = base_context(request)
    ctx.update(context or {})
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


# -- packs --------------------------------------------------------------------------
def _delete_index_files(index: Index) -> None:
    for suffix in ("", "-wal", "-shm"):
        index.path.with_name(index.path.name + suffix).unlink(missing_ok=True)


def rebuild_index(index: Index, root: Path, packs: PackSet) -> None:
    """Rebuild the query cache; a corrupt index.db is deleted and built again."""
    try:
        index.rebuild(root, packs)
    except sqlite3.DatabaseError as exc:
        log.warning("index.db is unreadable (%s); deleting and rebuilding it", exc)
        _delete_index_files(index)
        index.rebuild(root, packs)


def startup_index(index: Index, root: Path, packs: PackSet) -> list[str]:
    """Build the index at startup without ever stopping the app from starting.

    On any error index.db is deleted and built once more; if that fails too the app
    starts with an empty index. Returns messages for the banner ([] when it worked).
    """
    try:
        rebuild_index(index, root, packs)
        return []
    except Exception:
        log.exception("index rebuild failed; deleting index.db and trying once more")
    try:
        _delete_index_files(index)
        index.rebuild(root, packs)
        return []
    except Exception as exc:
        log.exception("index rebuild failed again; starting with an empty index")
        message = f"Index could not be built ({type(exc).__name__}: {exc}); " \
                  "search and the ledger are empty until it is"
    try:
        _delete_index_files(index)
        index.create_empty()
    except Exception:
        log.exception("could not even create an empty index")
    return [message]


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
    app.state.index_errors = []
    state.ctx.packs = packs
