"""The pending changeset an ingest produces, and the edits a reviewer makes to it.

A ``Changeset`` round-trips through JSON (``model_dump_json`` /
``model_validate_json``) so it can be stored in app.db.

Its methods are pure: they never change ``self`` and return a new ``Changeset``.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from ocrwiki.core.model import Event, Subject, slugify, unique_id
from ocrwiki.core.registry import Registry
from ocrwiki.packs.loader import PackSet

_HASH = r"^[0-9a-f]{64}$"
_ULID = r"^[0-9A-HJKMNP-TV-Z]{26}$"


class RawFile(BaseModel):
    hash: str = Field(pattern=_HASH)
    ext: str = Field(pattern=r"^[a-z0-9]+$")
    staged_name: str = Field(pattern=r"^[^/\\]+$")  # a file in the staging dir

    @property
    def path(self) -> str:
        return f"raw/{self.hash}.{self.ext}"

    @property
    def ref(self) -> str:
        return f"sha256:{self.hash}"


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


def _subject_parts(path: str) -> list[str] | None:
    """Path segments of a subject page path (under wiki/, not wiki/topics/), else None."""
    if not path.startswith("wiki/") or path.startswith("wiki/topics/"):
        return None
    return path.split("/")


def _is_page_of(path: str, sid: str) -> bool:
    parts = _subject_parts(path)
    return parts is not None and parts[-1] == f"{sid}.md"


def _child_tail(path: str, sid: str) -> list[str] | None:
    """For a page below ``sid``'s directory, the segments after it; else None."""
    parts = _subject_parts(path)
    if parts is None:
        return None
    dirs = parts[1:-1]
    if sid not in dirs:
        return None
    return parts[1 + dirs.index(sid) + 1:]


class Changeset(BaseModel):
    raw: list[RawFile] = []
    notes: list[NoteFile] = []
    extracted: list[Extracted] = []
    new_subjects: list[NewSubject] = []
    events: list[Event] = []  # new events, or updates to committed ones (same id)
    page_edits: list[PageEdit] = []
    removed_events: list[str] = []  # ids of committed events to delete

    def undecided_subjects(self) -> list[NewSubject]:
        return [ns for ns in self.new_subjects if ns.decision == "pending"]

    def _remap_refs(self, mapping: dict[str, str], packs: PackSet | None) -> None:
        """In place on a copy: event subjects, new-subject parents and reference fields."""
        for e in self.events:
            e.subject = mapping.get(e.subject, e.subject)
            kind = packs.event_kind(e.kind) if packs else None
            if kind is not None:
                e.fields = _rewrite_refs(kind.fields, e.fields, mapping)
        for ns in self.new_subjects:
            s = ns.subject
            if s.parent is not None:
                s.parent = mapping.get(s.parent, s.parent)
            st = packs.subject_type(s.type) if packs else None
            if st is not None:
                s.fields = _rewrite_refs(st.fields, s.fields, mapping)

    def rename_new_subject(
        self, old_id: str, new_name: str, taken: set[str], packs: PackSet | None = None
    ) -> Changeset:
        """Rename a new subject: new name, re-slugged id unique against ``taken`` and
        the other new subjects, with every reference and page path rewritten.

        ``packs``, when given, also rewrites pack reference fields that name it.
        """
        out = self.model_copy(deep=True)
        target = next((ns for ns in out.new_subjects if ns.subject.id == old_id), None)
        if target is None:
            raise KeyError(old_id)
        others = {ns.subject.id for ns in out.new_subjects if ns is not target}
        new_id = unique_id(slugify(new_name), set(taken) | others)
        target.subject.id = new_id
        target.subject.name = new_name
        out._remap_refs({old_id: new_id}, packs)
        for pe in out.page_edits:
            parts = _subject_parts(pe.path)
            if parts is None:
                continue
            dirs = [new_id if p == old_id else p for p in parts[1:-1]]
            last = f"{new_id}.md" if parts[-1] == f"{old_id}.md" else parts[-1]
            pe.path = "/".join([parts[0], *dirs, last])
        return out

    def apply_subject_decisions(
        self, registry: Registry | None = None, packs: PackSet | None = None
    ) -> Changeset:
        """Resolve "match" decisions: drop each matched new subject and its page edit,
        and point its events, child new subjects and reference fields at ``match_to``.

        Pages of child new subjects move under ``match_to``'s page directory, which
        needs ``registry``. A match whose ``match_to`` is missing (or, with a
        registry, unknown) is left in place for the checks to report. "accept" and
        "pending" subjects are kept as they are.
        """
        out = self.model_copy(deep=True)
        matched: dict[str, str] = {}
        for ns in out.new_subjects:
            if ns.decision != "match" or not ns.match_to:
                continue
            if registry is not None and ns.match_to not in registry:
                continue
            matched[ns.subject.id] = ns.match_to
        if not matched:
            return out
        out.new_subjects = [ns for ns in out.new_subjects if ns.subject.id not in matched]
        out._remap_refs(matched, packs)
        edits: list[PageEdit] = []
        for pe in out.page_edits:
            if any(_is_page_of(pe.path, old) for old in matched):
                continue
            for old, new in matched.items():
                tail = _child_tail(pe.path, old)
                if tail is None:
                    continue
                if registry is None:
                    raise ValueError(f"moving {pe.path} under {new!r} needs the registry")
                pe.path = "/".join([registry.page_path(new).removesuffix(".md"), *tail])
                break
            edits.append(pe)
        out.page_edits = edits
        return out
