"""Hand edits: change pages, subjects and events directly, without an agent run.

Each save builds a changeset (``ocrwiki.hand_edit``) and commits it through the
same checks as an approved proposal. A refused save shows the form again with
what the user posted.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import Response

from ocrwiki.appdb import User
from ocrwiki.hand_edit import (
    STALE,
    commit_hand_edit,
    commit_message,
    overlapping_proposals,
    page_changeset,
)
from ocrwiki.proposals.changeset import Changeset
from ocrwiki.state import AppState
from ocrwiki.web.deps import CurrentUser, flash, get_state, redirect, render
from ocrwiki.web.flash import flash_url
from ocrwiki.web.routes.subjects import error_page, topic_file
from ocrwiki.wiki.sections import collapse_section

router = APIRouter()

NO_CHANGES = "No changes"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _not_found(request: Request, what: str) -> Response:
    return error_page(request, "Not found", f"No such {what}.", 404)


def save(request: Request, state: AppState, user: User, cs: Changeset, message: str,
         back: str, refused: Callable[[list[str], int], Response]) -> Response:
    """Commit ``cs``; on success go ``back`` with a notice, else ``refused(problems,
    status)``, which re-renders the form with the user's input."""
    result = commit_hand_edit(state, user, cs, message)
    if result.empty:
        flash(state.db, NO_CHANGES)
        return redirect(request, back)
    if result.sha is None:
        return refused(result.problems, 409 if STALE in result.problems else 400)
    for pid in overlapping_proposals(state.db, cs):
        flash(state.db, f"Proposal {pid} also changes this; it will need a re-run.")
    return redirect(request, flash_url(back, "saved", result.sha))


def _title(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip() or fallback
    return fallback


# ------------------------------------------------------------------ page text


def _page_form(request: Request, *, title: str, back: str, action: str, page_path: str,
               content: str, base: str, subject_page: bool,
               problems: list[str] | None = None, status: int = 200) -> Response:
    return render(request, "page_edit.html", {
        "title": title, "back": back, "action": action, "page_path": page_path,
        "content": content, "base_sha256": base, "subject_page": subject_page,
        "problems": problems or [],
    }, status_code=status)


def _subject_page(state: AppState, sid: str):
    subject = state.ctx.registry().get(sid)
    if subject is None:
        return None
    path = state.ctx.registry().page_path(sid)
    f = state.ctx.root / path
    if not f.is_file():
        return None
    return subject, path, f.read_bytes()


@router.get("/subjects/{sid}/edit")
def subject_page_form(sid: str, request: Request, user: CurrentUser) -> Response:
    found = _subject_page(get_state(request), sid)
    if found is None:
        return _not_found(request, "subject page")
    subject, path, data = found
    return _page_form(request, title=subject.name, back=f"/subjects/{sid}",
                      action=f"/subjects/{sid}/edit", page_path=path,
                      content=collapse_section(data.decode("utf-8", errors="replace")),
                      base=_sha(data), subject_page=True)


@router.post("/subjects/{sid}/edit")
def subject_page_save(
    sid: str, request: Request, user: CurrentUser,
    content: Annotated[str, Form()] = "",
    base_sha256: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    found = _subject_page(state, sid)
    if found is None:
        return _not_found(request, "subject page")
    subject, path, _ = found
    back = f"/subjects/{sid}"

    def refused(problems: list[str], status: int) -> Response:
        return _page_form(request, title=subject.name, back=back,
                          action=f"/subjects/{sid}/edit", page_path=path, content=content,
                          base=base_sha256, subject_page=True, problems=problems,
                          status=status)

    try:
        cs = page_changeset(state.ctx.root, path, content, base_sha256)
    except ValueError:  # a base that is not a hash
        return refused([STALE], 409)
    return save(request, state, user, cs, commit_message("Edit page", subject.name),
                back, refused)


@router.get("/edit/topic/{path:path}")
def topic_page_form(path: str, request: Request, user: CurrentUser) -> Response:
    found = topic_file(get_state(request).ctx.root, path)
    if found is None:
        return _not_found(request, "topic")
    page_path, text = found
    data = (get_state(request).ctx.root / page_path).read_bytes()
    return _page_form(request, title=_title(text, path), back=f"/topics/{path}",
                      action=f"/edit/topic/{path}", page_path=page_path,
                      content=collapse_section(text), base=_sha(data), subject_page=False)


@router.post("/edit/topic/{path:path}")
def topic_page_save(
    path: str, request: Request, user: CurrentUser,
    content: Annotated[str, Form()] = "",
    base_sha256: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    found = topic_file(state.ctx.root, path)
    if found is None:
        return _not_found(request, "topic")
    page_path, text = found
    title = _title(text, path)
    back = f"/topics/{path}"

    def refused(problems: list[str], status: int) -> Response:
        return _page_form(request, title=title, back=back, action=f"/edit/topic/{path}",
                          page_path=page_path, content=content, base=base_sha256,
                          subject_page=False, problems=problems, status=status)

    try:
        cs = page_changeset(state.ctx.root, page_path, content, base_sha256)
    except ValueError:
        return refused([STALE], 409)
    return save(request, state, user, cs, commit_message("Edit page", title), back, refused)
