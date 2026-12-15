"""The shared tool layer: what the agent (and later the UI and MCP) may read and propose.

Read tools never write. Write tools (``propose_*``, ``add_event``) only change the
pending changeset ``tctx.cs``, mutating its lists in place; every tool validates
fully before it touches the changeset, so a failed call leaves it unchanged.

``dispatch`` runs a tool from a model's tool call and always returns text: JSON for
structured results, plain text for page and file contents, and an error string
(never an exception) when the call is invalid.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from pydantic import ValidationError

from ocrwiki.ai.provider import ToolSpec
from ocrwiki.core.model import Event, Subject, event_path, load_event, new_ulid, slugify, unique_id
from ocrwiki.core.registry import Registry
from ocrwiki.proposals.apply import RepoContext
from ocrwiki.proposals.changeset import Changeset, NewSubject, PageEdit, build_registry

log = logging.getLogger(__name__)

TOPICS_DIR = "wiki/topics/"
MAX_PAGE_BYTES = 200_000
# A page that fits the write cap is always read whole (characters <= UTF-8 bytes).
MAX_READ_CHARS = MAX_PAGE_BYTES
MAX_RESULT_CHARS = 100_000  # JSON results (lists are shortened to fit)
MAX_SUBJECTS = 200
DEFAULT_EVENT_LIMIT = 20
MAX_EVENT_LIMIT = 100
EVENT_UPDATE_KEYS = ("date", "summary", "category", "fields", "subject", "kind", "tags")
_ULID_CHARS = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


class ToolError(Exception):
    """A bad tool call; the message goes back to the model."""


@dataclass
class ToolContext:
    ctx: RepoContext
    cs: Changeset
    source_refs: list[str]
    # pages read_page returned cut short; editing them would lose their tail
    truncated_reads: set[str] = field(default_factory=set)


# ------------------------------------------------------------------ helpers


def _planned_registry(tctx: ToolContext) -> Registry:
    """Committed registry plus the changeset's new subjects (those that fit)."""
    kept = [ns.subject for ns in tctx.cs.new_subjects if ns.decision != "match"]
    reg, _ = build_registry(tctx.ctx.registry(), kept)
    return reg


def _new_ids(tctx: ToolContext) -> set[str]:
    return {ns.subject.id for ns in tctx.cs.new_subjects}


def _check_page_path(tctx: ToolContext, path: str) -> str:
    if not (
        path.startswith("wiki/")
        and path.endswith(".md")
        and "\\" not in path
        and posixpath.normpath(path) == path
    ):
        raise ToolError(
            f"{path!r} is not a page path: pages are .md files under wiki/, written as a "
            "normalised repo-relative path (no '.' or '..' segments)"
        )
    if path.startswith(TOPICS_DIR):
        return path
    reg = _planned_registry(tctx)
    if path not in {reg.page_path(s.id) for s in reg.subjects}:
        raise ToolError(
            f"{path!r} is not a subject's page; a subject's page lives at its page_path "
            f"(see list_subjects), and other pages go under {TOPICS_DIR}"
        )
    return path


def _safe_file(tctx: ToolContext, rel: str) -> Path:
    """``root / rel``, refusing symlinks on the way and anything resolving outside
    the repo. ``rel`` must already be a validated, normalised relative path."""
    root = Path(tctx.ctx.root)
    cur = root
    for part in rel.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise ToolError(f"{rel!r}: symbolic links are not allowed")
    if not cur.resolve().is_relative_to(root.resolve()):
        raise ToolError(f"{rel!r} resolves outside the repository")
    return cur


def _parse_json_object(text: str | None, what: str) -> dict[str, Any]:
    if text is None or text.strip() == "":
        return {}
    try:
        value = json.loads(text)
    except ValueError as e:
        raise ToolError(f"{what} is not valid JSON: {e}") from e
    if not isinstance(value, dict):
        raise ToolError(f"{what} must be a JSON object")
    return value


def _validation_message(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "value"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


def _check_event(tctx: ToolContext, e: Event) -> None:
    errs = tctx.ctx.packs.validate_event(e, _planned_registry(tctx))
    if errs:
        raise ToolError("invalid event: " + "; ".join(errs))


def _committed_event(tctx: ToolContext, event_id: str) -> Event | None:
    if len(event_id) != 26 or not set(event_id) <= _ULID_CHARS:
        return None
    try:
        path = _safe_file(tctx, event_path(event_id))
    except ToolError:
        return None
    if not path.is_file():
        return None
    try:
        return load_event(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def _subject_dict(s: Subject, reg: Registry, pending: bool) -> dict[str, Any]:
    return {
        "id": s.id,
        "type": s.type,
        "name": s.name,
        "aliases": s.aliases,
        "parent": s.parent,
        "fields": s.fields,
        "page_path": reg.page_path(s.id),
        "pending": pending,
        "archived": s.archived,
    }


# ------------------------------------------------------------------ read tools


def list_subjects(tctx: ToolContext, query: str | None = "") -> list[dict]:
    reg = _planned_registry(tctx)
    new = _new_ids(tctx)
    subjects = reg.find(query) if query and query.strip() else reg.subjects
    out: list[dict] = [_subject_dict(s, reg, s.id in new) for s in subjects[:MAX_SUBJECTS]]
    if len(subjects) > MAX_SUBJECTS:
        out.append(_more(len(subjects) - MAX_SUBJECTS, "narrow the query"))
    return out


def read_page(tctx: ToolContext, path: str) -> str:
    _check_page_path(tctx, path)
    edit = next((pe for pe in tctx.cs.page_edits if pe.path == path), None)
    if edit is not None:
        text = edit.content
    else:
        f = _safe_file(tctx, path)
        if not f.is_file():
            raise ToolError("no such page")
        text = f.read_text(encoding="utf-8", errors="replace")
    if len(text) > MAX_READ_CHARS:
        tctx.truncated_reads.add(path)
        text = (text[:MAX_READ_CHARS] + f"\n[truncated at {MAX_READ_CHARS} characters; "
                "this page is too long to edit with propose_page_edit]")
    return text


def search(tctx: ToolContext, query: str) -> list[dict]:
    return [
        {"kind": h.kind, "ref": h.ref, "title": h.title, "snippet": h.snippet}
        for h in tctx.ctx.index.search(query)
    ]


def list_events(tctx: ToolContext, subject_id: str, limit: int | None = None) -> list[dict]:
    if subject_id not in _planned_registry(tctx):
        raise ToolError(f"unknown subject {subject_id!r}")
    limit = DEFAULT_EVENT_LIMIT if limit is None else max(1, min(limit, MAX_EVENT_LIMIT))
    cs = tctx.cs
    changed = {e.id for e in cs.events} | set(cs.removed_events)
    rows = [(e, True) for e in cs.events if e.subject == subject_id]
    rows += [(e, False) for e in tctx.ctx.index.events_for(subject_id) if e.id not in changed]
    rows.sort(key=lambda r: (r[0].date, r[0].id), reverse=True)
    return [{**e.model_dump(mode="json"), "pending": p} for e, p in rows[:limit]]


def read_agents_md(tctx: ToolContext) -> str:
    f = _safe_file(tctx, "AGENTS.md")
    if not f.is_file():
        return "(this repository has no AGENTS.md)"
    text = f.read_text(encoding="utf-8", errors="replace")
    if len(text) > MAX_READ_CHARS:
        text = text[:MAX_READ_CHARS] + f"\n[truncated at {MAX_READ_CHARS} characters]"
    return text


# ------------------------------------------------------------------ write tools


def propose_subject(
    tctx: ToolContext,
    type: str,
    name: str,
    aliases: list[str] | None = None,
    parent: str | None = None,
    fields_json: str | None = None,
) -> dict:
    fields = _parse_json_object(fields_json, "fields_json")
    if not name.strip():
        raise ToolError("name must not be empty")
    committed = tctx.ctx.registry()
    taken = {s.id for s in committed.subjects} | _new_ids(tctx)
    sid = unique_id(slugify(name), taken)
    try:
        subject = Subject(id=sid, type=type, name=name.strip(), aliases=aliases or [],
                          parent=parent, fields=fields)
    except ValidationError as e:
        raise ToolError("invalid subject: " + _validation_message(e)) from e
    reg = _planned_registry(tctx)
    if parent is not None and parent not in reg:
        raise ToolError(f"unknown parent {parent!r}")
    reg.add(subject)
    errs = tctx.ctx.packs.validate_subject(subject, reg)
    if errs:
        raise ToolError("invalid subject: " + "; ".join(errs))
    path = reg.page_path(sid)
    content = tctx.ctx.packs.render_template(type, subject)
    tctx.cs.new_subjects.append(NewSubject(subject=subject))
    tctx.cs.page_edits.append(PageEdit(path=path, base_sha256=None, content=content))
    return {"id": sid, "page_path": path}


def add_event(
    tctx: ToolContext,
    subject: str,
    kind: str,
    date: str,
    summary: str,
    category: str | None = None,
    fields_json: str | None = None,
    sources: list[str] | None = None,
    tags: list[str] | None = None,
) -> dict:
    fields = _parse_json_object(fields_json, "fields_json")
    try:
        e = Event(id=new_ulid(), date=date, subject=subject, kind=kind, summary=summary,
                  category=category, fields=fields,
                  sources=list(tctx.source_refs) if sources is None else sources,
                  tags=tags or [])
    except ValidationError as err:
        raise ToolError("invalid event: " + _validation_message(err)) from err
    _check_event(tctx, e)
    tctx.cs.events.append(e)
    return {"id": e.id}


def propose_event_update(tctx: ToolContext, id: str, changes_json: str) -> dict:
    changes = _parse_json_object(changes_json, "changes_json")
    unknown = sorted(set(changes) - set(EVENT_UPDATE_KEYS))
    if unknown:
        raise ToolError(f"cannot change {', '.join(unknown)}; allowed keys: "
                        + ", ".join(EVENT_UPDATE_KEYS))
    if not changes:
        raise ToolError("changes_json has no changes")
    pos, base = _event_to_change(tctx, id)
    try:
        updated = Event.model_validate({**base.model_dump(mode="json"), **changes})
    except ValidationError as err:
        raise ToolError("invalid event: " + _validation_message(err)) from err
    if pos is None:  # a committed event: the changeset now cites the current item too
        extra = [ref for ref in tctx.source_refs if ref not in updated.sources]
        updated = updated.model_copy(update={"sources": [*updated.sources, *extra]})
    _check_event(tctx, updated)
    _put_event(tctx, pos, updated)
    return {"id": id}


def propose_event_source(tctx: ToolContext, id: str) -> dict:
    """Cite the current source on an existing event, for a copy of something already
    recorded. Sources are only ever added, so an event never loses its provenance."""
    pos, base = _event_to_change(tctx, id)
    extra = [ref for ref in tctx.source_refs if ref not in base.sources]
    if not extra:
        raise ToolError(f"event {id} already cites this source")
    updated = base.model_copy(update={"sources": [*base.sources, *extra]})
    _put_event(tctx, pos, updated)
    return {"id": id, "sources": updated.sources}


def _event_to_change(tctx: ToolContext, id: str) -> tuple[int | None, Event]:
    """The event as it stands, with its position in the changeset (None if committed)."""
    cs = tctx.cs
    if id in cs.removed_events:
        raise ToolError(f"event {id} is being removed in this changeset")
    pos = next((i for i, e in enumerate(cs.events) if e.id == id), None)
    base = cs.events[pos] if pos is not None else _committed_event(tctx, id)
    if base is None:
        raise ToolError(f"no such event {id!r}")
    return pos, base


def _note_event_base(tctx: ToolContext, id: str) -> None:
    """Record the committed event file's hash the first time the changeset takes
    the event, so approval fails as stale if the event changes meanwhile."""
    if id in tctx.cs.event_bases:
        return
    data = _safe_file(tctx, event_path(id)).read_bytes()
    tctx.cs.event_bases[id] = hashlib.sha256(data).hexdigest()


def _put_event(tctx: ToolContext, pos: int | None, e: Event) -> None:
    if pos is None:
        _note_event_base(tctx, e.id)
        tctx.cs.events.append(e)
    else:
        tctx.cs.events[pos] = e


def propose_event_removal(tctx: ToolContext, id: str) -> dict:
    cs = tctx.cs
    in_cs = any(e.id == id for e in cs.events)
    committed = _committed_event(tctx, id) is not None
    if not in_cs and not committed:
        raise ToolError(f"no such event {id!r}")
    cs.events[:] = [e for e in cs.events if e.id != id]
    if committed and id not in cs.removed_events:
        _note_event_base(tctx, id)
        cs.removed_events.append(id)
    return {"id": id, "removed": True}


def propose_page_edit(tctx: ToolContext, path: str, content: str) -> dict:
    _check_page_path(tctx, path)
    if len(content.encode("utf-8")) > MAX_PAGE_BYTES:
        raise ToolError(f"page content is over {MAX_PAGE_BYTES} bytes; split the page")
    if path in tctx.truncated_reads:
        raise ToolError(f"{path} was too long to read whole, so it cannot be rewritten "
                        "safely; leave it unchanged and mention it in your summary")
    for pe in tctx.cs.page_edits:
        if pe.path == path:
            pe.content = content
            return {"ok": True}
    f = _safe_file(tctx, path)
    base = hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() else None
    tctx.cs.page_edits.append(PageEdit(path=path, base_sha256=base, content=content))
    return {"ok": True}


# ------------------------------------------------------------------ specs


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": list(props),
            "additionalProperties": False}


def _opt(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


_STR = {"type": "string"}
_STRS = {"type": "array", "items": {"type": "string"}}
_PATH = {"type": "string", "description": "repo-relative page path, e.g. wiki/<id>.md"}

FINISH = "finish"

TOOL_SPECS: list[ToolSpec] = [
    ToolSpec("list_subjects",
             "List subjects (committed, plus new ones pending in this changeset). "
             "query filters by id, name or alias substring; null or \"\" lists all.",
             _obj({"query": _opt(_STR)})),
    ToolSpec("read_page",
             "Read a wiki page as it will be after this changeset (your edits included).",
             _obj({"path": _PATH})),
    ToolSpec("search", "Full-text search over events, pages and document text.",
             _obj({"query": _STR})),
    ToolSpec("list_events",
             "List a subject's events, newest first; events pending in this changeset "
             "are marked pending. limit defaults to 20 (max 100).",
             _obj({"subject_id": _STR, "limit": _opt({"type": "integer"})})),
    ToolSpec("read_agents_md", "Read the repository's AGENTS.md rules.", _obj({})),
    ToolSpec("propose_subject",
             "Propose a new subject (the reviewer decides). Creates its page from the "
             "type's template. Only after checking list_subjects for an existing match.",
             _obj({
                 "type": {"type": "string", "description": "qualified subject type"},
                 "name": _STR,
                 "aliases": _opt(_STRS),
                 "parent": _opt({"type": "string", "description": "parent subject id"}),
                 "fields_json": _opt({"type": "string",
                                      "description": "JSON object text of the type's fields"}),
             })),
    ToolSpec("add_event",
             "Add a ledger event to the changeset. sources defaults to the current source.",
             _obj({
                 "subject": {"type": "string", "description": "subject id"},
                 "kind": {"type": "string", "description": "qualified event kind, or note"},
                 "date": {"type": "string", "description": "YYYY-MM-DD"},
                 "summary": _STR,
                 "category": _opt({"type": "string", "description": "qualified category"}),
                 "fields_json": _opt({"type": "string",
                                      "description": "JSON object text of the kind's fields"}),
                 "sources": _opt(_STRS),
                 "tags": _opt(_STRS),
             })),
    ToolSpec("propose_event_update",
             "Change an event (pending or committed). changes_json is a JSON object with "
             "any of: " + ", ".join(EVENT_UPDATE_KEYS) + ".",
             _obj({"id": _STR, "changes_json": _STR})),
    ToolSpec("propose_event_source",
             "Cite the current source on an existing event (pending or committed), when "
             "the source is another copy of something already recorded, or more about it (an "
             "explanation or correction from the owner): a receipt for an invoiced job, "
             "a photo of a scanned bill. Adds no event and changes nothing "
             "else; existing sources are kept.",
             _obj({"id": _STR})),
    ToolSpec("propose_event_removal",
             "Remove an event: drops a pending one, or marks a committed one for deletion.",
             _obj({"id": _STR})),
    ToolSpec("propose_page_edit",
             "Replace a page's whole content (a subject's page_path or a page under "
             "wiki/topics/). Keep the ledger section between the markers exactly as it is.",
             _obj({"path": _PATH, "content": _STR})),
    ToolSpec(FINISH,
             "Call when the changeset is complete. The checks run; any problems come back "
             "as the result for you to fix.",
             _obj({"summary": {"type": "string",
                               "description": "one or two sentences for the reviewer"},
                   "title": _opt({"type": "string",
                                  "description": "a short, specific title for this occurrence, "
                                                 "e.g. 'Gutters cleaned, Smith & Sons "
                                                 "second visit'"})})),
]

_SPECS = {s.name: s for s in TOOL_SPECS}

_TOOLS: dict[str, Callable[..., Any]] = {
    "list_subjects": list_subjects,
    "read_page": read_page,
    "search": search,
    "list_events": list_events,
    "read_agents_md": read_agents_md,
    "propose_subject": propose_subject,
    "add_event": add_event,
    "propose_event_update": propose_event_update,
    "propose_event_source": propose_event_source,
    "propose_event_removal": propose_event_removal,
    "propose_page_edit": propose_page_edit,
}


# ------------------------------------------------------------------ dispatch


def _error(message: str) -> tuple[str, bool]:
    return f"Error: {message}", True


def _more(n: int, hint: str) -> dict[str, Any]:
    return {"truncated": f"{n} more not shown; {hint}"}


def _dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _encode(result: Any) -> str:
    """Strings pass through (the tools cap them). JSON lists that are too long are
    shortened by whole items, with a ``truncated`` marker; JSON is never cut."""
    if isinstance(result, str):
        return result
    text = _dumps(result)
    if isinstance(result, list) and len(text) > MAX_RESULT_CHARS:
        keep = len(result)
        while keep > 0 and len(text) > MAX_RESULT_CHARS:
            keep //= 2
            text = _dumps([*result[:keep], _more(len(result) - keep, "result was too large")])
    return text


def _schema_errors(spec: ToolSpec, args: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(spec.input_schema)
    out = []
    for err in validator.iter_errors(args):
        where = ".".join(str(p) for p in err.absolute_path)
        out.append(f"{where}: {err.message}" if where else err.message)
    return out


def call_tool(tctx: ToolContext, name: str, input: Any) -> tuple[str, bool]:
    """Run tool ``name``; returns (result text, is_error). Never raises."""
    fn = _TOOLS.get(name)
    if fn is None:
        if name == FINISH:
            return _error("finish is handled by the agent loop")
        return _error(f"unknown tool {name!r}; tools: {', '.join(sorted(_SPECS))}")
    if not isinstance(input, dict):
        return _error("tool input must be a JSON object")
    spec = _SPECS[name]
    args = dict(input)
    # Tolerate omitted optional parameters (strict tools always send them, as null).
    for key, prop in spec.input_schema["properties"].items():
        if key not in args and {"type": "null"} in prop.get("anyOf", []):
            args[key] = None
    errs = _schema_errors(spec, args)
    if errs:
        return _error(f"invalid input for {name}: " + "; ".join(errs))
    try:
        return _encode(fn(tctx, **args)), False
    except ToolError as e:
        return _error(str(e))
    except ValidationError as e:
        return _error(_validation_message(e))
    except Exception as e:  # a bug in a tool must not crash the agent
        log.exception("tool %s failed", name)
        return _error(f"internal error in {name}: {type(e).__name__}: {e}")


def dispatch(tctx: ToolContext, name: str, input: Any) -> str:
    return call_tool(tctx, name, input)[0]
