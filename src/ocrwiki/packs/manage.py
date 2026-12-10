"""Enable, hide and remove packs in the data repo."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import yaml

from ocrwiki.datarepo.git import GitRepo, git_lock
from ocrwiki.packs.loader import BUILTIN_PACKS_DIR


class PackError(Exception):
    pass


class PackInUse(PackError):
    pass


def _pack_dir(repo: GitRepo, name: str) -> Path:
    if not name or "/" in name or name.startswith("."):
        raise PackError(f"invalid pack name {name!r}")
    return repo.path / "packs" / name


def enable_pack(repo: GitRepo, name: str, author: str) -> str:
    """Copy a built-in pack into the repo and commit; returns the commit sha.

    Raises PackError if the pack is unknown or already enabled.
    """
    dest = _pack_dir(repo, name)
    src = BUILTIN_PACKS_DIR / name
    if not (src / "pack.yaml").is_file():
        raise PackError(f"unknown built-in pack {name!r}")
    with git_lock(repo.path):
        if dest.exists():
            raise PackError(f"pack {name!r} is already enabled")
        shutil.copytree(src, dest)
        return repo.commit_all(f"Enable pack {name}", author)


def set_pack_hidden(repo: GitRepo, name: str, hidden: bool, author: str) -> str | None:
    """Set `hidden:` in the pack's pack.yaml and commit.

    Returns the commit sha, or None if the value was already as requested.
    """
    path = _pack_dir(repo, name) / "pack.yaml"
    with git_lock(repo.path):
        if not path.is_file():
            raise PackError(f"pack {name!r} is not enabled")
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if bool(data.get("hidden", False)) == hidden:
            return None
        data["hidden"] = hidden
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        verb = "Hide" if hidden else "Unhide"
        return repo.commit_all(f"{verb} pack {name}", author)


def _usage(repo: GitRepo, prefix: str) -> list[str]:
    used: list[str] = []
    subjects_file = repo.path / "subjects" / "subjects.yaml"
    if subjects_file.is_file():
        data = yaml.safe_load(subjects_file.read_text(encoding="utf-8")) or {}
        for s in data.get("subjects") or []:
            if str(s.get("type", "")).startswith(prefix):
                used.append(f"subject {s.get('id')}")
    for f in sorted((repo.path / "ledger" / "events").glob("*.json")):
        ev = json.loads(f.read_text(encoding="utf-8"))
        if any(str(ev.get(k) or "").startswith(prefix) for k in ("kind", "category")):
            used.append(f"event {f.stem}")
    return used


def remove_pack(repo: GitRepo, name: str, author: str) -> str:
    """Delete packs/<name> and commit; raises PackInUse if any data uses it."""
    dest = _pack_dir(repo, name)
    with git_lock(repo.path):
        if not dest.is_dir():
            raise PackError(f"pack {name!r} is not enabled")
        used = _usage(repo, f"{name}.")
        if used:
            raise PackInUse(f"pack {name!r} is in use by: {', '.join(used[:5])}")
        shutil.rmtree(dest)
        return repo.commit_all(f"Remove pack {name}", author)
