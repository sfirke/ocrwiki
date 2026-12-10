"""First-run setup, login and logout."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from ocrwiki.appdb import User
from ocrwiki.auth import (
    AuthError,
    delete_session,
    new_session,
    redeem_setup,
    verify_password,
    verify_unknown_user,
)
from ocrwiki.datarepo.git import GitError
from ocrwiki.packs.loader import BUILTIN_PACKS_DIR, PackSet
from ocrwiki.packs.manage import PackError, enable_pack
from ocrwiki.web.deps import (
    PRELOGIN_COOKIE,
    SESSION_COOKIE,
    CurrentUser,
    clear_session_cookie,
    get_state,
    prelogin_token,
    redirect,
    reload_packs,
    render,
    set_prelogin_cookie,
    set_session_cookie,
    signed_in,
)

log = logging.getLogger(__name__)
router = APIRouter()

TOO_MANY = "Too many attempts, try again in 15 minutes"
BAD_LOGIN = "Invalid username or password"


def _prelogin_page(
    request: Request, name: str, context: dict[str, Any], status_code: int = 200
) -> Response:
    token, is_new = prelogin_token(request)
    response = render(request, name, {**context, "form_token": token}, status_code)
    if is_new:
        set_prelogin_cookie(response, get_state(request).settings, token)
    return response


def _sign_in(request: Request, user: User) -> Response:
    """Start a fresh session (ending any the browser already had) and go home."""
    state = get_state(request)
    old = request.cookies.get(SESSION_COOKIE)
    if old:
        delete_session(state.db, old)
    raw, _ = new_session(state.db, user.id)
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, state.settings, raw)
    response.delete_cookie(PRELOGIN_COOKIE, path="/")
    return response


# -- setup ------------------------------------------------------------------------------
def _builtin_packs() -> list[dict[str, str]]:
    packs, _ = PackSet.load(BUILTIN_PACKS_DIR)
    return [{"name": p.name, "description": p.description} for p in packs.packs.values()]


def _setup_page(
    request: Request, *, error: str | None = None, username: str = "",
    checked: list[str] | None = None, status_code: int = 200,
) -> Response:
    packs = _builtin_packs()
    chosen = [p["name"] for p in packs] if checked is None else checked
    context = {"error": error, "username": username, "packs": packs, "checked": chosen}
    return _prelogin_page(request, "setup.html", context, status_code)


def _require_no_user(request: Request) -> None:
    if get_state(request).db.user_count() > 0:
        raise HTTPException(404)


@router.get("/setup")
def setup_form(request: Request) -> Response:
    _require_no_user(request)
    return _setup_page(request)


@router.post("/setup")
def setup_submit(
    request: Request,
    token: Annotated[str, Form()] = "",
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    password_confirm: Annotated[str, Form()] = "",
    packs: Annotated[list[str] | None, Form()] = None,
) -> Response:
    _require_no_user(request)
    state = get_state(request)
    packs = packs or []
    if password != password_confirm:
        return _setup_page(request, error="Passwords do not match", username=username,
                           checked=packs, status_code=400)
    try:
        user = redeem_setup(state.db, token.strip(), username, password)
    except AuthError as exc:
        return _setup_page(request, error=str(exc), username=username, checked=packs,
                           status_code=400)
    author = f"{user.username} <{user.username}@ocrwiki.local>"
    for name in (p["name"] for p in _builtin_packs()):
        if name in packs:
            try:
                enable_pack(state.ctx.repo, name, author)
            except (PackError, GitError) as exc:  # the account exists; enable it later
                log.warning("could not enable pack %s: %s", name, exc)
    reload_packs(request.app)
    return _sign_in(request, user)


# -- login / logout -------------------------------------------------------------------
@router.get("/login")
def login_form(request: Request) -> Response:
    if get_state(request).db.user_count() == 0:
        return redirect(request, "/setup")
    if signed_in(request):
        return redirect(request, "/")
    return _prelogin_page(request, "login.html", {"error": None, "username": ""})


@router.post("/login")
def login_submit(
    request: Request,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    if state.db.user_count() == 0:
        return redirect(request, "/setup")
    limiter = request.app.state.login_limiter
    ip = request.client.host if request.client else "unknown"
    if not limiter.check(username, ip):
        return _prelogin_page(request, "login.html", {"error": TOO_MANY, "username": username},
                              status_code=429)
    user = state.db.get_user_by_name(username.strip().lower())
    if user is None:
        ok = verify_unknown_user(password)
    else:
        ok = verify_password(user.password_hash, password)
    if not ok or user is None:
        limiter.record_failure(username, ip)
        return _prelogin_page(request, "login.html", {"error": BAD_LOGIN, "username": username},
                              status_code=401)
    limiter.reset(username, ip)
    return _sign_in(request, user)


@router.post("/logout")
def logout(request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        delete_session(state.db, raw)
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response, state.settings)
    return response
