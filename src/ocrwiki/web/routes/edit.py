"""Hand edits: change pages, subjects and events directly, without an agent run.

Each save builds a changeset (``ocrwiki.hand_edit``) and commits it through the
same checks as an approved proposal. A refused save shows the form again with
what the user posted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import Response

from ocrwiki.appdb import User
from ocrwiki.core.model import Subject, event_path, load_event, subject_sha256
from ocrwiki.hand_edit import (
    STALE,
    EditError,
    archive_changeset,
    commit_hand_edit,
    commit_message,
    details_changeset,
    event_changeset,
    event_removal_changeset,
    overlapping_proposals,
    page_changeset,
    topic_delete_changeset,
    topic_new_changeset,
    unarchive_changeset,
)
from ocrwiki.proposals.changeset import Changeset
from ocrwiki.state import AppState
from ocrwiki.web.deps import CurrentUser, flash, get_state, redirect, render
from ocrwiki.web.event_edit import event_row
from ocrwiki.web.flash import flash_url
from ocrwiki.web.routes.subjects import error_page, subject_context, topic_file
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


# ------------------------------------------------------------------ subject details


def _field_kind(schema: dict[str, Any]) -> str:
    if schema.get("format") == "date":
        return "date"
    kind = schema.get("type")
    if kind in ("string", "number", "integer"):
        return "text" if kind == "string" else kind
    return "json"


def _field_inputs(state: AppState, subject: Subject,
                  posted: dict[str, str] | None = None) -> list[dict[str, str]]:
    st = state.ctx.packs.subject_type(subject.type)
    props = (st.fields.get("properties") or {}) if st else {}
    names = list(props) + [k for k in subject.fields if k not in props]
    out = []
    for name in names:
        kind = _field_kind(props.get(name) or {})
        if posted is not None:
            value = posted.get(name, "")
        else:
            v = subject.fields.get(name)
            value = "" if v is None else (json.dumps(v) if kind == "json" else str(v))
        out.append({"name": name, "kind": kind, "value": value})
    return out


def _parse_fields(inputs: list[dict[str, str]], shown: dict[str, str]
                  ) -> tuple[dict[str, Any], dict[str, str]]:
    """Values for the fields the user changed. An input whose text is what the form
    showed for the stored value is left out, so the stored value is kept exactly
    (even one that no longer fits the pack's schema)."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for f in inputs:
        if f["value"].replace("\r\n", "\n") == shown.get(f["name"]):
            continue
        raw = f["value"].strip()
        if not raw:
            values[f["name"]] = None
        elif f["kind"] == "integer":
            try:
                values[f["name"]] = int(raw)
            except ValueError:
                errors[f["name"]] = "Enter a whole number"
        elif f["kind"] == "number":
            try:
                values[f["name"]] = float(raw) if "." in raw else int(raw)
            except ValueError:
                errors[f["name"]] = "Enter a number"
        elif f["kind"] == "json":
            try:
                values[f["name"]] = json.loads(raw)
            except ValueError:
                errors[f["name"]] = "Enter valid JSON"
        else:
            values[f["name"]] = raw
    return values, errors


def _details_form(request: Request, state: AppState, subject: Subject, *, vals: dict[str, str],
                  base: str, field_inputs: list[dict[str, str]],
                  errors: dict[str, str] | None = None, problems: list[str] | None = None,
                  status: int = 200) -> Response:
    return render(request, "subject_details.html", {
        "subject": subject, "vals": vals, "base_sha256": base, "field_inputs": field_inputs,
        "errors": errors or {}, "problems": problems or [],
    }, status_code=status)


@router.get("/subjects/{sid}/details")
def details_form(sid: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    subject = state.ctx.registry().get(sid)
    if subject is None:
        return _not_found(request, "subject")
    vals = {"name": subject.name, "aliases": "\n".join(subject.aliases)}
    return _details_form(request, state, subject, vals=vals, base=subject_sha256(subject),
                         field_inputs=_field_inputs(state, subject))


@router.post("/subjects/{sid}/details")
async def details_save(sid: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    registry = state.ctx.registry()
    subject = registry.get(sid)
    if subject is None:
        return _not_found(request, "subject")
    form = await request.form()
    vals = {"name": str(form.get("name", "")), "aliases": str(form.get("aliases", ""))}
    base = str(form.get("base_sha256", ""))
    posted = {k.removeprefix("field."): str(v) for k, v in form.items()
              if k.startswith("field.")}
    inputs = _field_inputs(state, subject, posted)

    def refused(problems: list[str], status: int,
                errors: dict[str, str] | None = None) -> Response:
        return _details_form(request, state, subject, vals=vals, base=base,
                             field_inputs=inputs, errors=errors, problems=problems,
                             status=status)

    shown = {f["name"]: f["value"] for f in _field_inputs(state, subject)}
    values, errors = _parse_fields(inputs, shown)
    if errors:
        return refused([], 400, errors)
    try:
        cs = details_changeset(registry, state.ctx.root, sid, vals["name"], vals["aliases"],
                               values, base)
    except EditError as exc:
        return refused([] if exc.field else [exc.message], 400, exc.errors)
    name = cs.subject_updates[0].name
    return save(request, state, user, cs, commit_message("Edit subject", name),
                f"/subjects/{sid}", refused)


# ------------------------------------------------------------------ events


def _committed_event(state: AppState, sid: str, eid: str):
    """(event, sha256 of its file) when ``eid`` is a committed event of ``sid``."""
    if len(eid) != 26 or not eid.isalnum():
        return None
    f = state.ctx.root / event_path(eid)
    if not f.is_file():
        return None
    data = f.read_bytes()
    try:
        e = load_event(data.decode("utf-8"))
    except ValueError:
        return None
    return (e, hashlib.sha256(data).hexdigest()) if e.subject == sid else None


def _subject_with_rows(request: Request, state: AppState, sid: str,
                       rows: dict[str, dict], status: int) -> Response:
    return render(request, "subject.html", subject_context(state, sid, rows),
                  status_code=status)


@router.post("/subjects/{sid}/event/{eid}")
def event_save(
    sid: str, eid: str, request: Request, user: CurrentUser,
    date_: Annotated[str | None, Form(alias="date")] = None,
    summary: Annotated[str | None, Form()] = None,
    amount: Annotated[str | None, Form()] = None,
    category: Annotated[str | None, Form()] = None,
    base: Annotated[str, Form()] = "",
) -> Response:
    state = get_state(request)
    found = _committed_event(state, sid, eid)
    if found is None:
        return _not_found(request, "event")
    e, _ = found
    form = {k: v for k, v in {"date": date_, "summary": summary, "amount": amount,
                              "category": category}.items() if v is not None}

    def refused(problems: list[str], status: int,
                errors: dict[str, str] | None = None) -> Response:
        row = event_row(state, e, form, errors, base=base)
        row["problem"] = " ".join(problems) or None
        return _subject_with_rows(request, state, sid, {eid: row}, status)

    try:
        cs = event_changeset(state.ctx.packs, e, form, base)
    except EditError as exc:
        return refused([], 400, exc.errors)
    return save(request, state, user, cs, commit_message("Edit event", cs.events[0].summary),
                f"/subjects/{sid}", refused)


@router.get("/subjects/{sid}/event/{eid}/remove")
def event_remove_form(sid: str, eid: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    found = _committed_event(state, sid, eid)
    if found is None:
        return _not_found(request, "event")
    e, base = found
    subject = state.ctx.registry().get(sid)
    return render(request, "event_remove_confirm.html",
                  {"subject": subject, "event": e, "base": base})


@router.post("/subjects/{sid}/event/{eid}/remove")
def event_remove(sid: str, eid: str, request: Request, user: CurrentUser,
                 base: Annotated[str, Form()] = "") -> Response:
    state = get_state(request)
    found = _committed_event(state, sid, eid)
    if found is None:
        return _not_found(request, "event")
    e, _ = found

    def refused(problems: list[str], status: int) -> Response:
        row = event_row(state, e, base=base)
        row["problem"] = " ".join(problems) or None
        return _subject_with_rows(request, state, sid, {eid: row}, status)

    return save(request, state, user, event_removal_changeset(eid, base),
                commit_message("Remove event", e.summary), f"/subjects/{sid}", refused)


# ------------------------------------------------------------------ archive


async def _posted_bases(request: Request) -> dict[str, str]:
    form = await request.form()
    return {k.removeprefix("base-"): str(v) for k, v in form.items() if k.startswith("base-")}


def _refused_on_subject_page(request: Request, state: AppState, sid: str):
    def refused(problems: list[str], status: int) -> Response:
        context = subject_context(state, sid)
        context["problems"] = problems
        return render(request, "subject.html", context, status_code=status)
    return refused


@router.get("/subjects/{sid}/archive")
def archive_form(sid: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    registry = state.ctx.registry()
    subject = registry.get(sid)
    if subject is None:
        return _not_found(request, "subject")
    taken = [d for d in registry.descendants(sid) if not d.archived]
    bases = [(x.id, subject_sha256(x)) for x in [subject, *taken]]
    return render(request, "archive_confirm.html",
                  {"subject": subject, "taken": taken, "bases": bases})


@router.post("/subjects/{sid}/archive")
async def archive_save(sid: str, request: Request, user: CurrentUser) -> Response:
    return await _archive(sid, request, user, archive=True)


@router.post("/subjects/{sid}/unarchive")
async def unarchive_save(sid: str, request: Request, user: CurrentUser) -> Response:
    return await _archive(sid, request, user, archive=False)


async def _archive(sid: str, request: Request, user: User, *, archive: bool) -> Response:
    state = get_state(request)
    registry = state.ctx.registry()
    subject = registry.get(sid)
    if subject is None:
        return _not_found(request, "subject")
    bases = await _posted_bases(request)
    refused = _refused_on_subject_page(request, state, sid)
    build = archive_changeset if archive else unarchive_changeset
    try:
        cs = build(registry, sid, bases)
    except EditError as exc:
        return refused([exc.message], 400)
    prefix = "Archive" if archive else "Unarchive"
    return save(request, state, user, cs, commit_message(prefix, subject.name),
                f"/subjects/{sid}", refused)


# ------------------------------------------------------------------ topic pages


def _topic_new_form(request: Request, *, title: str = "", body: str = "",
                    errors: dict[str, str] | None = None, problems: list[str] | None = None,
                    status: int = 200) -> Response:
    return render(request, "topic_new.html", {
        "title": title, "body": body, "errors": errors or {}, "problems": problems or [],
    }, status_code=status)


@router.get("/new/topic")
def topic_new_form(request: Request, user: CurrentUser) -> Response:
    return _topic_new_form(request)


@router.post("/new/topic")
def topic_new_save(request: Request, user: CurrentUser,
                   title: Annotated[str, Form()] = "",
                   body: Annotated[str, Form()] = "") -> Response:
    state = get_state(request)

    def refused(problems: list[str], status: int,
                errors: dict[str, str] | None = None) -> Response:
        return _topic_new_form(request, title=title, body=body, errors=errors,
                               problems=problems, status=status)

    try:
        cs, path = topic_new_changeset(state.ctx.root, title, body)
    except EditError as exc:
        return refused([], 400, exc.errors)
    url = "/topics/" + path.removeprefix("wiki/topics/").removesuffix(".md")
    return save(request, state, user, cs,
                commit_message("New topic", cs.page_edits[0].content[2:].split("\n")[0]),
                url, refused)


@router.get("/delete/topic/{path:path}")
def topic_delete_form(path: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    found = topic_file(state.ctx.root, path)
    if found is None:
        return _not_found(request, "topic")
    page_path, text = found
    return render(request, "topic_delete_confirm.html", {
        "title": _title(text, path), "path": path, "problems": [],
        "base_sha256": _sha((state.ctx.root / page_path).read_bytes()),
    })


@router.post("/delete/topic/{path:path}")
def topic_delete(path: str, request: Request, user: CurrentUser,
                 base_sha256: Annotated[str, Form()] = "") -> Response:
    state = get_state(request)
    found = topic_file(state.ctx.root, path)
    if found is None:
        return _not_found(request, "topic")
    page_path, text = found
    title = _title(text, path)

    def refused(problems: list[str], status: int) -> Response:
        return render(request, "topic_delete_confirm.html", {
            "title": title, "path": path, "problems": problems,
            "base_sha256": base_sha256}, status_code=status)

    try:
        cs = topic_delete_changeset(page_path, base_sha256)
    except ValueError:  # a base that is not a hash
        return refused([STALE], 409)
    return save(request, state, user, cs, commit_message("Delete topic", title),
                "/subjects", refused)
