"""The inbox: check one submission (documents, the owner's words, or both), stage its
files, and queue one ingest job for it.

Every bad input becomes a "rejected" ``IngestOutcome``, never an exception and never a
job.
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
MAX_ITEM_FILES = 20
MAX_ITEM_BYTES = 200 * 1024 * 1024
MAX_TITLE_CHARS = 200
UNSUPPORTED = "unsupported type (PDF, JPEG, PNG, HEIC or WebP)"

# one upload at a time per process: the duplicate check and the proposal it leads to
# must not interleave with another upload of the same file
_accept_lock = threading.Lock()
_TEXT_TOO_LONG = f"What happened is longer than {MAX_UPLOAD_BYTES // 2**20} MB"

OPEN_STATUSES = ("working", "ready", "failed")


@dataclass(frozen=True)
class IngestOutcome:
    filename: str
    status: Literal["queued", "rejected"]
    message: str
    proposal_id: int | None = None
    existing: str | None = None


def _one_line(text: str, fallback: str) -> str:
    """``text`` without control characters, stripped and capped in length."""
    text = "".join(c for c in text if unicodedata.category(c)[0] != "C").strip()
    return text[:MAX_TITLE_CHARS].strip() or fallback


def clean_line(text: str | None) -> str | None:
    """``text`` on one line, whitespace collapsed and capped; None when blank."""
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


def _open_hashes(app: AppState) -> dict[str, int]:
    """Hash -> id of the oldest open proposal holding that document."""
    found: dict[str, int] = {}
    for status in OPEN_STATUSES:
        for p in app.db.list_proposals(status):
            for r in Changeset.model_validate_json(p.changeset_json).raw:
                if r.hash not in found or p.id < found[r.hash]:
                    found[r.hash] = p.id
    return found


def _reject(message: str, title: str = "Ingest", existing: str | None = None) -> IngestOutcome:
    return IngestOutcome(title, "rejected", message, None, existing)


def accept_item(
    app: AppState, files: list[tuple[str, bytes]], text: str, about: str | None = None,
) -> IngestOutcome:
    """One submission (files, text, or both) becomes one proposal and one job."""
    text = text.strip()
    if not files and not text:
        return _reject("Add a file or write what happened")
    if len(text.encode("utf-8")) > MAX_UPLOAD_BYTES:
        return _reject(_TEXT_TOO_LONG)
    if len(files) > MAX_ITEM_FILES:
        return _reject(f"At most {MAX_ITEM_FILES} files in one item")
    if sum(len(d) for _, d in files) + len(text.encode("utf-8")) > MAX_ITEM_BYTES:
        return _reject(f"At most {MAX_ITEM_BYTES // 2**20} MB in one item")
    with _accept_lock:
        open_hashes = _open_hashes(app)
        raws: list[RawFile] = []
        payloads: list[bytes] = []
        for name, data in files:
            label = clean_title(name)
            if not data:
                return _reject(f"{label}: empty file")
            if len(data) > MAX_UPLOAD_BYTES:
                return _reject(f"{label}: larger than 50 MB")
            ext = sniff(data)
            if ext is None:
                return _reject(f"{label}: {UNSUPPORTED}")
            h = hashlib.sha256(data).hexdigest()
            if any(r.hash == h for r in raws):
                continue  # the same bytes twice: kept once
            committed = sorted((app.ctx.root / "raw").glob(f"{h}.*"))
            if committed:
                where = f"raw/{committed[0].name}"
                return _reject(f"{label} is already filed ({where}). To add to it, "
                               "submit only what happened.", existing=where)
            if h in open_hashes:
                where = f"proposal {open_hashes[h]}"
                return _reject(f"{label} is already in {where}. Reject that proposal, "
                               "then submit again with your text.", existing=where)
            raws.append(RawFile(hash=h, ext=ext, staged_name=f"{h}.{ext}", name=label))
            payloads.append(data)

        staged: list[RawFile] = []

        def unstage() -> None:  # no proposal points at them
            for raw in staged:
                (app.settings.staging_dir / raw.staged_name).unlink(missing_ok=True)

        try:
            for raw, data in zip(raws, payloads, strict=True):
                try:
                    _stage(app.settings.staging_dir, raw.staged_name, data)
                except OSError:
                    log.exception("could not stage upload %r", raw.name)
                    unstage()
                    return _reject(f"{raw.name}: could not store the file")
                staged.append(raw)
            notes = [NoteFile(id=new_ulid(), text=text)] if text else []
            if text:
                title = _one_line(text.splitlines()[0], "Note")
            else:
                title = raws[0].name + (f" and {len(raws) - 1} more" if len(raws) > 1 else "")
            source_ref = raws[0].ref if raws else notes[0].ref
            cs = Changeset(raw=raws, notes=notes, about=clean_line(about))
            with app.db.transaction():
                p = app.db.create_proposal(title, source_ref, changeset_json=cs.model_dump_json())
                app.db.enqueue_job("ingest_item", {}, p.id)
        except BaseException:
            unstage()
            raise
        return IngestOutcome(title, "queued", "queued", p.id)


def proceed_item(app: AppState, pid: int, text: str) -> str | None:
    """Go on without the files that could not be read, adding ``text`` to the note.

    None on success, otherwise the reason it was refused. The caller holds the
    proposal's lock; this takes the accept lock (after it, always in that order) so it
    can't interleave with an upload's duplicate check.
    """
    text = text.strip()
    with _accept_lock:
        p = app.db.get_proposal(pid)
        if p is None:
            return "No such proposal"
        cs = Changeset.model_validate_json(p.changeset_json or "{}")
        if not cs.unreadable:
            return "Nothing in this proposal is waiting for a decision"
        bad = {u.hash for u in cs.unreadable}
        dropped = [r for r in cs.raw if r.hash in bad]
        raw = [r for r in cs.raw if r.hash not in bad]
        notes = list(cs.notes)
        if text:
            if notes:
                notes[0] = notes[0].model_copy(update={"text": f"{notes[0].text}\n\n{text}"})
            else:
                notes = [NoteFile(id=new_ulid(), text=text)]
        if not raw and not notes:
            return "Write what happened first"
        if sum(len(n.text.encode("utf-8")) for n in notes) > MAX_UPLOAD_BYTES:
            return _TEXT_TOO_LONG
        cs = cs.model_copy(update={"raw": raw, "notes": notes, "unreadable": []})
        source_ref = raw[0].ref if raw else notes[0].ref
        with app.db.transaction():
            app.db.update_proposal(pid, status="working", error=None, source_ref=source_ref,
                                   changeset_json=cs.model_dump_json())
            app.db.enqueue_job("ingest_item", {}, pid, p.batch_id)
        for r in dropped:  # after the commit: a failure leaves a stray file only
            try:
                (app.settings.staging_dir / r.staged_name).unlink(missing_ok=True)
            except OSError:
                log.warning("could not delete staged file %s", r.staged_name, exc_info=True)
    return None
