"""The inbox: check uploads, stage them, and queue one ingest job per new document.

Every bad input becomes a per-file ``IngestOutcome`` ("rejected" or "duplicate"),
never an exception and never a job.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ocrwiki.ai.extract import sniff
from ocrwiki.core.model import new_ulid
from ocrwiki.proposals.changeset import Changeset, NoteFile, RawFile
from ocrwiki.state import AppState

log = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_TITLE_CHARS = 200
UNSUPPORTED = "unsupported type (PDF, JPEG, PNG, HEIC or WebP)"

# one upload at a time per process: the duplicate check and the proposal it leads to
# must not interleave with another upload of the same file
_accept_lock = threading.Lock()


@dataclass(frozen=True)
class IngestOutcome:
    filename: str
    status: Literal["queued", "duplicate", "rejected"]
    message: str
    proposal_id: int | None = None
    existing: str | None = None


def _one_line(text: str, fallback: str) -> str:
    """``text`` without control characters, stripped and capped in length."""
    text = "".join(c for c in text if unicodedata.category(c)[0] != "C").strip()
    return text[:MAX_TITLE_CHARS].strip() or fallback


def clean_about(text: str | None) -> str | None:
    """The uploader's "for" hint on one line, whitespace collapsed; None when blank."""
    return _one_line(" ".join((text or "").split()), "") or None


def clean_title(name: str) -> str:
    """A proposal title from an upload's name: its base name only."""
    return _one_line(name.replace("\\", "/").rsplit("/", 1)[-1], "upload")


def _stage(staging: Path, name: str, data: bytes) -> None:
    """Write ``staging/<name>`` atomically (temp file + rename)."""
    staging.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=staging, prefix=".tmp-upload-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, staging / name)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _known(app: AppState, h: str) -> str | None:
    """Where a document with this hash already is: a committed raw file or an open
    proposal."""
    committed = sorted((app.ctx.root / "raw").glob(f"{h}.*"))
    if committed:
        return f"raw/{committed[0].name}"
    p = app.db.find_open_proposal(f"sha256:{h}")
    return f"proposal {p.id}" if p is not None else None


def accept_files(
    app: AppState, files: list[tuple[str, bytes]], batch_label: str | None,
    about: str | None = None,
) -> list[IngestOutcome]:
    about = clean_about(about)
    with _accept_lock:
        outcomes: list[IngestOutcome | None] = []
        accepted: list[tuple[int, str, RawFile]] = []  # (index, title, raw)
        seen: dict[str, str] = {}
        for name, data in files:
            title = clean_title(name)

            def done(status, message, existing=None, title=title):
                outcomes.append(IngestOutcome(title, status, message, None, existing))

            if not data:
                done("rejected", "empty file")
                continue
            if len(data) > MAX_UPLOAD_BYTES:
                done("rejected", "larger than 50 MB")
                continue
            ext = sniff(data)
            if ext is None:
                done("rejected", UNSUPPORTED)
                continue
            h = hashlib.sha256(data).hexdigest()
            existing = seen.get(h) or _known(app, h)
            if existing is not None:
                done("duplicate", f"already uploaded ({existing})", existing)
                continue
            raw = RawFile(hash=h, ext=ext, staged_name=f"{h}.{ext}")
            try:
                _stage(app.settings.staging_dir, raw.staged_name, data)
            except OSError:
                log.exception("could not stage upload %r", title)
                done("rejected", "could not store the file")
                continue
            seen[h] = f"{title}, earlier in this upload"
            accepted.append((len(outcomes), title, raw))
            outcomes.append(None)

        if accepted:
            try:
                _create_proposals(app, accepted, batch_label, about, outcomes)
            except BaseException:
                for _, _, raw in accepted:  # no proposal points at them
                    (app.settings.staging_dir / raw.staged_name).unlink(missing_ok=True)
                raise
        return [o for o in outcomes if o is not None]


def _create_proposals(app: AppState, accepted: list[tuple[int, str, RawFile]],
                      batch_label: str | None, about: str | None,
                      outcomes: list[IngestOutcome | None]) -> None:
    """One transaction: the batch (for more than one file), proposals and jobs."""
    with app.db.transaction():
        batch_id = app.db.create_batch(batch_label) if len(accepted) > 1 else None
        for i, title, raw in accepted:
            cs = Changeset(raw=[raw], about=about)
            p = app.db.create_proposal(title, raw.ref, batch_id=batch_id,
                                       changeset_json=cs.model_dump_json())
            app.db.enqueue_job("ingest", {"hash": raw.hash, "ext": raw.ext},
                               p.id, batch_id)
            outcomes[i] = IngestOutcome(title, "queued", "queued", p.id)


def accept_note(app: AppState, text: str, about: str | None = None) -> IngestOutcome:
    text = text.strip()
    if not text:
        return IngestOutcome("note", "rejected", "empty note")
    if len(text.encode("utf-8")) > MAX_UPLOAD_BYTES:
        return IngestOutcome("note", "rejected", "larger than 50 MB")
    title = _one_line("Note: " + text.splitlines()[0], "Note")
    note = NoteFile(id=new_ulid(), text=text)
    with _accept_lock, app.db.transaction():
        cs = Changeset(notes=[note], about=clean_about(about))
        p = app.db.create_proposal(title, note.ref, changeset_json=cs.model_dump_json())
        app.db.enqueue_job("ingest_note", {"note_id": note.id}, p.id)
    return IngestOutcome(title, "queued", "queued", p.id)
