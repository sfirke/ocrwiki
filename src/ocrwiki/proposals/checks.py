"""The planned repo tree of a changeset, and the checks every proposal must pass.

Nothing here writes to disk. Check messages are read by the agent, so each one
names the file and says what to fix.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
from pathlib import Path

from pydantic import BaseModel

from ocrwiki.core.model import (
    Event,
    Subject,
    dump_event,
    event_path,
    load_event,
    subject_sha256,
)
from ocrwiki.core.registry import Registry
from ocrwiki.packs.loader import PackSet
from ocrwiki.proposals.changeset import Changeset, build_registry, extracted_files
from ocrwiki.wiki.links import extract_links, resolve
from ocrwiki.wiki.sections import (
    END,
    START,
    SectionError,
    render_ledger_section,
    replace_section,
    split_page,
)

SUBJECTS_PATH = "subjects/subjects.yaml"
TOPICS_DIR = "wiki/topics/"
_SKIP_DIRS = {".git", ".ocrwiki"}
_RAW_FILE = re.compile(r"^raw/([0-9a-f]{64})\.[a-z0-9]+$")
_NOTE_FILE = re.compile(r"^raw/notes/([0-9A-HJKMNP-TV-Z]{26})\.md$")
_MD_LINK = re.compile(r"!?\[[^\]]*\]\([^)]*\)")


class CheckError(BaseModel, frozen=True):
    code: str
    path: str | None
    message: str


def _sorted(errors: list[CheckError]) -> list[CheckError]:
    return sorted(set(errors), key=lambda e: (e.code, e.path or "", e.message))



# --------------------------------------------------------------- registry


def _kept_subjects(cs: Changeset) -> list[Subject]:
    return [ns.subject for ns in cs.new_subjects if ns.decision != "match"]


def _updated(registry: Registry, cs: Changeset) -> Registry:
    """The committed registry with each subject update replacing the subject of
    the same id. Updates of unknown subjects, or that would break the registry,
    are skipped (``invalid_subject`` reports them)."""
    by_id = {s.id: s for s in registry.subjects}
    for s in cs.subject_updates:
        if s.id in by_id:
            by_id[s.id] = s
    try:
        return Registry(by_id.values())
    except ValueError:
        return registry


def planned_registry(registry: Registry, cs: Changeset) -> Registry:
    """The committed registry, with subject updates applied, plus every new subject
    not decided "match", added in the same (topological) order the checks use.

    Raises ValueError if a new subject clashes or has an unknown parent.
    """
    reg, skipped = build_registry(_updated(registry, cs), _kept_subjects(cs))
    if skipped:
        s, reason = skipped[0]
        raise ValueError(f"new subject {s.id!r}: {reason}")
    return reg


def _lenient_registry(
    registry: Registry, cs: Changeset, packs: PackSet
) -> tuple[Registry, list[CheckError]]:
    """Like ``planned_registry``, but new subjects that can't be added are reported
    as ``invalid_subject`` and left out instead of raising."""
    errors: list[CheckError] = []

    def err(sid: str, msg: str) -> None:
        errors.append(CheckError(code="invalid_subject", path=SUBJECTS_PATH,
                                 message=f"new subject {sid!r}: {msg}"))

    for ns in cs.new_subjects:
        if ns.decision == "match" and (not ns.match_to or ns.match_to not in registry):
            err(ns.subject.id, f"decided \"match\" but match_to {ns.match_to!r} "
                               "is not an existing subject")
    reg, skipped = build_registry(_updated(registry, cs), _kept_subjects(cs))
    for s, reason in skipped:
        err(s.id, reason)
    for s in _kept_subjects(cs):
        if reg.get(s.id) is s:
            for msg in packs.validate_subject(s, reg):
                err(s.id, msg)
    return reg, errors

# ------------------------------------------------------------ planned tree


def _disk_tree(root: Path) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
            rel_dir = ""
        dirnames.sort()
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if rel.startswith("raw/"):
                out[rel] = None
            else:
                out[rel] = (Path(dirpath) / name).read_text(encoding="utf-8", errors="replace")
    return out


def _parse_event(text: str | None) -> Event | None:
    if text is None:
        return None
    try:
        return load_event(text)
    except ValueError:
        return None


def raw_names(tree: dict[str, str | None]) -> dict[str, str]:
    """Source ref → file name under raw/, for every raw file and note in ``tree``."""
    names: dict[str, str] = {}
    for path in tree:
        if m := _RAW_FILE.match(path):
            names[f"sha256:{m.group(1)}"] = path.removeprefix("raw/")
        elif m := _NOTE_FILE.match(path):
            names[f"note:{m.group(1)}"] = path.removeprefix("raw/")
    return names


def _plan(
    root: Path, cs: Changeset, reg: Registry, packs: PackSet
) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """(disk tree, planned tree)."""
    disk = _disk_tree(Path(root))
    tree = dict(disk)
    for r in cs.raw:
        tree[r.path] = None
    for n in cs.notes:
        tree[n.path] = None
    for x in cs.extracted:
        tree.update(extracted_files(x))

    affected: set[str] = set()
    for eid in cs.removed_events:
        path = event_path(eid)
        if old := _parse_event(disk.get(path)):
            affected.add(old.subject)
        tree.pop(path, None)
    for e in cs.events:
        path = event_path(e.id)
        if old := _parse_event(disk.get(path)):
            affected.add(old.subject)
        affected.add(e.subject)
        tree[path] = dump_event(e)
    tree[SUBJECTS_PATH] = reg.dump()
    for rp in cs.removed_pages:
        tree.pop(rp.path, None)

    page_of = {s.id: reg.page_path(s.id) for s in reg.subjects}
    subject_at = {p: sid for sid, p in page_of.items()}
    for pe in cs.page_edits:
        tree[pe.path] = pe.content
        if pe.path in subject_at:
            affected.add(subject_at[pe.path])
    for ns in cs.new_subjects:
        s = ns.subject
        if ns.decision != "accept" or reg.get(s.id) is not s:
            continue
        path = page_of[s.id]
        if path not in tree and packs.subject_type(s.type) is not None:
            tree[path] = packs.render_template(s.type, s)
        affected.add(s.id)

    by_subject: dict[str, list[Event]] = {}
    for path, text in tree.items():
        if path.startswith("ledger/events/") and path.endswith(".json"):
            if e := _parse_event(text):
                by_subject.setdefault(e.subject, []).append(e)
    names = raw_names(tree)
    for sid in sorted(affected):
        subject = reg.get(sid)
        if subject is None:
            continue
        path = page_of[sid]
        text = tree.get(path)
        if text is None:
            continue
        section = render_ledger_section(subject, by_subject.get(sid, []), path, packs, names)
        try:
            tree[path] = replace_section(text, section)
        except SectionError:
            pass  # reported by section_edited
    return disk, tree


def planned_tree(
    repo_root: Path, cs: Changeset, registry: Registry, packs: PackSet
) -> dict[str, str | None]:
    """Repo-relative files after the changeset: path → text (``None`` under raw/).

    Includes the template pages of accepted new subjects and the regenerated
    ledger section of every affected subject. Writes nothing.
    """
    return _plan(Path(repo_root), cs, planned_registry(registry, cs), packs)[1]


# ------------------------------------------------------------------- checks


def _line_norm(line: str) -> str:
    """A line with links removed and whitespace normalized, for source_dropped."""
    s = _MD_LINK.sub("", line)
    s = re.sub(r"\(\s*\)|\[\s*\]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return re.sub(r"\s+([.,;:!?)])", r"\1", s)


def _narrative(text: str) -> str:
    try:
        before, _, after = split_page(text)
    except SectionError:
        return text
    return before + "\n" + after


def _raw_citations(path: str, text: str) -> set[str]:
    out = set()
    for link in extract_links(text):
        r = resolve(path, link.target)
        if r is not None and r.startswith("raw/"):
            out.add(r)
    return out


def _source_dropped(path: str, current: str, edited: str) -> list[CheckError]:
    errors: list[CheckError] = []
    still_cited = _raw_citations(path, _narrative(edited))
    edited_lines = {_line_norm(ln) for ln in _narrative(edited).splitlines()}
    for line in _narrative(current).splitlines():
        for link in extract_links(line):
            r = resolve(path, link.target)
            if r is None or not r.startswith("raw/") or r in still_cited:
                continue
            kept = _line_norm(line)
            if kept and kept in edited_lines:
                errors.append(CheckError(
                    code="source_dropped", path=path,
                    message=f'{path}: the citation "{link.target}" was removed but the text '
                            f'it supports is still there ("{kept}"); keep the citation or '
                            "remove the text"))
    return errors


def _section_edited(path: str, current: str | None, edited: str,
                    is_subject_page: bool) -> list[CheckError]:
    def has_markers(t: str) -> bool:
        return START in t or END in t

    # What the edited page's section must equal: None = no section expected,
    # "" = an empty section (a new page made from a template).
    expected: str | None
    if current is None:
        expected = "" if is_subject_page else None
    elif has_markers(current):
        try:
            expected = split_page(current)[1]
        except SectionError:
            expected = ""
    else:
        expected = "" if is_subject_page else None

    def err(msg: str) -> list[CheckError]:
        return [CheckError(code="section_edited", path=path, message=f"{path}: {msg}")]

    if not has_markers(edited):
        if expected is None:
            return []
        return err(f"the ledger section markers {START} and {END} are missing; "
                   "keep them, with the text between them unchanged")
    try:
        inside = split_page(edited)[1]
    except SectionError as exc:
        return err(f"the ledger section markers are broken ({exc}); "
                   f"keep exactly one {START} followed by one {END}")
    if (expected in (None, "") and inside.strip()) or (expected and inside != expected):
        return err(f"the text between {START} and {END} was changed; it is generated "
                   "from the ledger, so leave it exactly as it was and edit only the "
                   "narrative outside it")
    return []


def _file_sha256(root: Path, rel: str) -> str | None:
    f = root / rel
    if not f.is_file():
        return None
    return hashlib.sha256(f.read_bytes()).hexdigest()


def _subject_update_errors(registry: Registry, cs: Changeset,
                           packs: PackSet, reg: Registry) -> list[CheckError]:
    errors: list[CheckError] = []

    def err(sid: str, msg: str) -> None:
        errors.append(CheckError(code="invalid_subject", path=SUBJECTS_PATH,
                                 message=f"subject update {sid!r}: {msg}"))

    new_ids = {ns.subject.id for ns in cs.new_subjects}
    seen: set[str] = set()
    for s in cs.subject_updates:
        if s.id in seen:
            err(s.id, "the subject is updated more than once; merge the updates into one")
        seen.add(s.id)
        if s.id in new_ids:
            err(s.id, "it is also proposed as a new subject")
        old = registry.get(s.id)
        if old is None:
            err(s.id, "no such subject in the registry")
            continue
        for key in ("type", "parent"):
            if getattr(s, key) != getattr(old, key):
                err(s.id, f"{key} cannot change (was {getattr(old, key)!r})")
        if s.fields != old.fields:
            for msg in packs.validate_subject(s, reg):
                err(s.id, msg)
    return errors


def _base_errors(root: Path, registry: Registry, cs: Changeset) -> list[CheckError]:
    errors: list[CheckError] = []
    for eid, base in sorted(cs.event_bases.items()):
        path = event_path(eid)
        if _file_sha256(root, path) != base:
            errors.append(CheckError(code="stale", path=path,
                                     message=f"{path}: the event has changed since it was "
                                             "read; redo the change against the current event"))
    for sid, base in sorted(cs.subject_bases.items()):
        old = registry.get(sid)
        if old is None or subject_sha256(old) != base:
            errors.append(CheckError(code="stale", path=SUBJECTS_PATH,
                                     message=f"{SUBJECTS_PATH}: subject {sid!r} has changed "
                                             "since it was read; redo the change against "
                                             "the current subject"))
    for rp in cs.removed_pages:
        actual = _file_sha256(root, rp.path) if _valid_page_path(rp.path) else None
        if actual is None:
            errors.append(CheckError(code="stale", path=rp.path,
                                     message=f"{rp.path}: the page no longer exists"))
        elif actual != rp.base_sha256:
            errors.append(CheckError(code="stale", path=rp.path,
                                     message=f"{rp.path}: the page has changed since it was "
                                             "read; look at it again before deleting it"))
    return errors


def _archived_parent_errors(reg: Registry) -> list[CheckError]:
    errors: list[CheckError] = []
    for s in reg.subjects:
        parent = reg.get(s.parent) if s.parent else None
        if parent is not None and parent.archived and not s.archived:
            errors.append(CheckError(
                code="archived_parent", path=SUBJECTS_PATH,
                message=f"subject {s.id!r} is not archived but its parent {parent.id!r} is; "
                        "archive it too, or unarchive the parent"))
    return errors


def _valid_page_path(path: str) -> bool:
    return (path.startswith("wiki/") and path.endswith(".md")
            and posixpath.normpath(path) == path and "\\" not in path)


def run_checks(
    repo_root: Path, cs: Changeset, registry: Registry, packs: PackSet
) -> list[CheckError]:
    """Every problem with the changeset, sorted by (code, path, message)."""
    root = Path(repo_root)
    reg, errors = _lenient_registry(registry, cs, packs)
    disk, tree = _plan(root, cs, reg, packs)
    errors += _subject_update_errors(registry, cs, packs, reg)
    errors += _base_errors(root, registry, cs)
    errors += _archived_parent_errors(reg)
    names = raw_names(tree)
    page_of = {s.id: reg.page_path(s.id) for s in reg.subjects}
    subject_pages = set(page_of.values())

    # invalid_event
    def ev_err(path: str, msg: str) -> None:
        errors.append(CheckError(code="invalid_event", path=path, message=f"{path}: {msg}"))

    seen_ids: set[str] = set()
    for e in cs.events:
        path = event_path(e.id)
        if e.id in seen_ids:
            ev_err(path, f"event {e.id} appears more than once in the changeset")
        seen_ids.add(e.id)
        if e.id in cs.removed_events:
            ev_err(path, f"event {e.id} is both updated and removed")
        for msg in packs.validate_event(e, reg):
            ev_err(path, f"event {e.summary!r}: {msg}")
        for ref in e.sources:
            if ref not in names:
                ev_err(path, f"event {e.summary!r}: source {ref} is not in the repository "
                             "or this changeset")
    for eid in cs.removed_events:
        if event_path(eid) not in disk:
            ev_err(event_path(eid), f"cannot remove event {eid}: it does not exist")

    # page_count: every committed or accepted subject has its page
    pending = {ns.subject.id for ns in cs.new_subjects if ns.decision == "pending"}
    for sid, path in page_of.items():
        # an unknown type has no template; invalid_subject already reports it
        known = packs.subject_type(reg.get(sid).type) is not None or sid in registry
        if sid not in pending and path not in tree and known:
            errors.append(CheckError(
                code="page_count", path=path,
                message=f"{path}: subject {sid!r} has no page; create it at {path}"))

    edited_paths: set[str] = set()
    for pe in cs.page_edits:
        path = pe.path
        if path in edited_paths:
            errors.append(CheckError(code="page_count", path=path,
                                     message=f"{path}: the page is edited more than once; "
                                             "merge the edits into one"))
            continue
        edited_paths.add(path)
        if not _valid_page_path(path):
            errors.append(CheckError(
                code="page_count", path=path,
                message=f"{path}: not a valid page path; pages are .md files under wiki/ "
                        "with no '.' or '..' segments"))
            continue
        if path not in subject_pages and not path.startswith(TOPICS_DIR):
            errors.append(CheckError(
                code="page_count", path=path,
                message=f"{path}: page belongs to no subject; a subject's page lives at its "
                        f"registry path, and other pages go under {TOPICS_DIR}"))

        current = disk.get(path)
        # stale
        if pe.base_sha256 is None:
            if path in disk:
                errors.append(CheckError(code="stale", path=path,
                                         message=f"{path}: the page already exists; "
                                                 "edit the current page instead"))
        elif path not in disk:
            errors.append(CheckError(code="stale", path=path,
                                     message=f"{path}: the page no longer exists"))
        else:
            actual = hashlib.sha256((root / path).read_bytes()).hexdigest()
            if actual != pe.base_sha256:
                errors.append(CheckError(code="stale", path=path,
                                         message=f"{path}: the page has changed since it was "
                                                 "read; redo the edit against the current page"))
        errors += _section_edited(path, current, pe.content, path in subject_pages)
        if current is not None:
            errors += _source_dropped(path, current, pe.content)

    removed: set[str] = set()
    for rp in cs.removed_pages:
        if not _valid_page_path(rp.path) or not rp.path.startswith(TOPICS_DIR):
            errors.append(CheckError(code="page_count", path=rp.path,
                                     message=f"{rp.path}: only pages under {TOPICS_DIR} can "
                                             "be deleted"))
        elif rp.path in edited_paths:
            errors.append(CheckError(code="page_count", path=rp.path,
                                     message=f"{rp.path}: the page is both edited and deleted"))
        removed.add(rp.path)

    # broken_link: edited pages and pages the plan changed
    to_check = edited_paths | {
        p for p, t in tree.items() if p.endswith(".md") and t is not None and t != disk.get(p)
    }
    # any page may link to a removed one; on pages this change does not touch,
    # only those links are reported (their other links are not this change's doing)
    only_removed = set()
    if removed:
        only_removed = {p for p, t in tree.items()
                        if p.endswith(".md") and t is not None} - to_check
    for path in sorted(to_check | only_removed):
        text = tree.get(path)
        if text is None:
            continue
        for link in extract_links(text):
            target = resolve(path, link.target)
            if path in only_removed and target not in removed:
                continue
            if target in removed:
                errors.append(CheckError(
                    code="broken_link", path=path,
                    message=f"{path} links to {target}, which this change deletes; "
                            "remove or change that link first"))
            elif target is None:
                errors.append(CheckError(
                    code="broken_link", path=path,
                    message=f'{path}: link "{link.target}" points outside the repository'))
            elif target not in tree:
                errors.append(CheckError(
                    code="broken_link", path=path,
                    message=f'{path}: link "{link.target}" → {target} does not exist'))
    return _sorted(errors)


def decide(
    repo_root: Path, cs: Changeset, registry: Registry, packs: PackSet
) -> tuple[Changeset, list[CheckError]]:
    """Apply the subject decisions and check the result for approval.

    Returns the decided changeset (the one to write) and its errors: ``run_checks``
    on that same object plus one ``undecided_subject`` per new subject still pending.
    """
    decided = cs.apply_subject_decisions(registry, packs)
    errors = run_checks(repo_root, decided, registry, packs)
    for ns in decided.undecided_subjects():
        s = ns.subject
        errors.append(CheckError(
            code="undecided_subject", path=SUBJECTS_PATH,
            message=f"new subject {s.id!r} ({s.name}) needs a decision: accept, rename "
                    "or match it to an existing subject"))
    return decided, _sorted(errors)


def approval_errors(
    repo_root: Path, cs: Changeset, registry: Registry, packs: PackSet
) -> list[CheckError]:
    """The errors half of ``decide``."""
    return decide(repo_root, cs, registry, packs)[1]
