"""The pending changeset an ingest produces, and the edits a reviewer makes to it.

A ``Changeset`` round-trips through JSON (``model_dump_json`` /
``model_validate_json``) so it can be stored in app.db.

Its methods are pure: they never change ``self`` and return a new ``Changeset``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from ocrwiki.core.model import Event, Subject, slugify, unique_id
from ocrwiki.core.registry import Registry
from ocrwiki.packs.loader import PackSet

_HASH = r"^[0-9a-f]{64}$"
_ULID = r"^[0-9A-HJKMNP-TV-Z]{26}$"

EventId = Annotated[str, Field(pattern=_ULID)]


class RawFile(BaseModel):
    hash: str = Field(pattern=_HASH)
    ext: str = Field(pattern=r"^[a-z0-9]+$")
    # a plain file name in the staging dir: no '/' or '\', not '.', '..' or hidden
    staged_name: str = Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")
    # the uploaded file name, as cleaned by ``clean_title``
    name: str | None = None

    @property
    def path(self) -> str:
        return f"raw/{self.hash}.{self.ext}"

    @property
    def ref(self) -> str:
        return f"sha256:{self.hash}"


class UnreadableFile(BaseModel):
    hash: str = Field(pattern=_HASH)
    reason: str


class NoteFile(BaseModel):
    id: str = Field(pattern=_ULID)
    text: str

    @property
    def path(self) -> str:
        return f"raw/notes/{self.id}.md"

    @property
    def ref(self) -> str:
        return f"note:{self.id}"


class Extracted(BaseModel):
    hash: str = Field(pattern=_HASH)
    text: str
    fields: dict[str, Any]
    method: Literal["text-layer", "vision"]


class PageEdit(BaseModel):
    path: str
    base_sha256: str | None = Field(default=None, pattern=_HASH)  # None = new page
    content: str


class PageRemoval(BaseModel):
    path: str
    base_sha256: str = Field(pattern=_HASH)


class NewSubject(BaseModel):
    subject: Subject
    decision: Literal["pending", "accept", "match"] = "pending"
    match_to: str | None = None


def extracted_files(x: Extracted) -> dict[str, str]:
    """The repo files an ``Extracted`` record is written as."""
    meta = {"method": x.method, "fields": x.fields}
    return {
        f"extracted/{x.hash}.txt": x.text,
        f"extracted/{x.hash}.json": json.dumps(meta, indent=2, sort_keys=True) + "\n",
    }


def _rewrite_refs(schema: dict[str, Any], value: Any, mapping: dict[str, str]) -> Any:
    """Replace subject ids in a pack's reference fields (``x-reference``)."""
    if isinstance(value, str) and "x-reference" in schema:
        return mapping.get(value, value)
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        return {k: _rewrite_refs(props.get(k) or {}, v, mapping) for k, v in value.items()}
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [_rewrite_refs(schema["items"], v, mapping) for v in value]
    return value


def build_registry(
    base: Registry, subjects: Iterable[Subject]
) -> tuple[Registry, list[tuple[Subject, str]]]:
    """``base`` plus ``subjects``, added parents first (one fixed, topological order).

    Subjects that can't be added are returned with the reason instead of raising:
    an id already taken, or a parent that is unknown (or itself couldn't be added).
    """
    reg = Registry(base.subjects)
    skipped: list[tuple[Subject, str]] = []
    seen: set[str] = set()
    todo: list[Subject] = []
    for s in subjects:
        if s.id in base or s.id in seen:
            skipped.append((s, f"id {s.id!r} is already taken; pick another id"))
        else:
            todo.append(s)
        seen.add(s.id)
    progress = True
    while todo and progress:
        progress = False
        for s in list(todo):
            if s.parent is None or s.parent in reg:
                reg.add(s)
                todo.remove(s)
                progress = True
    for s in todo:
        if s.parent in seen:
            reason = f"parent {s.parent!r} could not be added (see its error, or a cycle)"
        else:
            reason = f"unknown parent {s.parent!r}"
        skipped.append((s, reason))
    return reg, skipped


def _new_page_paths(registry: Registry, new: list[NewSubject]) -> dict[str, str]:
    """Page path of each new subject that fits in the registry (all decisions)."""
    reg, _ = build_registry(registry, [ns.subject for ns in new])
    return {ns.subject.id: reg.page_path(ns.subject.id)
            for ns in new if reg.get(ns.subject.id) is ns.subject}


def _move_new_pages(edits: list[PageEdit], moves: dict[str, str]) -> None:
    """Re-path edits of new pages (``base_sha256`` None) by an old → new path map."""
    for pe in edits:
        if pe.base_sha256 is None and pe.path in moves:
            pe.path = moves[pe.path]


class Changeset(BaseModel):
    raw: list[RawFile] = []
    notes: list[NoteFile] = []
    extracted: list[Extracted] = []
    unreadable: list[UnreadableFile] = []
    new_subjects: list[NewSubject] = []
    events: list[Event] = []  # new events, or updates to committed ones (same id)
    page_edits: list[PageEdit] = []
    removed_events: list[EventId] = []  # ids of committed events to delete
    # committed subjects replaced by id (hand edits: details, archive)
    subject_updates: list[Subject] = []
    removed_pages: list[PageRemoval] = []  # topic pages to delete
    # base hashes: what each change was made against, so a newer change is not
    # silently overwritten (checked as "stale"); a missing entry is not checked
    subject_bases: dict[str, str] = {}  # subject id -> subject_sha256
    event_bases: dict[str, str] = {}  # event id -> sha256 of its committed file
    # who or what the uploader said the source is for (a subject's name); a hint, not a rule
    about: str | None = Field(default=None, max_length=200)

    def undecided_subjects(self) -> list[NewSubject]:
        return [ns for ns in self.new_subjects if ns.decision == "pending"]

    def _remap_refs(self, mapping: dict[str, str], packs: PackSet) -> None:
        """In place on a copy: event subjects, new-subject parents and reference fields."""
        for e in self.events:
            e.subject = mapping.get(e.subject, e.subject)
            kind = packs.event_kind(e.kind)
            if kind is not None:
                e.fields = _rewrite_refs(kind.fields, e.fields, mapping)
        for ns in self.new_subjects:
            s = ns.subject
            if s.parent is not None:
                s.parent = mapping.get(s.parent, s.parent)
            st = packs.subject_type(s.type)
            if st is not None:
                s.fields = _rewrite_refs(st.fields, s.fields, mapping)

    def rename_new_subject(
        self, old_id: str, new_name: str, taken: set[str], registry: Registry, packs: PackSet
    ) -> Changeset:
        """Rename a new subject: new name, and an id re-slugged from it that is unique
        against ``taken``, the registry and the other new subjects.

        Event subjects, child new-subjects' parents and pack reference fields are
        rewritten. New-page edits (``base_sha256`` None) at the page paths of the
        subject and its new descendants move to their new paths; edits of committed
        pages never move.
        """
        out = self.model_copy(deep=True)
        target = next((ns for ns in out.new_subjects if ns.subject.id == old_id), None)
        if target is None:
            raise KeyError(old_id)
        before = _new_page_paths(registry, out.new_subjects)
        others = {ns.subject.id for ns in out.new_subjects if ns is not target}
        all_taken = set(taken) | {s.id for s in registry.subjects} | others
        new_id = unique_id(slugify(new_name), all_taken)
        old_name = target.subject.name
        target.subject.id = new_id
        target.subject.name = new_name
        out._remap_refs({old_id: new_id}, packs)
        after = _new_page_paths(registry, out.new_subjects)
        moves = {}
        for sid, old_path in before.items():
            new_path = after.get(new_id if sid == old_id else sid)
            if new_path is not None and new_path != old_path:
                moves[old_path] = new_path
        _move_new_pages(out.page_edits, moves)
        own_page = after.get(new_id)
        for pe in out.page_edits:  # a title that was the old name follows the rename
            if pe.base_sha256 is None and pe.path == own_page:
                first, nl, rest = pe.content.partition("\n")
                if first.strip() == f"# {old_name}":
                    pe.content = f"# {new_name}{nl}{rest}"
        return out

    def apply_subject_decisions(self, registry: Registry, packs: PackSet) -> Changeset:
        """Resolve "match" decisions: drop each matched new subject and its new page,
        and point its events, child new subjects and reference fields at ``match_to``.

        New pages of the remaining new subjects move to their paths in the planned
        registry after all decisions (so nested matches land correctly). A match
        whose ``match_to`` is missing or not in ``registry`` is left in place for the
        checks to report. "accept" and "pending" subjects are kept as they are.
        """
        out = self.model_copy(deep=True)
        matched = {
            ns.subject.id: ns.match_to
            for ns in out.new_subjects
            if ns.decision == "match" and ns.match_to and ns.match_to in registry
        }
        if not matched:
            return out
        before = _new_page_paths(registry, out.new_subjects)
        dropped = {before[sid] for sid in matched if sid in before}
        out.page_edits = [pe for pe in out.page_edits
                          if not (pe.base_sha256 is None and pe.path in dropped)]
        out.new_subjects = [ns for ns in out.new_subjects if ns.subject.id not in matched]
        out._remap_refs(matched, packs)
        after = _new_page_paths(registry, out.new_subjects)
        moves = {before[sid]: after[sid] for sid in after
                 if sid in before and before[sid] != after[sid]}
        _move_new_pages(out.page_edits, moves)
        return out
