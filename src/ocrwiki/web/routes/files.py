"""Serving raw documents, staged uploads and notes to signed-in users.

Every path is built from a validated hash or note id plus a known extension, never
from request text, and a symlink or a file outside its directory is a 404. Responses
carry a sandboxing CSP so a crafted file can't run script in this origin.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response

from ocrwiki.web.deps import CurrentUser, get_state

router = APIRouter()

HASH_RE = re.compile(r"^[0-9a-f]{64}$")
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
CONTENT_TYPES = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "heic": "image/heic",
}
NOTE_TYPE = "text/plain; charset=utf-8"
FILE_CSP = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
# Chromium's PDF viewer will not load under a sandbox directive
PDF_CSP = "default-src 'none'; frame-ancestors 'none'"
LFS_MAGIC = b"version https://git-lfs.github.com/spec/v1"


def _not_found(message: str = "Not found") -> Response:
    return PlainTextResponse(message, status_code=404)


def _safe_file(base: Path, parts: tuple[str, ...], name: str) -> Path | None:
    """``base/<parts>/name`` if it is a regular, non-symlink file and neither the file
    nor any directory on the way is a symlink out of ``base``."""
    directory = base.joinpath(*parts)
    path = directory / name
    try:
        if directory.resolve() != base.resolve().joinpath(*parts):
            return None
        if path.is_symlink() or not path.is_file():
            return None
        if path.resolve().parent != directory.resolve():
            return None
    except OSError:
        return None
    return path


def _is_lfs_pointer(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(len(LFS_MAGIC)) == LFS_MAGIC
    except OSError:
        return False


def _send(path: Path, media_type: str) -> Response:
    if _is_lfs_pointer(path):
        return _not_found("This file is stored in Git LFS and has not been fetched yet.")
    headers = {
        "Content-Disposition": f'inline; filename="{path.name}"',
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": PDF_CSP if media_type == "application/pdf" else FILE_CSP,
    }
    return FileResponse(path, media_type=media_type, headers=headers)


def _serve_document(base: Path, parts: tuple[str, ...], digest: str) -> Response:
    if not HASH_RE.fullmatch(digest):
        return _not_found()
    for ext, media_type in CONTENT_TYPES.items():
        path = _safe_file(base, parts, f"{digest}.{ext}")
        if path is not None:
            return _send(path, media_type)
    return _not_found()


@router.get("/files/staged/{digest}")
def staged_file(digest: str, request: Request, user: CurrentUser) -> Response:
    return _serve_document(get_state(request).settings.state_dir, ("staging",), digest)


@router.get("/files/note/{note_id}")
def note_file(note_id: str, request: Request, user: CurrentUser) -> Response:
    if not ULID_RE.fullmatch(note_id):
        return _not_found()
    path = _safe_file(get_state(request).ctx.root, ("raw", "notes"), f"{note_id}.md")
    return _not_found() if path is None else _send(path, NOTE_TYPE)


@router.get("/files/{digest}")
def raw_file(digest: str, request: Request, user: CurrentUser) -> Response:
    return _serve_document(get_state(request).ctx.root, ("raw",), digest)
