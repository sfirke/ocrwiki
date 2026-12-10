"""The subject tree, subject pages and topic pages."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from ocrwiki.core.model import Subject
from ocrwiki.core.registry import Registry
from ocrwiki.web import flash as _flash  # noqa: F401  (registers the flash_message global)
from ocrwiki.web.deps import CurrentUser, get_state, render
from ocrwiki.wiki.render import render_page

router = APIRouter()

RAW_RE = re.compile(r"^raw/([0-9a-f]{64})\.(?:pdf|jpg|png|webp|heic)$")
NOTE_RE = re.compile(r"^raw/notes/([0-9A-HJKMNP-TV-Z]{26})\.md$")
TOPIC_PREFIX = "wiki/topics/"
TOPIC_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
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
            if rest and all(TOPIC_SEGMENT.match(p) for p in rest.split("/")):
                return f"/topics/{rest}"
            return None
        if m := RAW_RE.match(path):
            return f"/files/{m.group(1)}"
        if m := NOTE_RE.match(path):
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


def wants_partial(request: Request) -> bool:
    return bool(request.headers.get("HX-Request")) and not request.headers.get(
        "HX-History-Restore-Request"
    )


@router.get("/subjects", response_class=HTMLResponse)
def subjects_list(request: Request, user: CurrentUser, q: str = "") -> Response:
    registry = get_state(request).ctx.registry()
    q = q.strip()
    found = registry.find(q) if q else registry.subjects
    context = {"roots": tree(found), "q": q}
    template = "_subject_tree.html" if wants_partial(request) else "subjects.html"
    return render(request, template, context)


def _read_text(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


@router.get("/subjects/{subject_id}", response_class=HTMLResponse)
def subject_page(subject_id: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    registry = state.ctx.registry()
    subject = registry.get(subject_id)
    if subject is None:
        return error_page(request, "Not found", "No such subject.", 404)
    page_path = registry.page_path(subject_id)
    text = _read_text(state.ctx.root / page_path)
    body = render_page(text, page_path, make_link_map(registry)) if text is not None else None
    events = state.ctx.index.events_for(subject_id)
    context = {
        "subject": subject,
        "ancestors": registry.ancestors(subject_id),
        "body": body,
        "events": [(e, [(r, source_url(r)) for r in e.sources]) for e in events],
        "history": state.ctx.repo.log_for(page_path, HISTORY_LINES),
        "page_path": page_path,
        "fields": sorted(subject.fields.items()),
    }
    return render(request, "subject.html", context)


@router.get("/topics/{path:path}", response_class=HTMLResponse)
def topic_page(path: str, request: Request, user: CurrentUser) -> Response:
    state = get_state(request)
    if not all(TOPIC_SEGMENT.match(p) and ".." not in p for p in path.split("/")):
        return error_page(request, "Not found", "No such topic.", 404)
    page_path = f"{TOPIC_PREFIX}{path}.md"
    base = (state.ctx.root / "wiki" / "topics").resolve()
    file = state.ctx.root / page_path
    text = _read_text(file) if file.resolve().is_relative_to(base) else None
    if text is None:
        return error_page(request, "Not found", "No such topic.", 404)
    body = render_page(text, page_path, make_link_map(state.ctx.registry()))
    history = state.ctx.repo.log_for(page_path, HISTORY_LINES)
    context = {"body": body, "title": path, "history": history, "page_path": page_path}
    return render(request, "topic.html", context)
