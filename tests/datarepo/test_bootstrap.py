import shutil

import pytest
from gitutil import AUTHOR, run_git, with_remote

from ocrwiki.datarepo.bootstrap import BootstrapError, bootstrap

pytestmark = pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs not installed")


def test_bootstrap_empty_dir(settings_tmp):
    repo = bootstrap(settings_tmp)
    root = settings_tmp.data_dir
    assert (root / ".gitattributes").read_text().strip() == (
        "raw/** filter=lfs diff=lfs merge=lfs -text"
    )
    assert ".ocrwiki/" in (root / ".gitignore").read_text()
    assert repo.head() and not repo.is_dirty()
    assert run_git(root, "branch", "--show-current") == "main"
    for f in ("raw/.gitkeep", "extracted/.gitkeep", "ledger/events/.gitkeep",
              "packs/.gitkeep", "wiki/topics/.gitkeep", "subjects/subjects.yaml", "AGENTS.md"):
        assert (root / f).exists(), f
    assert settings_tmp.state_dir.is_dir() and settings_tmp.staging_dir.is_dir()
    assert run_git(root, "log", "-1", "--format=%an <%ae>|%s") == (
        "ocrwiki <ocrwiki@localhost>|Initialize data repo"
    )


def test_bootstrap_is_idempotent(settings_tmp):
    first = bootstrap(settings_tmp).head()
    second = bootstrap(settings_tmp)
    assert second.head() == first
    assert run_git(settings_tmp.data_dir, "rev-list", "--count", "HEAD") == "1"


def test_bootstrap_refuses_non_repo_dir(settings_tmp):
    settings_tmp.data_dir.mkdir(parents=True)
    (settings_tmp.data_dir / "stray.txt").write_text("x")
    with pytest.raises(BootstrapError):
        bootstrap(settings_tmp)


def test_bootstrap_clones_existing_remote(settings_tmp, bare_remote, tmp_path):
    seed = bootstrap(with_remote(settings_tmp, bare_remote))
    (seed.path / "raw" / "x.pdf").write_bytes(b"%PDF-1.4 hello")
    seed.commit_all("Add raw", AUTHOR)
    assert seed.push().ok

    other = load_other(tmp_path / "other", bare_remote)
    repo = bootstrap(other)
    assert repo.head() == seed.head()
    assert repo.has_remote()
    assert (other.data_dir / "raw" / "x.pdf").read_bytes() == b"%PDF-1.4 hello"
    assert not (other.data_dir / ".ocrwiki-clone").exists()
    assert not repo.is_dirty()


def test_bootstrap_keeps_existing_state_dir_when_cloning(settings_tmp, bare_remote, tmp_path):
    seed = bootstrap(with_remote(settings_tmp, bare_remote))
    assert seed.push().ok
    other = load_other(tmp_path / "other", bare_remote)
    other.state_dir.mkdir(parents=True)
    (other.state_dir / "app.db").write_text("state")
    repo = bootstrap(other)
    assert repo.head() == seed.head()
    assert (other.state_dir / "app.db").read_text() == "state"


def test_bootstrap_remote_without_main_inits_and_adds_origin(settings_tmp, bare_remote):
    repo = bootstrap(with_remote(settings_tmp, bare_remote))
    assert repo.has_remote()
    assert run_git(repo.path, "remote", "get-url", "origin") == str(bare_remote)


def test_bootstrap_unreachable_remote_does_not_fail(settings_tmp, tmp_path):
    repo = bootstrap(with_remote(settings_tmp, tmp_path / "missing.git"))
    assert repo.head()
    assert repo.has_remote()


def load_other(data_dir, remote):
    from ocrwiki.config import load_settings
    return load_settings({"SECRET_KEY": "x", "DATA_DIR": str(data_dir), "DATA_REMOTE": str(remote)})
