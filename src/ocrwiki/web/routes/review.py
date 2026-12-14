"""The Review screens: the list of open proposals, and one proposal's changeset with
its subject decisions, inline edits and the approve / keep / reject actions.

Every edit saves the changeset, runs the approval checks again (``decide``), stores
their errors on the proposal and answers an HTMX request with the changed part of
the page plus the check-errors and buttons block (``hx-swap-oob``). A plain form
post is redirected back to the proposal instead.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from ocrwiki.appdb import Proposal, User
from ocrwiki.core.model import Event, event_path, load_event
from ocrwiki.core.registry import Registry
from ocrwiki.datarepo.git import GitError, redact
from ocrwiki.ingest import _accept_lock, proceed_item
from ocrwiki.packs.loader import MONEY_AMOUNT_PATTERN
from ocrwiki.proposals.apply import (
    ApplyError,
    ApplyResult,
    ChecksFailed,
    DirtyRepo,
    EmptyChangeset,
    StagedFileError,
    approve,
    keep_document_only,
)
from ocrwiki.proposals.changeset import Changeset, PageEdit, build_registry
from ocrwiki.proposals.checks import CheckError, decide, planned_tree
from ocrwiki.state import AppState
from ocrwiki.web.deps import CurrentUser, get_state, record_push, redirect, render
from ocrwiki.web.flash import flash_url

log = logging.getLogger(__name__)
router = APIRouter()

OPEN_STATUSES = ("working", "ready", "failed")
IMAGE_EXTS = frozenset({"jpg", "png", "heic", "webp"})
DEFAULT_CURRENCY = "USD"
MAX_NAME_CHARS = 200
MAX_SUMMARY_CHARS = 500
_AMOUNT = re.compile(MONEY_AMOUNT_PATTERN)

DIRTY = "The data folder has changes made outside the app; commit or discard them first"
EMPTY = ("Nothing to commit: the data folder already holds everything this proposal "
         "would write. Reject it instead.")
NOT_APPROVABLE = "This proposal can't be approved yet; fix the problems listed below"
INVALID_EDIT = "Fix the highlighted field, or reload the page to discard the edit"

_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


@contextmanager
def _proposal_lock(pid: int) -> Iterator[None]:
    """Serialise the edits and actions of one proposal (check status, then write)."""
    with _locks_guard:
        lock = _locks.setdefault(pid, threading.Lock())
    with lock:
        yield


class NotReady(Exception):
    def __init__(self, p: Proposal) -> None:
        super().__init__(p.status)
        self.proposal = p


# -- loading --------------------------------------------------------------------------
def _get(state: AppState, pid: int) -> Proposal:
    p = state.db.get_proposal(pid)
    if p is None:
        raise HTTPException(404, "No such proposal")
    return p


def _ready(state: AppState, pid: int, *statuses: str) -> Proposal:
    p = _get(state, pid)
    if p.status not in (statuses or ("ready",)):
        raise NotReady(p)
    return p


def _not_ready(request: Request, p: Proposal) -> Response:
    """A 409 (with ``HX-Refresh``) for HTMX; a plain form post goes back to the
    proposal, which shows its current status."""
    if not request.headers.get("HX-Request"):
        return redirect(request, f"/review/{p.id}")
    return PlainTextResponse(f"Proposal {p.id} is {p.status}; this action is not "
                             "available", status_code=409, headers={"HX-Refresh": "true"})


def _changeset(p: Proposal) -> Changeset:
    return Changeset.model_validate_json(p.changeset_json or "{}")


def _check(state: AppState, cs: Changeset) -> list[CheckError]:
    ctx = state.ctx
    return decide(ctx.root, cs, ctx.registry(), ctx.packs)[1]


def _save(state: AppState, pid: int, cs: Changeset) -> list[CheckError]:
    errors = _check(state, cs)
    state.db.update_proposal(pid, changeset_json=cs.model_dump_json(),
                             check_errors=[e.model_dump(mode="json") for e in errors])
    return errors


# -- view building --------------------------------------------------------------------
def _source(cs: Changeset) -> dict[str, Any]:
    """Every file of the item with what was read from it, and the owner's note."""
    unreadable = {u.hash: u.reason for u in cs.unreadable}
    files = []
    for r in cs.raw:
        entry: dict[str, Any] = {
            "hash": r.hash, "ext": r.ext, "image": r.ext in IMAGE_EXTS,
            "name": r.name or f"{r.ext.upper()} file", "summary": None, "warnings": [],
            "unreadable": unreadable.get(r.hash)}
        for x in cs.extracted:
            if x.hash != r.hash:
                continue
            doc = x.fields.get("document")
            if isinstance(doc, dict) and isinstance(doc.get("summary"), str):
                entry["summary"] = doc["summary"]
            warnings = x.fields.get("_warnings")
            if isinstance(warnings, list):
                entry["warnings"] += [str(w) for w in warnings]
        files.append(entry)
    return {"files": files, "note": cs.notes[0].text if cs.notes else None}


def _subject_names(registry: Registry, cs: Changeset) -> dict[str, str]:
    names = {s.id: s.name for s in registry.subjects}
    for ns in cs.new_subjects:
        names.setdefault(ns.subject.id, ns.subject.name)
    return names


def _new_subjects(registry: Registry, cs: Changeset, errors: dict[str, str]) -> list[dict]:
    out = []
    for ns in cs.new_subjects:
        s = ns.subject
        same = [x for x in registry.subjects if x.type == s.type]
        other = [x for x in registry.subjects if x.type != s.type]
        out.append({"ns": s, "decision": ns.decision, "match_to": ns.match_to,
                    "options": same + other, "error": errors.get(s.id)})
    return out


def event_row(state: AppState, e: Event, form: dict[str, str] | None = None,
              errors: dict[str, str] | None = None) -> dict[str, Any]:
    kind = state.ctx.packs.event_kind(e.kind)
    amount_field = kind.amount_field if kind is not None else None
    money = e.fields.get(amount_field) if amount_field else None
    money = money if isinstance(money, dict) else {}
    values = {"date": e.date.isoformat(), "summary": e.summary,
              "amount": str(money.get("amount") or ""), "category": e.category or ""}
    values.update(form or {})
    return {
        "id": e.id,
        "change": _change_label(state, e),
        "kind": kind.label if kind is not None else e.kind,
        "amount_field": amount_field,
        "currency": money.get("currency") or DEFAULT_CURRENCY,
        "vals": values,
        "errors": errors or {},
    }


def _change_label(state: AppState, e: Event) -> str | None:
    """How the event changes the ledger, when it is already there: None for a new event."""
    path = state.ctx.root / event_path(e.id)
    if not path.is_file():
        return None
    try:
        before = load_event(path.read_text(encoding="utf-8"))
    except ValueError:
        return "Existing event: changed"
    if e.sources != before.sources and e.model_copy(update={"sources": before.sources}) == before:
        return "Existing event: adds this document as a source"
    return "Existing event: changed"


def _event_groups(state: AppState, cs: Changeset, decided: Changeset,
                  names: dict[str, str], rows: dict[str, dict] | None = None) -> list[dict]:
    """Events grouped by subject, after the subject decisions (a matched subject's
    events show under the subject they were matched to). ``rows`` replaces the rows
    of some events (an edit with field errors)."""
    stored = {e.id: e for e in cs.events}
    groups: dict[str, dict] = {}
    for e in decided.events:
        g = groups.setdefault(e.subject, {"id": e.subject,
                                          "name": names.get(e.subject, e.subject),
                                          "rows": []})
        row = (rows or {}).get(e.id) or event_row(state, stored.get(e.id, e))
        g["rows"].append(row)
    return list(groups.values())


def _disk_text(root: Path, rel: str) -> str:
    path = (root / rel).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _diff_lines(path: str, old: str, new: str) -> list[tuple[str, str]]:
    lines = []
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(),
                                     f"a/{path}", f"b/{path}", lineterm=""):
        if line.startswith(("---", "+++")):
            cls = "file"
        elif line.startswith("@@"):
            cls = "hunk"
        elif line.startswith("+"):
            cls = "add"
        elif line.startswith("-"):
            cls = "del"
        else:
            cls = "ctx"
        lines.append((cls, line))
    return lines


def page_anchor(path: str) -> str:
    return "page-" + hashlib.sha1(path.encode()).hexdigest()[:12]


def _pages(state: AppState, cs: Changeset, decided: Changeset,
           registry: Registry) -> tuple[list[dict], str | None]:
    """A diff per wiki page the approval would change, with the regenerated ledger
    sections; edits are offered for pages the changeset itself edits."""
    root = state.ctx.root
    try:
        tree = planned_tree(root, decided, registry, state.ctx.packs)
    except ValueError as exc:
        return [], f"The page changes can't be shown until this is fixed: {exc}"
    edits = _stored_edits(cs, decided)
    order = [pe.path for pe in decided.page_edits]
    order += sorted(p for p in tree if p not in order)
    pages = []
    for path in order:
        new = tree.get(path)
        if new is None or not (path.startswith("wiki/") and path.endswith(".md")):
            continue
        old = _disk_text(root, path)
        if old == new:
            continue
        pages.append({"path": path, "anchor": page_anchor(path), "new": not old,
                      "lines": _diff_lines(path, old, new), "edit": edits.get(path)})
    return pages, None


def _stored_edits(cs: Changeset, decided: Changeset) -> dict[str, PageEdit]:
    """Planned path → the stored ``PageEdit`` it comes from. Subject decisions drop
    some edits and move others, keeping their order and content, so the decided
    edits are matched in order against the stored ones."""
    out: dict[str, PageEdit] = {}
    stored = iter(cs.page_edits)
    for d in decided.page_edits:
        for pe in stored:
            if pe.content == d.content and (pe.path == d.path or pe.base_sha256 is None):
                out[d.path] = pe
                break
    return out


def _context(state: AppState, p: Proposal, cs: Changeset, *,
             subject_errors: dict[str, str] | None = None,
             rows: dict[str, dict] | None = None) -> dict[str, Any]:
    ctx = state.ctx
    registry = ctx.registry()
    decided, errors = decide(ctx.root, cs, registry, ctx.packs)
    names = _subject_names(registry, cs)
    pages, pages_error = _pages(state, cs, decided, registry)
    return {
        "p": p,
        "source": _source(cs),
        "agent_summary": next((m.get("text") for m in p.chat or []
                               if isinstance(m, dict) and m.get("role") == "agent"), None),
        "new_subjects": _new_subjects(registry, cs, subject_errors or {}),
        "groups": _event_groups(state, cs, decided, names, rows),
        "categories": ctx.packs.categories(),
        "pages": pages,
        "pages_error": pages_error,
        "errors": errors,
        "blocked": INVALID_EDIT if any(r["errors"] for r in (rows or {}).values()) else None,
        "action_error": None,
    }


def _review_page(request: Request, state: AppState, p: Proposal, *,
                 action_error: str | None = None, status_code: int = 200,
                 rows: dict[str, dict] | None = None) -> Response:
    cs = _changeset(p)
    if p.status == "ready":
        context = _context(state, p, cs, rows=rows)
    else:
        context = {"p": p, "source": _source(cs), "errors": [], "blocked": None,
                   "agent_summary": None}
    context["action_error"] = action_error
    context["about"] = cs.about
    return render(request, "review.html", context, status_code)


def _fragment(request: Request, state: AppState, pid: int, part: str,
              **extra: Any) -> Response:
    """An HTMX answer: ``part`` of the page plus the out-of-band status block."""
    p = _get(state, pid)
    row = extra.get("row")
    context = _context(state, p, _changeset(p),
                       subject_errors=extra.pop("subject_errors", None),
                       rows={row["id"]: row} if row else None)
    context.update(extra, part=part)
    return render(request, "_review_fragment.html", context)


def _back(request: Request, pid: int) -> Response:
    return redirect(request, f"/review/{pid}")


# -- list -----------------------------------------------------------------------------
def _groups(state: AppState, batch: int | None) -> dict[str, list[Proposal]]:
    return {s: state.db.list_proposals(s, batch) for s in OPEN_STATUSES}


@router.get("/review")
def review_list(request: Request, user: CurrentUser, batch: int | None = None) -> Response:
    state = get_state(request)
    return render(request, "review_list.html", {"groups": _groups(state, batch),
                                                 "batch": batch})


@router.get("/review/list")
def review_list_part(request: Request, user: CurrentUser,
                     batch: int | None = None) -> Response:
    state = get_state(request)
    return render(request, "_review_groups.html", {"groups": _groups(state, batch),
                                                   "batch": batch})


@router.get("/review/{pid}")
def review_one(request: Request, pid: int, user: CurrentUser) -> Response:
    state = get_state(request)
    return _review_page(request, state, _get(state, pid))


# -- subject decisions ----------------------------------------------------------------
@router.post("/review/{pid}/subject/{sid}")
def decide_subject(
    request: Request, pid: int, sid: str, user: CurrentUser,
    decision: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    match_to: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    error = None
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid)
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        cs = _changeset(p)
        target = next((ns for ns in cs.new_subjects if ns.subject.id == sid), None)
        if target is None:
            raise HTTPException(404, "No such new subject in this proposal")
        registry = state.ctx.registry()
        if decision == "accept":
            target.decision, target.match_to = "accept", None
        elif decision == "rename":
            new_name = " ".join(name.split())[:MAX_NAME_CHARS]
            if not new_name:
                error = "Enter a name"
            else:
                taken = {s.id for s in registry.subjects}
                taken |= {ns.subject.id for ns in cs.new_subjects if ns is not target}
                idx = cs.new_subjects.index(target)
                cs = cs.rename_new_subject(sid, new_name, taken, registry, state.ctx.packs)
                renamed = cs.new_subjects[idx]
                renamed.decision, renamed.match_to = "accept", None
        elif decision == "match":
            if match_to not in registry:
                error = "Pick an existing subject to match it to"
            else:
                target.decision, target.match_to = "match", match_to
        else:
            error = "Choose accept, rename or match"
        if error is None:
            _save(state, pid, cs)
    if not request.headers.get("HX-Request"):
        if error is not None:
            p = _get(state, pid)
            return _review_page(request, state, p, action_error=error, status_code=400)
        return _back(request, pid)
    return _fragment(request, state, pid, "body",
                     subject_errors={sid: error} if error else None)


# -- event edits ----------------------------------------------------------------------
def _edit_event(state: AppState, e: Event, form: dict[str, str]
                ) -> tuple[Event | None, dict[str, str]]:
    """``e`` with the submitted values, or the errors to show (nothing invalid is
    ever stored)."""
    data = e.model_dump(mode="json")
    errors: dict[str, str] = {}
    if "date" in form:
        try:
            data["date"] = date.fromisoformat(form["date"].strip()).isoformat()
        except ValueError:
            errors["date"] = "Enter a date as YYYY-MM-DD"
    if "summary" in form:
        summary = " ".join(form["summary"].split())[:MAX_SUMMARY_CHARS]
        if summary:
            data["summary"] = summary
        else:
            errors["summary"] = "Enter a summary"
    if "category" in form:
        cat = form["category"].strip()
        if not cat:
            data["category"] = None
        elif cat in state.ctx.packs.categories() or cat == e.category:
            data["category"] = cat
        else:
            errors["category"] = "Pick a category from the list"
    kind = state.ctx.packs.event_kind(e.kind)
    field = kind.amount_field if kind is not None else None
    if "amount" in form and field:
        raw = form["amount"].strip().replace(",", "").removeprefix("$")
        old = data["fields"].get(field)
        currency = old.get("currency") if isinstance(old, dict) else None
        if not raw:
            data["fields"].pop(field, None)
        elif not _AMOUNT.match(raw):
            errors["amount"] = "Enter an amount like 12.50"
        else:
            data["fields"][field] = {"amount": f"{Decimal(raw):.2f}",
                                     "currency": currency or DEFAULT_CURRENCY}
    if errors:
        return None, errors
    return Event.model_validate(data), {}


@router.post("/review/{pid}/event/{eid}")
def edit_event(
    request: Request, pid: int, eid: str, user: CurrentUser,
    date_: Annotated[str | None, Form(alias="date")] = None,
    summary: Annotated[str | None, Form()] = None,
    amount: Annotated[str | None, Form()] = None,
    category: Annotated[str | None, Form()] = None,
) -> Response:
    state = get_state(request)
    form = {k: v for k, v in {"date": date_, "summary": summary, "amount": amount,
                              "category": category}.items() if v is not None}
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid)
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        cs = _changeset(p)
        pos = next((i for i, e in enumerate(cs.events) if e.id == eid), None)
        if pos is None:
            raise HTTPException(404, "No such event in this proposal")
        updated, errors = _edit_event(state, cs.events[pos], form)
        if updated is not None:
            cs.events[pos] = updated
            _save(state, pid, cs)
    row = event_row(state, updated or cs.events[pos], form if errors else None, errors)
    if not request.headers.get("HX-Request"):
        if errors:
            return _review_page(request, state, _get(state, pid), status_code=400,
                                rows={eid: row})
        return _back(request, pid)
    return _fragment(request, state, pid, "row", row=row)


@router.post("/review/{pid}/event/{eid}/remove")
def remove_event(request: Request, pid: int, eid: str, user: CurrentUser) -> Response:
    state = get_state(request)
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid)
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        cs = _changeset(p)
        if not any(e.id == eid for e in cs.events):
            raise HTTPException(404, "No such event in this proposal")
        cs.events = [e for e in cs.events if e.id != eid]
        _save(state, pid, cs)
    if not request.headers.get("HX-Request"):
        return _back(request, pid)
    return _fragment(request, state, pid, "events")


# -- page edits -----------------------------------------------------------------------
def _rebase(state: AppState, cs: Changeset, pe: PageEdit) -> None:
    """Base a page edit the reviewer saved on the page as it is now: the diff they
    edited against was current page vs. proposed text, so they have seen what the
    edit overwrites (this clears a stale edit). A new page that subject decisions
    move elsewhere is left as it is (its diff was shown at the new path)."""
    ctx = state.ctx
    decided = cs.apply_subject_decisions(ctx.registry(), ctx.packs)
    planned = next((path for path, stored in _stored_edits(cs, decided).items()
                    if stored is pe), pe.path)
    if planned != pe.path:
        return
    f = (ctx.root / pe.path).resolve()
    on_disk = f.is_relative_to(ctx.root.resolve()) and f.is_file()
    pe.base_sha256 = hashlib.sha256(f.read_bytes()).hexdigest() if on_disk else None


@router.post("/review/{pid}/page")
def edit_page(
    request: Request, pid: int, user: CurrentUser,
    path: Annotated[str, Form()] = "",
    content: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid)
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        cs = _changeset(p)
        pe = next((pe for pe in cs.page_edits if pe.path == path), None)
        if pe is None:
            raise HTTPException(404, "This proposal does not edit that page")
        pe.content = content.replace("\r\n", "\n").replace("\r", "\n")
        _rebase(state, cs, pe)
        _save(state, pid, cs)
    if not request.headers.get("HX-Request"):
        return _back(request, pid)
    return _fragment(request, state, pid, "pages")


# -- approve / keep / reject / retry --------------------------------------------------
def _author(user: User) -> str:
    return f"{user.username} <{user.email or user.username + '@ocrwiki.local'}>"


def _message(prefix: str, title: str) -> str:
    return f"{prefix}: {' '.join(title.split()) or 'untitled'}"


def _apply_error(exc: Exception) -> str:
    if isinstance(exc, DirtyRepo):
        return DIRTY
    if isinstance(exc, EmptyChangeset):
        return EMPTY
    if isinstance(exc, StagedFileError):
        return (f"The uploaded file can't be used ({exc}); reject this proposal and "
                "upload the document again")
    if isinstance(exc, GitError):
        return f"Git could not commit the change: {redact(str(exc))[-300:]}"
    return f"The change could not be applied: {exc}"


def _first_subject(state: AppState, cs: Changeset, registry: Registry) -> str | None:
    """The first subject the approved changeset touched, if it now exists."""
    decided = cs.apply_subject_decisions(registry, state.ctx.packs)
    after = state.ctx.registry()
    candidates = [e.subject for e in decided.events]
    candidates += [ns.subject.id for ns in decided.new_subjects]
    planned, _ = build_registry(registry, [ns.subject for ns in decided.new_subjects])
    at = {planned.page_path(s.id): s.id for s in planned.subjects}
    candidates += [at[pe.path] for pe in decided.page_edits if pe.path in at]
    return next((sid for sid in candidates if sid in after), None)


def _close(request: Request, pid: int, user: User, keep: bool) -> Response:
    state = get_state(request)
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid)
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        cs = _changeset(p)
        registry = state.ctx.registry()
        try:
            if keep:
                result: ApplyResult = keep_document_only(
                    state.ctx, cs, _author(user), _message("Keep document", p.title),
                    tag={"proposal_id": pid, "status": "kept"})
            else:
                result = approve(state.ctx, cs, _author(user), _message("Ingest", p.title),
                                 tag={"proposal_id": pid})
        except ChecksFailed as exc:
            state.db.update_proposal(pid, check_errors=[e.model_dump(mode="json")
                                                        for e in exc.errors])
            return _review_page(request, state, p, action_error=NOT_APPROVABLE,
                                status_code=409)
        except (ApplyError, GitError) as exc:
            log.warning("could not %s proposal %s: %s", "keep" if keep else "approve",
                        pid, exc)
            return _review_page(request, state, p, action_error=_apply_error(exc),
                                status_code=409)
        status = "kept" if keep else "approved"
        state.db.update_proposal(pid, status=status, commit_sha=result.sha, error=None)
    if result.push is not None:
        record_push(state.db, result.push.ok, result.push.error)
    if keep:
        return redirect(request, flash_url("/review", "kept", result.sha))
    sid = _first_subject(state, cs, registry)
    where = f"/subjects/{sid}" if sid else "/review"
    return redirect(request, flash_url(where, "approved", result.sha))


@router.post("/review/{pid}/approve")
def approve_proposal(request: Request, pid: int, user: CurrentUser) -> Response:
    return _close(request, pid, user, keep=False)


@router.post("/review/{pid}/keep")
def keep_proposal(request: Request, pid: int, user: CurrentUser) -> Response:
    return _close(request, pid, user, keep=True)


@router.post("/review/{pid}/reject")
def reject_proposal(request: Request, pid: int, user: CurrentUser) -> Response:
    state = get_state(request)
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid, "ready", "failed")
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        # closed first: a failed delete leaves a stray file, never a live proposal
        # whose upload is gone
        state.db.update_proposal(pid, status="rejected")
        # the accept lock (after the proposal's, as in proceed_item) keeps a concurrent
        # upload of the same bytes from losing the staged copy it just wrote
        with _accept_lock:
            for r in _changeset(p).raw:
                try:
                    (state.settings.staging_dir / r.staged_name).unlink(missing_ok=True)
                except OSError:
                    log.warning("could not delete staged file %s", r.staged_name,
                                exc_info=True)
    return redirect(request, "/review")


def _requeue(request: Request, state: AppState, p: Proposal) -> Response:
    """Run the proposal's job again: it starts over from the source (documents,
    notes and extraction), dropping the earlier proposal."""
    cs = _changeset(p)
    if not cs.raw and not cs.notes:
        return _review_page(request, state, p, status_code=409,
                            action_error="Nothing to file: this proposal has no document or note")
    with state.db.transaction():
        state.db.update_proposal(p.id, status="working", error=None)
        state.db.enqueue_job("ingest_item", {}, p.id, p.batch_id)
    return redirect(request, "/review")


@router.post("/review/{pid}/retry")
def retry_proposal(request: Request, pid: int, user: CurrentUser) -> Response:
    state = get_state(request)
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid, "failed")
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        return _requeue(request, state, p)


@router.post("/review/{pid}/proceed")
def proceed_proposal(request: Request, pid: int, user: CurrentUser,
                     text: Annotated[str, Form()] = "") -> Response:
    """Go on without the files that could not be read, optionally saying what they were."""
    state = get_state(request)
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid, "failed")
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        error = proceed_item(state, pid, text)
        if error:
            return _review_page(request, state, p, action_error=error, status_code=409)
    return redirect(request, "/review")


@router.post("/review/{pid}/rerun")
def rerun_proposal(request: Request, pid: int, user: CurrentUser) -> Response:
    """Re-run a ready proposal whose page edits went stale (another approval changed
    the pages it edits)."""
    state = get_state(request)
    with _proposal_lock(pid):
        try:
            p = _ready(state, pid)
        except NotReady as exc:
            return _not_ready(request, exc.proposal)
        if not any(e.code == "stale" for e in _check(state, _changeset(p))):
            return _review_page(request, state, p, status_code=409,
                                action_error="Nothing in this proposal is out of date")
        return _requeue(request, state, p)

