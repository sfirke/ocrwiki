import shutil
import subprocess

import pytest
from gitutil import run_git, with_remote

from ocrwiki.config import load_settings
from ocrwiki.datarepo.bootstrap import BootstrapError, bootstrap
from ocrwiki.datarepo.git import GitRepo

pytestmark = pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs not installed")


def load_other(data_dir, remote):
    return load_settings({"SECRET_KEY": "x", "DATA_DIR": str(data_dir), "DATA_REMOTE": str(remote)})


def test_failed_init_rolls_back_and_next_start_recovers(settings_tmp, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("ocrwiki.datarepo.bootstrap.shutil.copyfile", boom)
    with pytest.raises(OSError):
        bootstrap(settings_tmp)
    root = settings_tmp.data_dir
    assert [p.name for p in root.iterdir()] == [".ocrwiki"]
    monkeypatch.undo()
    repo = bootstrap(settings_tmp)
    assert repo.head()
    assert (root / ".gitattributes").exists()


def test_git_dir_without_commits_is_never_deleted(settings_tmp):
    settings_tmp.data_dir.mkdir(parents=True)
    run_git(settings_tmp.data_dir, "init", "-b", "main")
    with pytest.raises(BootstrapError):
        bootstrap(settings_tmp)
    assert (settings_tmp.data_dir / ".git").exists()


def test_unreadable_repo_is_never_deleted(settings_tmp, monkeypatch):
    repo = bootstrap(settings_tmp)
    (repo.path / "keep.txt").write_text("x")
    real_run = GitRepo._run

    def failing(self, *args, **kw):
        if args[:1] == ("rev-parse",):
            return subprocess.CompletedProcess(args, 128, "", "fatal: detected dubious ownership")
        return real_run(self, *args, **kw)

    monkeypatch.setattr(GitRepo, "_run", failing)
    with pytest.raises(BootstrapError, match="dubious ownership"):
        bootstrap(settings_tmp)
    assert (settings_tmp.data_dir / ".git").exists()
    assert (settings_tmp.data_dir / "keep.txt").exists()


def test_stale_marker_with_valid_repo_wipes_nothing(settings_tmp):
    repo = bootstrap(settings_tmp)
    head = repo.head()
    (settings_tmp.state_dir / "bootstrap-in-progress").touch()
    assert bootstrap(settings_tmp).head() == head
    assert not (settings_tmp.state_dir / "bootstrap-in-progress").exists()


def test_crash_leftovers_are_cleaned_at_next_start(settings_tmp):
    root = settings_tmp.data_dir
    settings_tmp.state_dir.mkdir(parents=True)
    (settings_tmp.state_dir / "bootstrap-in-progress").touch()
    (root / ".ocrwiki-clone").mkdir()
    (root / "raw").mkdir()
    (root / "partial.txt").write_text("x")
    assert bootstrap(settings_tmp).head()


def test_stale_clone_dir_is_removed(settings_tmp):
    (settings_tmp.data_dir / ".ocrwiki-clone").mkdir(parents=True)
    assert bootstrap(settings_tmp).head()
    assert not (settings_tmp.data_dir / ".ocrwiki-clone").exists()


def test_failed_clone_move_rolls_back(settings_tmp, bare_remote, tmp_path, monkeypatch):
    seed = bootstrap(with_remote(settings_tmp, bare_remote))
    assert seed.push().ok
    other = load_other(tmp_path / "other", bare_remote)
    real_move = shutil.move
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise OSError("interrupted")
        return real_move(src, dst)

    monkeypatch.setattr("ocrwiki.datarepo.bootstrap.shutil.move", flaky)
    with pytest.raises(OSError):
        bootstrap(other)
    assert [p.name for p in other.data_dir.iterdir()] == [".ocrwiki"]
    monkeypatch.undo()
    assert bootstrap(other).head() == seed.head()


def test_remote_starting_with_dash_is_rejected(settings_tmp):
    with pytest.raises(BootstrapError):
        bootstrap(with_remote(settings_tmp, "--upload-pack=evil"))


def test_marker_with_unreadable_repo_deletes_nothing(settings_tmp, monkeypatch):
    repo = bootstrap(settings_tmp)
    (repo.path / "keep.txt").write_text("x")
    (settings_tmp.state_dir / "bootstrap-in-progress").touch()
    real_run = GitRepo._run

    def failing(self, *args, **kw):
        if args[:1] == ("rev-parse",):
            return subprocess.CompletedProcess(args, 128, "", "fatal: dubious ownership")
        return real_run(self, *args, **kw)

    monkeypatch.setattr(GitRepo, "_run", failing)
    with pytest.raises(BootstrapError, match="dubious ownership"):
        bootstrap(settings_tmp)
    assert (settings_tmp.data_dir / ".git").exists()
    assert (settings_tmp.data_dir / "keep.txt").exists()


def test_marker_with_unborn_repo_is_wiped_and_reinitialised(settings_tmp):
    root = settings_tmp.data_dir
    root.mkdir(parents=True)
    run_git(root, "init", "-b", "main")
    (root / "partial.txt").write_text("x")
    settings_tmp.state_dir.mkdir()
    (settings_tmp.state_dir / "bootstrap-in-progress").touch()
    repo = bootstrap(settings_tmp)
    assert repo.head()
    assert not (root / "partial.txt").exists()
    assert (root / ".gitattributes").exists()
