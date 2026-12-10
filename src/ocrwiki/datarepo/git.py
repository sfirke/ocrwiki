"""Thin wrapper over the git CLI for the data repo.

The wrapper is independent of the host's git config: signing is disabled,
prompts are off, and commit identity comes from the environment.

Locking: ``GitRepo`` methods do NOT acquire the per-path lock. Callers that
perform a multi-step write (for example approve: write files, commit, push)
must hold ``git_lock(path)`` across the whole sequence.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

_locks: dict[Path, threading.Lock] = {}
_locks_guard = threading.Lock()

PUSH_TIMEOUT = 120
_TRAILER_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")
_URL_CREDS_RE = re.compile(r"(\w+://)[^/@\s]+@")
_SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


def redact(text: str) -> str:
    return _URL_CREDS_RE.sub(r"\1***@", text)
_AUTHOR_RE = re.compile(r"^\s*([^<>\r\n]+?)\s*<([^<>\s]+)>\s*$")


def git_lock(path: Path) -> threading.Lock:
    """Return the one lock shared by everything that writes to this repo path."""
    key = Path(path).resolve()
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


class GitError(Exception):
    def __init__(self, cmd: list[str], stderr: str):
        super().__init__(f"{' '.join(cmd)}: {stderr.strip()}")
        self.cmd = cmd
        self.stderr = stderr


class NothingToCommit(Exception):
    pass


@dataclass(frozen=True)
class PushResult:
    ok: bool
    error: str | None = None


def parse_author(author: str) -> tuple[str, str]:
    m = _AUTHOR_RE.match(author or "")
    if not m:
        raise ValueError(f"author must look like 'Name <email>', got {author!r}")
    return m.group(1), m.group(2)


class GitRepo:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _run(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args]
        full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
        full_env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
        try:
            proc = subprocess.run(
                cmd, cwd=self.path, env=full_env, capture_output=True,
                text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise GitError(cmd, f"timed out after {e.timeout}s") from e
        if check and proc.returncode != 0:
            raise GitError(cmd, proc.stderr)
        return proc

    def run(self, *args: str) -> str:
        """Run an arbitrary git command and return stripped stdout."""
        return self._run(*args).stdout.strip()

    def log_for(self, path: str, n: int = 10) -> list[str]:
        """The last ``n`` commits touching ``path`` as ``<sha> <date> <author> <subject>``
        lines (empty when the path has no history)."""
        proc = self._run(
            "log", f"-n{int(n)}", "--format=%h %ad %an %s", "--date=short", "--", path,
            check=False,
        )
        return proc.stdout.splitlines() if proc.returncode == 0 else []

    def commit_all(self, message: str, author: str, trailers: dict[str, str] | None = None) -> str:
        name, email = parse_author(author)
        for key, value in (trailers or {}).items():
            if not _TRAILER_KEY_RE.match(key) or "\r" in value or "\n" in value:
                raise ValueError(f"invalid trailer {key!r}")
        self._run("add", "-A")
        if self._run("diff", "--cached", "--quiet", check=False).returncode == 0:
            raise NothingToCommit()
        args = ["commit", "-m", message, f"--author={name} <{email}>"]
        for key, value in (trailers or {}).items():
            args += ["--trailer", f"{key}: {value}"]
        env = {
            "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email,
        }
        self._run(*args, env=env)
        return self.head() or ""

    def head(self) -> str | None:
        proc = self._run("rev-parse", "--verify", "-q", "HEAD", check=False)
        return proc.stdout.strip() if proc.returncode == 0 else None

    def is_dirty(self) -> bool:
        return bool(self._run("status", "--porcelain").stdout.strip())

    def reset_hard_clean(self, sha: str | None = None) -> None:
        """Reset the branch and tree to ``sha`` (default HEAD) and remove untracked
        files, keeping ``.ocrwiki/``."""
        if sha is not None and not _SHA_RE.match(sha):
            raise ValueError(f"not a commit sha: {sha!r}")
        self._run("reset", "--hard", sha or "HEAD")
        self._run("clean", "-fd", "-e", ".ocrwiki")

    def has_remote(self) -> bool:
        return "origin" in self._run("remote").stdout.split()

    def push(self) -> PushResult:
        """Push main to origin. Never raises; failures come back in the result."""
        try:
            proc = self._run("push", "origin", "main", timeout=PUSH_TIMEOUT, check=False)
        except GitError as e:
            return PushResult(False, redact(e.stderr.strip())[-500:])
        except OSError as e:
            return PushResult(False, redact(str(e))[-500:])
        if proc.returncode == 0:
            return PushResult(True, None)
        return PushResult(False, redact(proc.stderr.strip())[-500:] or "push failed")

    def read_file_at_head(self, path: str) -> str | None:
        proc = self._run("show", f"HEAD:{path}", check=False)
        return proc.stdout if proc.returncode == 0 else None
