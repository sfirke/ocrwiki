"""Hand edits: changes the owner makes directly, without an agent run.

Each one is an ordinary ``Changeset``, built here and committed through
``proposals.apply.approve``, so it passes the same checks and is one commit
authored by the user. The commit helpers are shared with Review.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from ocrwiki.appdb import AppDB, User
from ocrwiki.core.model import Event, Subject, slugify
from ocrwiki.core.registry import Registry
from ocrwiki.datarepo.git import GitError, redact
from ocrwiki.packs.loader import MONEY_AMOUNT_PATTERN, PackSet
from ocrwiki.proposals.apply import (
    ApplyError,
    ChecksFailed,
    DirtyRepo,
    EmptyChangeset,
    StagedFileError,
    approve,
)
from ocrwiki.proposals.changeset import Changeset, PageEdit, PageRemoval
from ocrwiki.proposals.checks import TOPICS_DIR
from ocrwiki.state import AppState
from ocrwiki.wiki.sections import restore_section

DEFAULT_CURRENCY = "USD"
MAX_NAME_CHARS = 200
MAX_SUMMARY_CHARS = 500
_AMOUNT = re.compile(MONEY_AMOUNT_PATTERN)

STALE = ("This changed after you opened it. Your edit is below; copy what you need, "
         "then reload to edit the current version.")
DIRTY = "The data folder has changes made outside the app; commit or discard them first"
EMPTY = ("Nothing to commit: the data folder already holds everything this proposal "
         "would write. Reject it instead.")


def commit_author(user: User) -> str:
    return f"{user.username} <{user.email or user.username + '@ocrwiki.local'}>"


def commit_message(prefix: str, title: str) -> str:
    return f"{prefix}: {' '.join(title.split()) or 'untitled'}"


def apply_error_text(exc: Exception) -> str:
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


def edit_event_values(packs: PackSet, e: Event, form: dict[str, str]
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
        elif cat in packs.categories() or cat == e.category:
            data["category"] = cat
        else:
            errors["category"] = "Pick a category from the list"
    kind = packs.event_kind(e.kind)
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


# ---------------------------------------------------------------- builders


class EditError(Exception):
    """A hand edit the form must refuse: ``field`` is the input to mark (or None)."""

    def __init__(self, field: str | None, message: str,
                 errors: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.field = field
        self.message = message
        self.errors = errors if errors is not None else ({field: message} if field else {})


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _one_line(text: str, limit: int = MAX_NAME_CHARS) -> str:
    return " ".join(text.split())[:limit]


def _read(root: Path, rel: str) -> str | None:
    f = Path(root) / rel
    return f.read_text(encoding="utf-8") if f.is_file() else None


def page_changeset(root: Path, path: str, edited: str, base_sha256: str) -> Changeset:
    """One page edit made against ``base_sha256``; the generated section, left
    empty in the form, is put back from the page as it is now."""
    edited = _lf(edited)
    current = _read(root, path)
    if current is not None:
        edited = restore_section(edited, current)
    return Changeset(page_edits=[PageEdit(path=path, base_sha256=base_sha256, content=edited)])


def _clean_aliases(text: str, name: str) -> list[str]:
    out: list[str] = []
    seen = {name.casefold()}
    for line in _lf(text).split("\n"):
        alias = _one_line(line)
        if alias and alias.casefold() not in seen:
            seen.add(alias.casefold())
            out.append(alias)
    return out


def details_changeset(registry: Registry, root: Path, sid: str, name: str, aliases_text: str,
                      fields: dict[str, Any], base: str) -> Changeset:
    """New name, aliases and pack fields for a committed subject. ``fields`` maps a
    field to its new value; None or "" removes it, and fields not given are kept.
    A rename keeps the id, keeps the old name as an alias and retitles the page."""
    old = registry.get(sid)
    if old is None:
        raise EditError(None, "No such subject")
    name = _one_line(name)
    if not name:
        raise EditError("name", "Enter a name")
    aliases = _clean_aliases(aliases_text, name)
    renamed = name != old.name
    if (renamed and old.name.casefold() != name.casefold()
            and old.name.casefold() not in {a.casefold() for a in aliases}):
        aliases.append(old.name)
    new_fields = dict(old.fields)
    for key, value in fields.items():
        if value is None or value == "":
            new_fields.pop(key, None)
        else:
            new_fields[key] = value
    updated = old.model_copy(update={"name": name, "aliases": aliases, "fields": new_fields})
    cs = Changeset(subject_updates=[updated], subject_bases={sid: base})
    if renamed:
        path = registry.page_path(sid)
        page = _read(root, path)
        if page is not None:
            first, nl, rest = page.partition("\n")
            if first.strip() == f"# {old.name}":
                digest = hashlib.sha256((Path(root) / path).read_bytes()).hexdigest()
                cs.page_edits.append(PageEdit(path=path, base_sha256=digest,
                                              content=f"# {name}{nl}{rest}"))
    return cs


def _subject_cs(changed: list[Subject], bases: dict[str, str]) -> Changeset:
    return Changeset(subject_updates=changed,
                     subject_bases={s.id: bases[s.id] for s in changed if s.id in bases})


def archive_changeset(registry: Registry, sid: str, bases: dict[str, str]) -> Changeset:
    """Archive ``sid`` and every descendant not yet archived (marked as archived
    with it). ``bases`` holds the subject hashes the confirm page showed."""
    s = registry.get(sid)
    if s is None:
        raise EditError(None, "No such subject")
    if s.archived:
        raise EditError(None, "Already archived")
    changed = [s.model_copy(update={"archived": True, "archived_with": None})]
    changed += [d.model_copy(update={"archived": True, "archived_with": sid})
                for d in registry.descendants(sid) if not d.archived]
    return _subject_cs(changed, bases)


def unarchive_changeset(registry: Registry, sid: str, bases: dict[str, str]) -> Changeset:
    """Unarchive ``sid`` and the descendants archived with it; refused while an
    ancestor is archived."""
    s = registry.get(sid)
    if s is None:
        raise EditError(None, "No such subject")
    archived_above = [a for a in registry.ancestors(sid) if a.archived]
    if archived_above:
        raise EditError(None, f"Unarchive {archived_above[-1].name} first")
    if not s.archived:
        raise EditError(None, "Not archived")
    back = {"archived": False, "archived_with": None}
    changed = [s.model_copy(update=back)]
    changed += [d.model_copy(update=back) for d in registry.descendants(sid)
                if d.archived and d.archived_with == sid]
    return _subject_cs(changed, bases)


def event_changeset(packs: PackSet, e: Event, form: dict[str, str], base: str) -> Changeset:
    """``e`` with the submitted values, made against ``base``. Raises EditError
    with the first field error (all of them are in ``errors``)."""
    updated, errors = edit_event_values(packs, e, form)
    if updated is None:
        field, message = next(iter(errors.items()))
        raise EditError(field, message, errors)
    return Changeset(events=[updated], event_bases={e.id: base})


def event_removal_changeset(eid: str, base: str) -> Changeset:
    return Changeset(removed_events=[eid], event_bases={eid: base})


def topic_new_changeset(root: Path, title: str, body: str) -> tuple[Changeset, str]:
    title = _one_line(title)
    if not re.search(r"[A-Za-z0-9]", title):
        raise EditError("title", "Use letters or digits in the title")
    path = f"{TOPICS_DIR}{slugify(title)}.md"
    if (Path(root) / path).exists():
        raise EditError("title", "A topic page with that name already exists")
    content = f"# {title}\n\n{_lf(body)}"
    return Changeset(page_edits=[PageEdit(path=path, base_sha256=None, content=content)]), path


def topic_delete_changeset(path: str, base: str) -> Changeset:
    return Changeset(removed_pages=[PageRemoval(path=path, base_sha256=base)])


# ---------------------------------------------------------------- saving


@dataclass
class HandEditResult:
    sha: str | None = None
    problems: list[str] = field(default_factory=list)
    empty: bool = False


def commit_hand_edit(state: AppState, user: User, cs: Changeset, message: str) -> HandEditResult:
    """Commit ``cs`` as one commit by ``user``, through the same checks as a proposal.

    Never raises for a refused edit: the result carries the problems to show (a
    stale change as the one ``STALE`` text) or ``empty`` when nothing changed.
    """
    from ocrwiki.web.deps import record_push  # web layer; imported late, no cycle

    try:
        result = approve(state.ctx, cs, commit_author(user), message)
    except ChecksFailed as exc:
        problems: list[str] = []
        for e in exc.errors:
            text = STALE if e.code == "stale" else e.message
            if text not in problems:
                problems.append(text)
        return HandEditResult(problems=problems)
    except EmptyChangeset:
        return HandEditResult(empty=True)
    except (ApplyError, GitError) as exc:
        return HandEditResult(problems=[apply_error_text(exc)])
    if result.push is not None:
        record_push(state.db, result.push.ok, result.push.error)
    return HandEditResult(sha=result.sha)


def _touches(cs: Changeset) -> tuple[set[str], set[str]]:
    """(page paths, event ids) a changeset edits, removes or updates."""
    pages = {pe.path for pe in cs.page_edits} | {rp.path for rp in cs.removed_pages}
    events = {e.id for e in cs.events} | set(cs.removed_events)
    return pages, events


def overlapping_proposals(db: AppDB, cs: Changeset) -> list[int]:
    """Ids of ready proposals that change a page or event ``cs`` also changes."""
    pages, events = _touches(cs)
    out: list[int] = []
    for p in db.list_proposals(status="ready"):
        try:
            other = Changeset.model_validate_json(p.changeset_json or "{}")
        except ValueError:
            continue
        other_pages, other_events = _touches(other)
        if pages & other_pages or events & other_events:
            out.append(p.id)
    return sorted(out)
