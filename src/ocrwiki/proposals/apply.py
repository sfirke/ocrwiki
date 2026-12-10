"""Apply a reviewed changeset to the data repo as exactly one commit on main.

Everything runs under ``git_lock``. Nothing is written until the working tree
is known to be clean and the changeset has passed its checks. Any failure
between the first write and the end of the commit resets the tree
(``reset_hard_clean``) and re-raises; staged uploads are kept, so a retry
works. After the commit, the staged uploads are deleted, the index is rebuilt
and the commit is pushed if there is a remote. Neither of those last two can
undo the commit: a rebuild failure is logged (the index is a cache), and the
push outcome is returned.
"""

from __future__ import annotations

import hashlib
import logging
import os
import posixpath
import shutil
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from ocrwiki.config import Settings
from ocrwiki.core.model import event_path
from ocrwiki.core.registry import Registry
from ocrwiki.datarepo.git import GitRepo, NothingToCommit, PushResult, git_lock, parse_author
from ocrwiki.index import Index
from ocrwiki.packs.loader import PackSet
from ocrwiki.proposals.changeset import Changeset, extracted_files
from ocrwiki.proposals.checks import SUBJECTS_PATH, CheckError, decide, planned_tree

log = logging.getLogger(__name__)

# Top-level dirs a changeset may write text files to, and raw files (+ notes) to.
TEXT_DIRS = ("ledger/events/", "wiki/", "extracted/", "subjects/")
RAW_DIRS = ("raw/",)


class ApplyError(Exception):
    """A changeset could not be applied; the repo is unchanged."""


class ChecksFailed(ApplyError):
    def __init__(self, errors: list[CheckError]):
        self.errors = errors
        lines = "\n".join(f"- [{e.code}] {e.message}" for e in errors)
        super().__init__(f"the changeset has {len(errors)} problem(s):\n{lines}")


class DirtyRepo(ApplyError):
    def __init__(self) -> None:
        super().__init__("the data repo has uncommitted changes; commit or discard them "
                         "before approving")


class EmptyChangeset(ApplyError):
    def __init__(self) -> None:
        super().__init__("the changeset changes nothing in the data repo")


class UnsafePath(ApplyError):
    pass


class StagedFileError(ApplyError):
    pass


@dataclass(frozen=True)
class ApplyResult:
    sha: str
    push: PushResult | None


@dataclass
class RepoContext:
    repo: GitRepo
    settings: Settings
    packs: PackSet
    index: Index

    @property
    def root(self) -> Path:
        return self.settings.data_dir

    def registry(self) -> Registry:
        return Registry.load(self.root / SUBJECTS_PATH)


@dataclass
class _Plan:
    writes: dict[str, bytes] = field(default_factory=dict)  # repo path -> content
    copies: dict[str, Path] = field(default_factory=dict)   # raw path -> staged file
    deletes: list[str] = field(default_factory=list)
    staged: list[Path] = field(default_factory=list)        # delete after the commit

    def empty(self) -> bool:
        return not (self.writes or self.copies or self.deletes)


# ------------------------------------------------------------------ paths


def _check_path(root: Path, rel: str, allowed: tuple[str, ...]) -> Path:
    """The absolute destination of ``rel``, or UnsafePath unless it is a normalised
    repo-relative path under one of ``allowed`` that stays inside the repo."""
    if (not rel or "\\" in rel or rel.startswith("/") or posixpath.normpath(rel) != rel
            or any(part in ("", ".", "..") for part in rel.split("/"))
            or not rel.startswith(allowed)):
        raise UnsafePath(f"refusing to write {rel!r}: not a path under {', '.join(allowed)}")
    dest = Path(root) / rel
    real_root = Path(root).resolve()
    real = dest.resolve()
    if not real.is_relative_to(real_root) or not \
            real.relative_to(real_root).as_posix().startswith(allowed):
        raise UnsafePath(f"refusing to write {rel!r}: it resolves outside {', '.join(allowed)}")
    return dest


def _disk_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def _atomic_write(dest: Path, fill: Callable[[BinaryIO], None]) -> None:
    """Write a file via a temp file in the same dir and ``os.replace``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            fill(f)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ------------------------------------------------------------------ plans


def _add_text(plan: _Plan, root: Path, rel: str, text: str) -> None:
    if _disk_text(Path(root) / rel) == text:
        return
    _check_path(root, rel, TEXT_DIRS)
    plan.writes[rel] = text.encode("utf-8")


def _add_documents(plan: _Plan, ctx: RepoContext, cs: Changeset) -> None:
    """Raw files (copied from staging) and notes."""
    root = ctx.root
    for r in cs.raw:
        dest = _check_path(root, r.path, RAW_DIRS)
        src = ctx.settings.staging_dir / r.staged_name
        if src not in plan.staged:
            plan.staged.append(src)
        if dest.exists() or r.path in plan.copies:
            continue  # already committed: nothing to copy
        if not src.is_file():
            raise StagedFileError(f"staged file {r.staged_name} for {r.ref} is missing")
        with open(src, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        if digest != r.hash:
            raise StagedFileError(f"staged file {r.staged_name} does not match {r.ref}")
        plan.copies[r.path] = src
    for n in cs.notes:
        _check_path(root, n.path, RAW_DIRS)
        if _disk_text(root / n.path) != n.text:
            plan.writes[n.path] = n.text.encode("utf-8")


def _approve_plan(ctx: RepoContext, cs: Changeset) -> tuple[_Plan, set[str]]:
    registry = ctx.registry()
    decided, errors = decide(ctx.root, cs, registry, ctx.packs)
    if errors:
        raise ChecksFailed(errors)
    plan = _Plan()
    _add_documents(plan, ctx, decided)
    tree = planned_tree(ctx.root, decided, registry, ctx.packs)
    for rel, text in tree.items():
        if text is not None:
            _add_text(plan, ctx.root, rel, text)
    for eid in decided.removed_events:
        rel = event_path(eid)
        if rel not in tree and (ctx.root / rel).exists():
            _check_path(ctx.root, rel, TEXT_DIRS)
            plan.deletes.append(rel)
    sources = {r.ref for r in decided.raw} | {n.ref for n in decided.notes}
    sources |= {ref for e in decided.events for ref in e.sources}
    return plan, sources


def _document_plan(ctx: RepoContext, cs: Changeset) -> tuple[_Plan, set[str]]:
    plan = _Plan()
    _add_documents(plan, ctx, cs)
    for x in cs.extracted:
        for rel, text in extracted_files(x).items():
            _add_text(plan, ctx.root, rel, text)
    return plan, {r.ref for r in cs.raw} | {n.ref for n in cs.notes}


# ---------------------------------------------------------------- execute


def _write_plan(root: Path, plan: _Plan) -> None:
    for rel, src in plan.copies.items():
        with open(src, "rb") as f_src:
            _atomic_write(Path(root) / rel, lambda f, s=f_src: shutil.copyfileobj(s, f))
    for rel, data in plan.writes.items():
        _atomic_write(Path(root) / rel, lambda f, d=data: f.write(d))
    for rel in plan.deletes:
        (Path(root) / rel).unlink()


def _message(first_line: str, sources: Iterable[str]) -> str:
    refs = sorted(set(sources))
    if not refs:
        return first_line
    return first_line + "\n\n" + "\n".join(f"Source: {ref}" for ref in refs)


def _first_line(message: str) -> str:
    line = message.strip()
    if not line or "\n" in line or "\r" in line:
        raise ValueError(f"commit message must be one non-empty line, got {message!r}")
    return line


def _apply(
    ctx: RepoContext,
    author: str,
    message: str,
    make_plan: Callable[[], tuple[_Plan, set[str]]],
) -> ApplyResult:
    first = _first_line(message)
    parse_author(author)  # fail before anything is written
    repo = ctx.repo
    with git_lock(ctx.root):
        if repo.is_dirty():
            raise DirtyRepo()
        plan, sources = make_plan()
        if plan.empty():
            raise EmptyChangeset()
        try:
            _write_plan(ctx.root, plan)
            sha = repo.commit_all(_message(first, sources), author)
        except BaseException as exc:
            try:
                repo.reset_hard_clean()
            except Exception:
                log.exception("could not reset the data repo after a failed approval")
            if isinstance(exc, NothingToCommit):
                raise EmptyChangeset() from exc
            raise

        for src in plan.staged:
            try:
                src.unlink(missing_ok=True)
            except OSError:
                log.warning("could not delete staged file %s", src, exc_info=True)
        try:
            ctx.index.rebuild(ctx.root, ctx.packs)
        except Exception:
            log.exception("index rebuild failed after commit %s; it is rebuilt at startup", sha)
        push: PushResult | None = None
        try:
            if repo.has_remote():
                push = repo.push()
        except Exception as e:
            log.exception("push failed after commit %s", sha)
            push = PushResult(False, str(e)[-500:] or "push failed")
        return ApplyResult(sha=sha, push=push)


def approve(ctx: RepoContext, cs: Changeset, author: str, message: str) -> ApplyResult:
    """Commit the whole changeset: documents, extraction, subjects, events and pages.

    Raises ``ChecksFailed`` (including undecided new subjects), ``DirtyRepo``,
    ``EmptyChangeset``, ``StagedFileError`` or ``UnsafePath`` before writing anything.
    """
    return _apply(ctx, author, message, lambda: _approve_plan(ctx, cs))


def keep_document_only(
    ctx: RepoContext, cs: Changeset, author: str, message: str
) -> ApplyResult:
    """Commit only the changeset's raw files, notes and extracted text."""
    return _apply(ctx, author, message, lambda: _document_plan(ctx, cs))
