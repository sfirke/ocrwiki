import shutil
import threading

import pytest
from gitutil import AUTHOR, run_git

from ocrwiki.datarepo.git import GitRepo, NothingToCommit, PushResult, git_lock, parse_author

pytestmark = pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs not installed")


def test_commit_author_and_trailer(repo):
    (repo.path / "a.txt").write_text("hi")
    sha = repo.commit_all("Add a", AUTHOR, {"Proposal-Id": "p1"})
    assert sha == repo.head()
    log = run_git(repo.path, "log", "-1", "--format=%an <%ae>|%cn <%ce>")
    assert log == f"{AUTHOR}|{AUTHOR}"
    trailers = run_git(repo.path, "log", "-1", "--format=%(trailers:only,unfold)")
    assert "Proposal-Id: p1" in trailers


def test_commit_nothing_raises(repo):
    with pytest.raises(NothingToCommit):
        repo.commit_all("empty", AUTHOR)


def test_bad_author_raises(repo):
    (repo.path / "a.txt").write_text("hi")
    with pytest.raises(ValueError):
        repo.commit_all("x", "just-a-name")
    with pytest.raises(ValueError):
        parse_author("")


def test_dirty_and_reset(repo):
    (repo.path / "tracked.txt").write_text("1")
    repo.commit_all("t", AUTHOR)
    (repo.path / "tracked.txt").write_text("2")
    (repo.path / "stray.txt").write_text("x")
    (repo.path / ".ocrwiki" / "keep.db").write_text("state")
    assert repo.is_dirty()
    repo.reset_hard_clean()
    assert not repo.is_dirty()
    assert (repo.path / "tracked.txt").read_text() == "1"
    assert not (repo.path / "stray.txt").exists()
    assert (repo.path / ".ocrwiki" / "keep.db").exists()


def test_raw_files_are_lfs_pointers(repo):
    (repo.path / "raw" / "x.pdf").write_bytes(b"%PDF-1.4 hello")
    repo.commit_all("Add raw", AUTHOR)
    assert run_git(repo.path, "show", "HEAD:raw/x.pdf").startswith("version https://git-lfs")


def test_push_to_unreachable_remote_returns_error(repo):
    run_git(repo.path, "remote", "add", "origin", "/nonexistent")
    assert repo.has_remote()
    result = repo.push()
    assert result.ok is False
    assert result.error


def test_push_without_remote_is_not_ok(repo):
    assert not repo.has_remote()
    assert repo.push().ok is False


def test_push_to_bare_remote(repo, bare_remote):
    run_git(repo.path, "remote", "add", "origin", str(bare_remote))
    assert repo.push() == PushResult(ok=True, error=None)
    assert run_git(bare_remote, "rev-parse", "main") == repo.head()


def test_read_file_at_head(repo):
    assert repo.read_file_at_head("subjects/subjects.yaml") == "subjects: []\n"
    assert repo.read_file_at_head("nope.txt") is None


def test_head_of_empty_repo_is_none(tmp_path):
    run_git(tmp_path, "init", "-b", "main")
    assert GitRepo(tmp_path).head() is None


def test_git_lock_same_path_same_lock(tmp_path):
    a = git_lock(tmp_path)
    assert isinstance(a, type(threading.Lock()))
    assert git_lock(tmp_path / "." ) is a
    assert git_lock(tmp_path / "other") is not a


def test_reset_hard_clean_to_sha(repo):
    before = repo.head()
    (repo.path / "a.txt").write_text("1")
    repo.commit_all("a", AUTHOR)
    (repo.path / "stray.txt").write_text("x")
    repo.reset_hard_clean(before)
    assert repo.head() == before
    assert not (repo.path / "a.txt").exists() and not repo.is_dirty()
    with pytest.raises(ValueError):
        repo.reset_hard_clean("--hard")
