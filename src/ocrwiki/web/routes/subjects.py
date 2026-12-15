"""The subject tree, subject pages and topic pages."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from ocrwiki.core.model import Subject, event_path, subject_sha256
from ocrwiki.core.registry import Registry
from ocrwiki.web.deps import CurrentUser, get_state, render
from ocrwiki.web.event_edit import event_row
from ocrwiki.web.htmx import wants_partial
from ocrwiki.web.routes.home import facts_line
from ocrwiki.wiki.render import render_page

router = APIRouter()

RAW_RE = re.compile(r"^raw/([0-9a-f]{64})\.(?:pdf|jpg|png|webp|heic)$")
NOTE_RE = re.compile(r"^raw/notes/([0-9A-HJKMNP-TV-Z]{26})\.md$")
TOPIC_PREFIX = "wiki/topics/"
TOPIC_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
HISTORY_LINES = 10


def error_page(request: Request, title: str, message: str, status: int) -> Response:
    return render(request, "error.html", {"title": title, "message": message}, status_code=status)


def make_link_map(registry: Registry) -> Callable[[str], str | None]:
    """Maps a repo-relative path a page links to onto a URL of the web UI (or None)."""
    pages = {registry.page_path(s.id): s.id for s in registry.subjects}

    def link_map(path: str) -> str | None:
        if path in pages:
            return f"/subjects/{pages[path]}"
        if path.startswith(TOPIC_PREFIX) and path.endswith(".md"):
            rest = path[len(TOPIC_PREFIX):-3]
            if rest and all(TOPIC_SEGMENT.fullmatch(p) for p in rest.split("/")):
                return f"/topics/{rest}"
            return None
        if m := RAW_RE.fullmatch(path):
            return f"/files/{m.group(1)}"
        if m := NOTE_RE.fullmatch(path):
            return f"/files/note/{m.group(1)}"
        return None

    return link_map


def source_url(ref: str) -> str | None:
    """The UI URL of an event source ref (``sha256:<hash>`` or ``note:<id>``)."""
    kind, _, value = ref.partition(":")
    if kind == "sha256":
        return f"/files/{value}"
    if kind == "note":
        return f"/files/note/{value}"
    return None


def tree(subjects: list[Subject]) -> list[dict[str, Any]]:
    """Nested nodes ``{subject, children}``; a subject whose parent is not in
    ``subjects`` is a root (so a filtered list stays flat)."""
    ids = {s.id for s in subjects}
    nodes: dict[str, dict[str, Any]] = {s.id: {"subject": s, "children": []} for s in subjects}
    roots: list[dict[str, Any]] = []
    for s in subjects:
        if s.parent in ids:
            nodes[s.parent]["children"].append(nodes[s.id])
        else:
            roots.append(nodes[s.id])
    return roots


@router.get("/subjects", response_class=HTMLResponse)
def subjects_list(request: Request, user: CurrentUser, q: str = "",
                  archived: str = "") -> Response:
    """Archived subjects are left out unless asked for (``?archived=1``) or searched."""
    registry = get_state(request).ctx.registry()
    q = q.strip()
    show_archived = archived == "1"
    found = registry.find(q) if q else registry.subjects
    if not q and not show_archived:
        found = [s for s in found if not s.archived]
    hidden = sum(1 for s in registry.subjects if s.archived)
    context = {"roots": tree(found), "q": q, "show_archived": show_archived,
               "archived_count": hidden}
    template = "_subject_tree.html" if wants_partial(request) else "subjects.html"
    return render(request, template, context)


def _read_text(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def inside(registry: Registry, subject_id: str) -> list[dict[str, Any]]:
    """Tree nodes of what's under a subject, leaving out anything archived and
    anything under an archived subject below it."""
    shown = []
    for d in registry.descendants(subject_id):
        chain = [d]
        for a in reversed(registry.ancestors(d.id)):  # nearest ancestor first
            if a.id == subject_id:
                break
            chain.append(a)
        if not any(x.archived for x in chain):
            shown.append(d)
    return tree(shown)


def subject_context(state, subject_id: str,
                    rows: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The subject page's template context, or None for an unknown subject. ``rows``
    replaces the editable rows of some events (a refused edit, with its errors)."""
    registry = state.ctx.registry()
    subject = registry.get(subject_id)
    if subject is None:
        return None
    page_path = registry.page_path(subject_id)
    nodes = inside(registry, subject_id)
    text = _read_text(state.ctx.root / page_path)
    body = render_page(text, page_path, make_link_map(registry)) if text is not None else None
    out_rows = []
    for e in state.ctx.index.events_for(subject_id):
        f = state.ctx.root / event_path(e.id)
        base = hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() else ""
        row = (rows or {}).get(e.id) or event_row(state, e, base=base, registry=registry)
        row["sources"] = [(r, source_url(r)) for r in e.sources]
        out_rows.append(row)
    return {
        "subject": subject,
        "ancestors": registry.ancestors(subject_id),
        "inside": nodes,
        # what the home card shows: everything here and inside, linked to the Ledger
        "rollup": facts_line(state, subject_id) if nodes else None,
        "body": body,
        "rows": out_rows,
        "categories": state.ctx.packs.categories(),
        "history": state.ctx.repo.log_for(page_path, HISTORY_LINES),
        "page_path": page_path,
        "edit_url": f"/subjects/{subject_id}/edit" if text is not None else None,
        "fields": sorted(subject.fields.items()),
        # the subject hashes an unarchive is made against
        "unarchive_bases": [(x.id, subject_sha256(x)) for x in
                            [subject, *(d for d in registry.descendants(subject_id)
                                        if d.archived and d.archived_with == subject_id)]],
        "problems": [],
    }


@router.get("/subjects/{subject_id}", response_class=HTMLResponse)
def subject_page(subject_id: str, request: Request, user: CurrentUser) -> Response:
    context = subject_context(get_state(request), subject_id)
    if context is None:
        return error_page(request, "Not found", "No such subject.", 404)
    return render(request, "subject.html", context)


def topic_file(root: Path, path: str) -> tuple[str, str] | None:
    """(page path, text) of the topic page at URL path ``path``, or None if the path
    is not a safe topic path or the page does not exist."""
    if not all(TOPIC_SEGMENT.fullmatch(p) and ".." not in p for p in path.split("/")):
        return None
    page_path = f"{TOPIC_PREFIX}{path}.md"
    real_root = root.resolve()
    topics = root / "wiki" / "topics"
    file = root / page_path
    inside = (topics.resolve() == real_root / "wiki" / "topics"
              and file.resolve().is_relative_to(real_root))
    text = _read_text(file) if inside else None
    return None if text is None else (page_path, text)


@router.get("/topics/{path:path}", response_class=HTMLResponse)
def topic_page(path: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    found = topic_file(state.ctx.root, path)
    if found is None:
        return error_page(request, "Not found", "No such topic.", 404)
    page_path, text = found
    body = render_page(text, page_path, make_link_map(state.ctx.registry()))
    history = state.ctx.repo.log_for(page_path, HISTORY_LINES)
    context = {"body": body, "title": path, "history": history, "page_path": page_path,
               "edit_url": f"/edit/topic/{path}"}
    return render(request, "topic.html", context)
