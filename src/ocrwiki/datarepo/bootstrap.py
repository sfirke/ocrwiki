"""Create or open the data repo at settings.data_dir."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

from ocrwiki.config import Settings
from ocrwiki.datarepo.git import GitError, GitRepo, git_lock
from ocrwiki.packs.loader import BUILTIN_PACKS_DIR

log = logging.getLogger(__name__)

LFS_ATTRIBUTES = "raw/** filter=lfs diff=lfs merge=lfs -text\n"
BOOTSTRAP_AUTHOR = "ocrwiki <ocrwiki@localhost>"
_CLONE_TMP = ".ocrwiki-clone"


class BootstrapError(Exception):
    pass


def _remote_has_main(repo: GitRepo, remote: str) -> bool:
    try:
        proc = repo._run("ls-remote", "--heads", remote, "main", timeout=60, check=False)
    except GitError as e:
        log.warning("cannot reach data remote %s: %s", remote, e.stderr.strip())
        return False
    if proc.returncode != 0:
        log.warning("cannot reach data remote %s: %s", remote, proc.stderr.strip())
        return False
    return bool(proc.stdout.strip())


def _clone_into(root: Path, remote: str) -> GitRepo:
    tmp = root / _CLONE_TMP
    try:
        GitRepo(root)._run("clone", remote, str(tmp))
        for child in tmp.iterdir():
            shutil.move(str(child), root / child.name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    repo = GitRepo(root)
    repo._run("lfs", "install", "--local")
    try:
        repo._run("lfs", "pull")
    except GitError as e:
        log.warning("git lfs pull failed after clone: %s", e.stderr.strip())
    return repo


def _init_fresh(root: Path, remote: str | None) -> GitRepo:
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
        repo._run("remote", "add", "origin", remote)
    repo.commit_all("Initialize data repo", BOOTSTRAP_AUTHOR)
    return repo


def bootstrap(settings: Settings) -> GitRepo:
    """Open the data repo, creating (or cloning) it when the directory is empty.

    "Empty" means empty apart from `.ocrwiki/`. An unreachable remote or one
    without `main` leads to a fresh init with `origin` added; startup goes on.
    """
    root = settings.data_dir
    root.mkdir(parents=True, exist_ok=True)
    settings.state_dir.mkdir(exist_ok=True)
    settings.staging_dir.mkdir(exist_ok=True)
    with git_lock(root):
        if (root / ".git").exists():
            return GitRepo(root)
        if any(p.name != ".ocrwiki" for p in root.iterdir()):
            raise BootstrapError(
                f"{root} contains files but is not a git repository; refusing to touch it"
            )
        remote = settings.data_remote
        if remote and _remote_has_main(GitRepo(root), remote):
            return _clone_into(root, remote)
        return _init_fresh(root, remote)
