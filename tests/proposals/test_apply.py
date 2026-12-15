import dataclasses
import hashlib
import shutil
from pathlib import Path

import pytest
from gitutil import AUTHOR, run_git
from helpers import make_event
from repoutil import subject_page, write_repo

from ocrwiki.config import load_settings
from ocrwiki.core.model import Subject, dump_event, event_path, new_ulid
from ocrwiki.datarepo.bootstrap import bootstrap
from ocrwiki.datarepo.git import GitRepo, git_lock
from ocrwiki.index import Index
from ocrwiki.proposals import apply as apply_mod
from ocrwiki.proposals.apply import (
    ApplyError,
    ChecksFailed,
    DirtyRepo,
    EmptyChangeset,
    Recovery,
    RepoContext,
    StagedFileError,
    UnsafePath,
    approve,
    keep_document_only,
    recover_interrupted_apply,
)
from ocrwiki.proposals.changeset import (
    Changeset,
    Extracted,
    NoteFile,
    PageEdit,
    PageRemoval,
    RawFile,
)
from ocrwiki.wiki.sections import START

pytestmark = pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs not installed")

PDF = b"%PDF-1.4 Midas invoice oil change 49.99\n"
CAR = Subject(id="car", type="vehicle.vehicle", name="Car")


class Boom(Exception):
    pass


def boom(*args, **kwargs):
    raise Boom()


@dataclasses.dataclass
class Staged:
    hash: str
    path: Path
    raw: RawFile

    @property
    def ref(self) -> str:
        return f"sha256:{self.hash}"


def _ctx(tmp_path, builtin_packs, remote=None) -> RepoContext:
    env = {"SECRET_KEY": "x", "DATA_DIR": str(tmp_path / "data")}
    settings = load_settings(env)
    repo = bootstrap(settings)
    write_repo(settings.data_dir, subjects=[CAR])
    repo.commit_all("Setup", AUTHOR)
    if remote is not None:
        run_git(repo.path, "remote", "add", "origin", str(remote))
    index = Index(settings.index_db_path)
    index.rebuild(settings.data_dir, builtin_packs)
    return RepoContext(repo=repo, settings=settings, packs=builtin_packs, index=index)


@pytest.fixture
def ctx(tmp_path, builtin_packs) -> RepoContext:
    return _ctx(tmp_path, builtin_packs)


@pytest.fixture
def ctx_with_bad_remote(tmp_path, builtin_packs) -> RepoContext:
    return _ctx(tmp_path, builtin_packs, remote=tmp_path / "nonexistent.git")


@pytest.fixture
def bare_remote(tmp_path) -> Path:
    path = tmp_path / "remote.git"
    run_git(tmp_path, "init", "--bare", "-b", "main", str(path))
    return path


def stage(ctx: RepoContext, data: bytes = PDF, name: str = "upload-1.pdf") -> Staged:
    ctx.settings.staging_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.settings.staging_dir / name
    path.write_bytes(data)
    h = hashlib.sha256(data).hexdigest()
    return Staged(hash=h, path=path, raw=RawFile(hash=h, ext="pdf", staged_name=name))


@pytest.fixture
def staged_pdf(ctx) -> Staged:
    return stage(ctx)


def page_edit(ctx: RepoContext, path: str, content: str) -> PageEdit:
    base = hashlib.sha256((ctx.root / path).read_bytes()).hexdigest()
    return PageEdit(path=path, base_sha256=base, content=content)


def extracted(staged: Staged) -> Extracted:
    return Extracted(hash=staged.hash, text="Midas oil change 49.99",
                     fields={"total": "49.99"}, method="text-layer")


def oil_change(staged: Staged, **kw):
    base = dict(subject="car", kind="vehicle.service", summary="Oil change",
                fields={"cost": {"amount": "49.99", "currency": "USD"}},
                sources=[staged.ref])
    base.update(kw)
    return make_event(**base)


def cs(staged: Staged, **kw) -> Changeset:
    """A minimal valid changeset: the document, its extraction and one event."""
    base = dict(raw=[staged.raw], extracted=[extracted(staged)], events=[oil_change(staged)])
    base.update(kw)
    return Changeset(**base)


def cs_with_event_and_page(ctx: RepoContext, staged: Staged) -> Changeset:
    narrative = subject_page(
        "Car", narrative=f"Oil changed at Midas ([invoice](../raw/{staged.hash}.pdf)).")
    return cs(staged, page_edits=[page_edit(ctx, "wiki/car.md", narrative)])


def commits_since(ctx: RepoContext, before: str) -> int:
    return int(run_git(ctx.root, "rev-list", "--count", f"{before}..HEAD"))


def changed_files(ctx: RepoContext, sha: str) -> set[str]:
    out = run_git(ctx.root, "show", "--name-only", "--format=", sha)
    return set(out.splitlines())


# --------------------------------------------------------------- approve


def test_approve_writes_one_commit(ctx, staged_pdf):
    before = ctx.repo.head()
    res = approve(ctx, cs_with_event_and_page(ctx, staged_pdf), AUTHOR, "Ingest: test")
    assert run_git(ctx.root, "rev-list", "--count", f"{before}..{res.sha}") == "1"
    assert res.sha == ctx.repo.head()
    assert (ctx.root / f"raw/{staged_pdf.hash}.pdf").read_bytes() == PDF
    assert ctx.index.events_for("car")[0].summary == "Oil change"
    car = (ctx.root / "wiki/car.md").read_text()
    assert "Oil change" in car.split(START)[1]
    assert "Oil changed at Midas" in car
    assert (ctx.root / f"extracted/{staged_pdf.hash}.txt").read_text() == "Midas oil change 49.99"
    assert (ctx.root / f"extracted/{staged_pdf.hash}.json").is_file()
    assert not ctx.repo.is_dirty()
    assert not staged_pdf.path.exists()  # staged file removed after the commit
    assert res.push is None  # no remote
    author = run_git(ctx.root, "log", "-1", "--format=%an <%ae>|%cn <%ce>")
    assert author == f"{AUTHOR}|{AUTHOR}"


def test_commit_message_lists_sources(ctx, staged_pdf):
    note = NoteFile(id=new_ulid(), text="Car sounded fine afterwards.\n")
    change = cs(staged_pdf, notes=[note],
                events=[oil_change(staged_pdf, sources=[staged_pdf.ref, f"note:{note.id}"])])
    approve(ctx, change, AUTHOR, "Ingest: Midas invoice 2026-11-02")
    msg = run_git(ctx.root, "log", "-1", "--format=%B")
    assert msg == (f"Ingest: Midas invoice 2026-11-02\n\nSource: note:{note.id}\n"
                   f"Source: sha256:{staged_pdf.hash}")
    assert (ctx.root / f"raw/notes/{note.id}.md").read_text() == note.text


def test_item_with_two_files_and_a_note_commits_all_three(ctx, staged_pdf):
    second = stage(ctx, PDF + b"\n% second\n", "upload-2.pdf")
    note = NoteFile(id=new_ulid(), text="Both came with the quote.\n")
    sources = [staged_pdf.ref, second.ref, note.ref]
    change = cs(staged_pdf, raw=[staged_pdf.raw, second.raw], notes=[note],
                extracted=[extracted(staged_pdf), extracted(second)],
                events=[oil_change(staged_pdf, sources=sources)])
    approve(ctx, change, AUTHOR, "Ingest: Midas quote")
    for staged in (staged_pdf, second):
        assert (ctx.root / f"raw/{staged.hash}.pdf").is_file()
        assert not staged.path.exists()
        assert f"Source: sha256:{staged.hash}" in run_git(ctx.root, "log", "-1", "--format=%B")
    assert (ctx.root / f"raw/notes/{note.id}.md").read_text() == note.text
    assert not ctx.repo.is_dirty()


def test_raw_is_committed_through_lfs(ctx, staged_pdf):
    res = approve(ctx, cs(staged_pdf), AUTHOR, "Ingest: test")
    blob = run_git(ctx.root, "show", f"{res.sha}:raw/{staged_pdf.hash}.pdf")
    assert blob.startswith("version https://git-lfs")


def test_failure_mid_write_leaves_clean_tree(ctx, staged_pdf, monkeypatch):
    before = ctx.repo.head()
    monkeypatch.setattr(GitRepo, "commit_all", boom)
    with pytest.raises(Boom):
        approve(ctx, cs_with_event_and_page(ctx, staged_pdf), AUTHOR, "x")
    assert not ctx.repo.is_dirty() and staged_pdf.path.exists()
    assert ctx.repo.head() == before
    assert not (ctx.root / f"raw/{staged_pdf.hash}.pdf").exists()


def test_crash_after_first_file_leaves_clean_tree_and_retry_works(ctx, staged_pdf, monkeypatch):
    before = ctx.repo.head()
    real = apply_mod._atomic_write
    calls = []

    def flaky(dest, fill):
        if calls:
            raise Boom()
        calls.append(dest)
        real(dest, fill)

    monkeypatch.setattr(apply_mod, "_atomic_write", flaky)
    change = cs_with_event_and_page(ctx, staged_pdf)
    with pytest.raises(Boom):
        approve(ctx, change, AUTHOR, "x")
    assert len(calls) == 1
    assert not ctx.repo.is_dirty()
    assert ctx.repo.head() == before
    assert staged_pdf.path.exists()

    monkeypatch.setattr(apply_mod, "_atomic_write", real)
    res = approve(ctx, change, AUTHOR, "x")
    assert commits_since(ctx, before) == 1 and res.sha == ctx.repo.head()


def test_checks_block_approval(ctx, staged_pdf):
    before = ctx.repo.head()
    broken = subject_page("Car", narrative="See [manual](../raw/missing.pdf).")
    change = cs(staged_pdf, page_edits=[page_edit(ctx, "wiki/car.md", broken)])
    with pytest.raises(ChecksFailed) as exc:
        approve(ctx, change, AUTHOR, "x")
    assert "broken_link" in [e.code for e in exc.value.errors]
    assert ctx.repo.head() == before
    assert not ctx.repo.is_dirty()
    assert staged_pdf.path.exists()


def test_undecided_subject_blocks_approval(ctx, staged_pdf):
    from ocrwiki.proposals.changeset import NewSubject

    midas = Subject(id="midas", type="vehicle.shop", name="Midas")
    change = cs(staged_pdf, new_subjects=[NewSubject(subject=midas)])
    with pytest.raises(ChecksFailed) as exc:
        approve(ctx, change, AUTHOR, "x")
    assert "undecided_subject" in [e.code for e in exc.value.errors]


def test_accepted_subject_written_with_page(ctx, staged_pdf):
    from ocrwiki.proposals.changeset import NewSubject

    midas = Subject(id="midas", type="vehicle.shop", name="Midas")
    ev = oil_change(staged_pdf, fields={"cost": {"amount": "49.99", "currency": "USD"},
                                        "shop": "midas"})
    change = cs(staged_pdf, events=[ev],
                new_subjects=[NewSubject(subject=midas, decision="accept")])
    res = approve(ctx, change, AUTHOR, "x")
    assert "midas" in (ctx.root / "subjects/subjects.yaml").read_text()
    assert (ctx.root / "wiki/midas.md").read_text().startswith("# Midas")
    assert {"subjects/subjects.yaml", "wiki/midas.md", "wiki/car.md"} <= changed_files(ctx, res.sha)
    assert [s.id for s in ctx.index.subjects()] == ["car", "midas"]


def test_dirty_tree_refused(ctx, staged_pdf):
    before = ctx.repo.head()
    (ctx.root / "wiki/car.md").write_text("hand edited\n")
    with pytest.raises(DirtyRepo):
        approve(ctx, cs(staged_pdf), AUTHOR, "x")
    assert ctx.repo.head() == before
    assert (ctx.root / "wiki/car.md").read_text() == "hand edited\n"  # never reset
    assert staged_pdf.path.exists()
    with pytest.raises(DirtyRepo):
        keep_document_only(ctx, cs(staged_pdf), AUTHOR, "x")


def test_removed_event_deleted_in_commit(ctx, staged_pdf):
    ev = oil_change(staged_pdf)
    approve(ctx, cs(staged_pdf, events=[ev]), AUTHOR, "Ingest: first")
    ev_id = ev.id
    assert (ctx.root / event_path(ev_id)).exists()

    res = approve(ctx, Changeset(removed_events=[ev_id]), AUTHOR, "Remove event")
    assert not (ctx.root / event_path(ev_id)).exists()
    assert event_path(ev_id) in changed_files(ctx, res.sha)
    assert ctx.index.events_for("car") == []
    assert "Oil change" not in (ctx.root / "wiki/car.md").read_text().split(START)[1]
    assert (ctx.root / "ledger/events/.gitkeep").exists()  # unrelated files untouched
    assert not ctx.repo.is_dirty()


def test_updated_event_overwritten(ctx, staged_pdf):
    ev = oil_change(staged_pdf)
    approve(ctx, cs(staged_pdf, events=[ev]), AUTHOR, "first")
    updated = ev.model_copy(update={"summary": "Oil and filter change"})
    approve(ctx, Changeset(events=[updated]), AUTHOR, "update")
    assert (ctx.root / event_path(ev.id)).read_text() == dump_event(updated)
    assert [e.summary for e in ctx.index.events_for("car")] == ["Oil and filter change"]


def test_second_copy_cites_existing_event(ctx, staged_pdf):
    """A second copy of a recorded document is committed as an extra source on the
    existing event, and adds no event."""
    ev = oil_change(staged_pdf)
    approve(ctx, cs(staged_pdf, events=[ev]), AUTHOR, "first")
    photo = stage(ctx, b"%PDF-1.4 photo of the Midas invoice\n", "upload-2.pdf")
    cited = ev.model_copy(update={"sources": [staged_pdf.ref, photo.ref]})
    res = approve(ctx, Changeset(raw=[photo.raw], extracted=[extracted(photo)],
                                 events=[cited]), AUTHOR, "second copy")
    assert (ctx.root / event_path(ev.id)).read_text() == dump_event(cited)
    assert f"raw/{photo.hash}.pdf" in changed_files(ctx, res.sha)
    assert [e.id for e in ctx.index.events_for("car")] == [ev.id]


def test_empty_changeset_raises(ctx, staged_pdf):
    approve(ctx, cs(staged_pdf), AUTHOR, "first")
    before = ctx.repo.head()
    again = stage(ctx)
    with pytest.raises(EmptyChangeset):
        approve(ctx, Changeset(raw=[again.raw]), AUTHOR, "again")
    with pytest.raises(EmptyChangeset):
        keep_document_only(ctx, Changeset(raw=[again.raw]), AUTHOR, "again")
    assert ctx.repo.head() == before and not ctx.repo.is_dirty()


def test_missing_staged_file_raises_before_writing(ctx, staged_pdf):
    before = ctx.repo.head()
    staged_pdf.path.unlink()
    with pytest.raises(StagedFileError):
        approve(ctx, cs(staged_pdf), AUTHOR, "x")
    assert ctx.repo.head() == before and not ctx.repo.is_dirty()


def test_staged_file_hash_mismatch_raises(ctx, staged_pdf):
    staged_pdf.path.write_bytes(b"%PDF-1.4 something else\n")
    with pytest.raises(StagedFileError):
        approve(ctx, cs(staged_pdf), AUTHOR, "x")
    assert not ctx.repo.is_dirty()


def test_message_must_be_one_nonempty_line(ctx, staged_pdf):
    for bad in ("", "  ", "two\nlines"):
        with pytest.raises(ValueError):
            approve(ctx, cs(staged_pdf), AUTHOR, bad)
    assert staged_pdf.path.exists()


def test_index_rebuild_failure_still_returns_sha(ctx, staged_pdf, monkeypatch):
    before = ctx.repo.head()
    monkeypatch.setattr(Index, "rebuild", boom)
    res = approve(ctx, cs(staged_pdf), AUTHOR, "x")
    assert res.sha == ctx.repo.head() != before
    assert not ctx.repo.is_dirty()
    assert not staged_pdf.path.exists()


# ------------------------------------------------------------------ push


def test_push_failure_still_commits(ctx_with_bad_remote, tmp_path):
    ctx = ctx_with_bad_remote
    staged = stage(ctx)
    before = ctx.repo.head()
    res = approve(ctx, cs(staged), AUTHOR, "x")
    assert res.push is not None and res.push.ok is False and res.push.error
    assert commits_since(ctx, before) == 1 and res.sha == ctx.repo.head()
    assert not ctx.repo.is_dirty()


def test_push_succeeds_to_remote(tmp_path, builtin_packs, bare_remote):
    ctx = _ctx(tmp_path, builtin_packs, remote=bare_remote)
    res = approve(ctx, cs(stage(ctx)), AUTHOR, "x")
    assert res.push is not None and res.push.ok
    assert run_git(bare_remote, "rev-parse", "main") == res.sha


# ------------------------------------------------------ keep document only


def test_keep_document_only(ctx, staged_pdf):
    before = ctx.repo.head()
    car_before = (ctx.root / "wiki/car.md").read_text()
    subjects_before = (ctx.root / "subjects/subjects.yaml").read_text()
    note = NoteFile(id=new_ulid(), text="Receipt from the glovebox.\n")
    change = cs_with_event_and_page(ctx, staged_pdf).model_copy(update={"notes": [note]})
    res = keep_document_only(ctx, change, AUTHOR, "Keep: Midas invoice")
    assert commits_since(ctx, before) == 1 and res.sha == ctx.repo.head()
    assert changed_files(ctx, res.sha) == {
        f"raw/{staged_pdf.hash}.pdf", f"raw/notes/{note.id}.md",
        f"extracted/{staged_pdf.hash}.txt", f"extracted/{staged_pdf.hash}.json",
    }
    assert (ctx.root / "wiki/car.md").read_text() == car_before
    assert (ctx.root / "subjects/subjects.yaml").read_text() == subjects_before
    assert ctx.index.events_for("car") == []
    assert not staged_pdf.path.exists()
    assert not ctx.repo.is_dirty()
    msg = run_git(ctx.root, "log", "-1", "--format=%B")
    assert msg == (f"Keep: Midas invoice\n\nSource: note:{note.id}\n"
                   f"Source: sha256:{staged_pdf.hash}")


def test_keep_document_only_rolls_back(ctx, staged_pdf, monkeypatch):
    before = ctx.repo.head()
    monkeypatch.setattr(GitRepo, "commit_all", boom)
    with pytest.raises(Boom):
        keep_document_only(ctx, cs(staged_pdf), AUTHOR, "x")
    assert ctx.repo.head() == before and not ctx.repo.is_dirty()
    assert staged_pdf.path.exists()


# ------------------------------------------------------------ path guard


@pytest.mark.parametrize("path", [
    "../escape.md", "/etc/passwd", "wiki/../raw/x.pdf", "wiki//car.md", "wiki/./car.md",
    "packs/home/pack.yaml", ".git/config", "AGENTS.md", "wiki\\car.md", "",
    ".ocrwiki/app.db", "raw/x.pdf",
])
def test_unsafe_text_paths_refused(tmp_path, path):
    with pytest.raises(UnsafePath):
        apply_mod._check_path(tmp_path, path, apply_mod.TEXT_DIRS)


def test_safe_text_path_accepted(tmp_path):
    dest = apply_mod._check_path(tmp_path, "wiki/home/furnace.md", apply_mod.TEXT_DIRS)
    assert dest == tmp_path / "wiki/home/furnace.md"


def test_symlinked_dir_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "wiki").symlink_to(outside, target_is_directory=True)
    with pytest.raises(UnsafePath):
        apply_mod._check_path(root, "wiki/car.md", apply_mod.TEXT_DIRS)


# ------------------------------------------------------- strict undo + crash


REAL_COMMIT_ALL = GitRepo.commit_all


def commit_then_boom(self, *args, **kwargs):
    REAL_COMMIT_ALL(self, *args, **kwargs)
    raise Boom()


def test_exception_after_commit_undoes_it(ctx, staged_pdf, monkeypatch):
    before = ctx.repo.head()
    monkeypatch.setattr(GitRepo, "commit_all", commit_then_boom)
    with pytest.raises(Boom):
        approve(ctx, cs_with_event_and_page(ctx, staged_pdf), AUTHOR, "x")
    assert ctx.repo.head() == before
    assert not ctx.repo.is_dirty()
    assert staged_pdf.path.exists()
    assert not ctx.marker.exists()


def test_marker_removed_after_success(ctx, staged_pdf):
    approve(ctx, cs(staged_pdf), AUTHOR, "x", tag={"proposal_id": 7})
    assert not ctx.marker.exists()
    assert recover_interrupted_apply(ctx) is None


def crash(monkeypatch):
    """Make the in-process rollback a no-op, as if the process died mid-apply."""
    monkeypatch.setattr(apply_mod, "_undo", lambda repo, before: False)


def test_recover_interrupted_before_commit(ctx, staged_pdf, monkeypatch):
    before = ctx.repo.head()
    crash(monkeypatch)
    monkeypatch.setattr(GitRepo, "commit_all", boom)
    with pytest.raises(Boom):
        approve(ctx, cs_with_event_and_page(ctx, staged_pdf), AUTHOR, "x",
                tag={"proposal_id": 7})
    assert ctx.marker.exists() and ctx.repo.is_dirty()
    monkeypatch.undo()

    rec = recover_interrupted_apply(ctx)
    assert rec == Recovery(committed=False, sha=None, tag={"proposal_id": 7})
    assert not ctx.repo.is_dirty() and ctx.repo.head() == before
    assert not ctx.marker.exists()
    assert staged_pdf.path.exists()  # kept for the retry
    res = approve(ctx, cs(staged_pdf), AUTHOR, "retry")
    assert commits_since(ctx, before) == 1 and res.sha == ctx.repo.head()


def test_recover_interrupted_after_commit(ctx, staged_pdf, monkeypatch):
    before = ctx.repo.head()
    crash(monkeypatch)
    monkeypatch.setattr(GitRepo, "commit_all", commit_then_boom)
    with pytest.raises(Boom):
        approve(ctx, cs(staged_pdf), AUTHOR, "x", tag={"proposal_id": 8})
    committed = ctx.repo.head()
    assert committed != before and ctx.marker.exists()
    assert ctx.index.events_for("car") == []  # index not rebuilt yet
    monkeypatch.undo()

    rec = recover_interrupted_apply(ctx)
    assert rec == Recovery(committed=True, sha=committed, tag={"proposal_id": 8})
    assert ctx.repo.head() == committed and not ctx.repo.is_dirty()
    assert not staged_pdf.path.exists()
    assert ctx.index.events_for("car")[0].summary == "Oil change"
    assert not ctx.marker.exists()


def test_recover_rollback_rebuilds_the_index(ctx, staged_pdf, monkeypatch):
    crash(monkeypatch)
    monkeypatch.setattr(GitRepo, "commit_all", boom)
    with pytest.raises(Boom):
        approve(ctx, cs(staged_pdf), AUTHOR, "x", tag={"proposal_id": 7})
    monkeypatch.undo()
    ctx.index.rebuild(ctx.root, ctx.packs)  # e.g. an index built from the half-written tree
    assert ctx.index.events_for("car") != []

    assert recover_interrupted_apply(ctx).committed is False
    assert ctx.index.events_for("car") == []


def test_apply_refuses_while_a_marker_exists(ctx, staged_pdf):
    ctx.marker.parent.mkdir(parents=True, exist_ok=True)
    ctx.marker.write_text('{"head": null, "staged": [], "tag": null}')
    before = ctx.repo.head()
    with pytest.raises(ApplyError, match="interrupted"):
        approve(ctx, cs(staged_pdf), AUTHOR, "x")
    assert ctx.repo.head() == before and not ctx.repo.is_dirty()
    assert ctx.marker.exists()


def test_recover_without_marker_leaves_dirty_tree(ctx):
    (ctx.root / "wiki/car.md").write_text("hand edited\n")
    (ctx.root / "wiki/new.md").write_text("new\n")
    assert recover_interrupted_apply(ctx) is None
    assert (ctx.root / "wiki/car.md").read_text() == "hand edited\n"
    assert (ctx.root / "wiki/new.md").exists()


def test_tag_must_be_json(ctx, staged_pdf):
    with pytest.raises(TypeError):
        approve(ctx, cs(staged_pdf), AUTHOR, "x", tag={"bad": object()})
    assert not ctx.marker.exists() and not ctx.repo.is_dirty()


# ------------------------------------------------------- push outside lock


def test_push_runs_outside_git_lock(tmp_path, builtin_packs, bare_remote, monkeypatch):
    ctx = _ctx(tmp_path, builtin_packs, remote=bare_remote)
    held = []
    real_push = GitRepo.push

    def spy(self):
        held.append(git_lock(ctx.root).locked())
        return real_push(self)

    monkeypatch.setattr(GitRepo, "push", spy)
    res = approve(ctx, cs(stage(ctx)), AUTHOR, "x")
    assert held == [False] and res.push.ok


def test_push_error_is_redacted(ctx, staged_pdf, monkeypatch):
    def raising_remote(self):
        raise RuntimeError("cannot reach https://user:secret@example.com/repo.git")

    monkeypatch.setattr(GitRepo, "has_remote", raising_remote)
    res = approve(ctx, cs(staged_pdf), AUTHOR, "x")
    assert res.push.ok is False and "secret" not in res.push.error
    assert res.sha == ctx.repo.head()


def test_next_approval_retries_failed_push(ctx_with_bad_remote, bare_remote):
    ctx = ctx_with_bad_remote
    first = approve(ctx, cs(stage(ctx)), AUTHOR, "first")
    assert first.push.ok is False and first.sha == ctx.repo.head()

    run_git(ctx.root, "remote", "set-url", "origin", str(bare_remote))
    second = approve(ctx, cs(stage(ctx, b"%PDF-1.4 second invoice\n", "upload-2.pdf")),
                     AUTHOR, "second")
    assert second.push.ok
    assert run_git(bare_remote, "rev-parse", "main") == second.sha
    run_git(bare_remote, "merge-base", "--is-ancestor", first.sha, "main")  # raises if not


def test_approve_deletes_removed_topic_page(ctx):
    (ctx.root / "wiki/topics").mkdir(parents=True, exist_ok=True)
    (ctx.root / "wiki/topics/old.md").write_text("# Old\n")
    ctx.repo.commit_all("Add topic", AUTHOR)
    before = ctx.repo.head()
    base = hashlib.sha256(b"# Old\n").hexdigest()
    res = approve(ctx, Changeset(removed_pages=[PageRemoval(path="wiki/topics/old.md",
                                                            base_sha256=base)]),
                  AUTHOR, "Delete topic: Old")
    assert commits_since(ctx, before) == 1
    assert not (ctx.root / "wiki/topics/old.md").exists()
    assert changed_files(ctx, res.sha) == {"wiki/topics/old.md"}
    assert not ctx.repo.is_dirty()


def test_approve_commits_subject_update(ctx):
    car = ctx.registry().get("car").model_copy(update={"archived": True})
    approve(ctx, Changeset(subject_updates=[car]), AUTHOR, "Archive: Car")
    assert ctx.registry().get("car").archived is True
