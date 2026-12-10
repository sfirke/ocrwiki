"""Create or open the data repo at settings.data_dir."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from ocrwiki.config import Settings
from ocrwiki.datarepo.git import GitError, GitRepo, git_lock, redact
from ocrwiki.packs.loader import BUILTIN_PACKS_DIR

log = logging.getLogger(__name__)

LFS_ATTRIBUTES = "raw/** filter=lfs diff=lfs merge=lfs -text\n"
BOOTSTRAP_AUTHOR = "ocrwiki <ocrwiki@localhost>"
_CLONE_TMP = ".ocrwiki-clone"
_MARKER = "bootstrap-in-progress"
REMOTE_TIMEOUT = 60
CLONE_TIMEOUT = 600


class BootstrapError(Exception):
    pass


def _remote_has_main(repo: GitRepo, remote: str) -> bool:
    try:
        proc = repo._run("ls-remote", "--heads", "--", remote, "main",
                         timeout=REMOTE_TIMEOUT, check=False)
    except GitError as e:
        log.warning("cannot reach data remote: %s", redact(e.stderr.strip()))
        return False
    if proc.returncode != 0:
        log.warning("cannot reach data remote: %s", redact(proc.stderr.strip()))
        return False
    return bool(proc.stdout.strip())


def _wipe(root: Path) -> None:
    """Remove everything in root except the app state dir."""
    for child in root.iterdir():
        if child.name == ".ocrwiki":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _clone_into(root: Path, remote: str, marker: Path) -> GitRepo:
    tmp = root / _CLONE_TMP
    marker.touch()
    try:
        GitRepo(root)._run("clone", "--", remote, str(tmp), timeout=CLONE_TIMEOUT)
        # .git last, so a partial move never looks like a repository
        for child in sorted(tmp.iterdir(), key=lambda c: c.name == ".git"):
            shutil.move(str(child), root / child.name)
        shutil.rmtree(tmp, ignore_errors=True)
        repo = GitRepo(root)
        repo._run("lfs", "install", "--local")
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        _wipe(root)
        marker.unlink(missing_ok=True)
        raise
    marker.unlink(missing_ok=True)
    try:
        repo._run("lfs", "pull")
    except GitError as e:
        log.warning("git lfs pull failed after clone: %s", redact(e.stderr.strip()))
    return repo


def _init_fresh(root: Path, remote: str | None, marker: Path) -> GitRepo:
    marker.touch()
    try:
        repo = GitRepo(root)
        repo._run("init", "-b", "main")
        repo._run("lfs", "install", "--local")
        (root / ".gitattributes").write_text(LFS_ATTRIBUTES, encoding="utf-8")
        (root / ".gitignore").write_text(".ocrwiki/\n", encoding="utf-8")
        for keep in ("raw", "extracted", "ledger/events", "packs", "wiki/topics"):
            (root / keep).mkdir(parents=True, exist_ok=True)
            (root / keep / ".gitkeep").touch()
        (root / "subjects").mkdir(exist_ok=True)
        (root / "subjects" / "subjects.yaml").write_text("subjects: []\n", encoding="utf-8")
        shutil.copyfile(BUILTIN_PACKS_DIR / "AGENTS.md", root / "AGENTS.md")
        if remote:
            repo._run("remote", "add", "origin", "--", remote)
        repo.commit_all("Initialize data repo", BOOTSTRAP_AUTHOR)
    except BaseException:
        _wipe(root)
        marker.unlink(missing_ok=True)
        raise
    marker.unlink(missing_ok=True)
    return repo


def bootstrap(settings: Settings) -> GitRepo:
    """Open the data repo, creating (or cloning) it when the directory is empty.

    "Empty" means empty apart from `.ocrwiki/`. An unreachable remote or one
    without `main` leads to a fresh init with `origin` added; startup goes on.
    A failed init/clone is rolled back, and after a crash the leftovers are
    cleaned at the next start (via a marker in `.ocrwiki/`), so a half-made
    repo is never trusted.
    """
    root = settings.data_dir
    remote = settings.data_remote
    if remote and remote.startswith("-"):
        raise BootstrapError("DATA_REMOTE must not start with '-'")
    root.mkdir(parents=True, exist_ok=True)
    settings.state_dir.mkdir(exist_ok=True)
    settings.staging_dir.mkdir(exist_ok=True)
    marker = settings.state_dir / _MARKER
    with git_lock(root):
        if marker.exists():  # a previous bootstrap was interrupted
            _wipe(root)
            marker.unlink(missing_ok=True)
        shutil.rmtree(root / _CLONE_TMP, ignore_errors=True)
        if (root / ".git").exists():
            repo = GitRepo(root)
            if repo.head() is not None:
                return repo
            shutil.rmtree(root / ".git")  # no commits: never initialised
        if any(p.name != ".ocrwiki" for p in root.iterdir()):
            raise BootstrapError(
                f"{root} contains files but is not a git repository; refusing to touch it"
            )
        if remote and _remote_has_main(GitRepo(root), remote):
            return _clone_into(root, remote, marker)
        return _init_fresh(root, remote, marker)
