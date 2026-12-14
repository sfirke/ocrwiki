"""The job runner: one job at a time, each in a worker thread, in the web process.

A handler turns a queued job into a ready (or failed) proposal. Whatever a handler
raises fails that job and its proposal with a message for the reviewer; the runner
itself never stops on a handler error. A job that was running when the process died
is put back in the queue at the next start (``AppState.startup_recovery``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ocrwiki.ai.agent import AgentError, AgentOutcome, run_propose
from ocrwiki.ai.extract import ExtractError, extract
from ocrwiki.ai.provider import (
    ModelUnavailable,
    Provider,
    ProviderError,
    ProviderRefused,
    Usage,
    msgs_to_json,
)
from ocrwiki.appdb import Job, Proposal
from ocrwiki.proposals.changeset import Changeset
from ocrwiki.state import AppState
from ocrwiki.tools import ToolContext

log = logging.getLogger(__name__)

# a job's result never reopens a proposal the reviewer has already closed
CLOSED_STATUSES = ("approved", "rejected", "kept")
_ENV_VAR = {"extract": "EXTRACT_MODEL", "write": "WRITE_MODEL"}


class JobError(Exception):
    """A job failed for a reason the reviewer should read as is."""


@dataclass
class JobRun:
    """One job being run: its handler's view of the app, plus the current phase
    (which model setting a failing model call belongs to)."""

    app: AppState
    job: Job
    phase: Literal["extract", "write"] = "write"
    _provider: Provider | None = None

    @property
    def provider(self) -> Provider:
        if self._provider is None:
            self._provider = self.app.provider_factory()
        return self._provider

    def usage_cb(self, purpose: str, model: str, usage: Usage) -> None:
        self.app.db.record_usage(
            job_id=self.job.id, proposal_id=self.job.proposal_id, purpose=purpose,
            model=model, input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
        )

    def proposal(self) -> Proposal:
        pid = self.job.proposal_id
        p = self.app.db.get_proposal(pid) if pid is not None else None
        if p is None:
            raise JobError(f"job {self.job.id} has no proposal")
        return p

    def changeset(self) -> Changeset:
        p = self.proposal()
        return Changeset.model_validate_json(p.changeset_json or "{}")

    def save(self, **fields) -> bool:
        """Update the job's proposal unless the reviewer has closed it meanwhile.
        Call inside ``db.transaction()`` so the check and the write are one step."""
        p = self.proposal()
        if p.status in CLOSED_STATUSES:
            log.info("proposal %s is %s; not storing job %s's result",
                     p.id, p.status, self.job.id)
            return False
        self.app.db.update_proposal(p.id, **fields)
        return True


def _base_changeset(cs: Changeset) -> Changeset:
    """The source part of a changeset (documents, notes, extraction, the uploader's
    hint) without any earlier agent output, so a job that is run again proposes from
    scratch."""
    return Changeset(raw=cs.raw, notes=cs.notes, extracted=cs.extracted,
                     about=cs.about).model_copy(deep=True)


def _save_outcome(run: JobRun, cs: Changeset, outcome: AgentOutcome) -> None:
    """Store the agent's result and finish the job, atomically."""
    chat = [{"role": "agent", "text": outcome.summary}] if outcome.summary else []
    with run.app.db.transaction():
        run.save(
            changeset_json=cs.model_dump_json(),
            agent_messages=msgs_to_json(outcome.messages),
            check_errors=[e.model_dump(mode="json") for e in outcome.check_errors],
            chat=chat,
            status="ready",
            error=None,
        )
        run.app.db.finish_job(run.job.id)


def _ingest(run: JobRun, h: str | None = None) -> None:
    app = run.app
    h = h or (run.job.payload or {}).get("hash")
    cs = run.changeset()
    raw = next((r for r in cs.raw if r.hash == h), None)
    if raw is None:
        raise JobError(f"the proposal has no document sha256:{h}")
    extracted = next((x for x in cs.extracted if x.hash == h), None)
    if extracted is None:  # a retry after extraction succeeded never re-extracts
        path = app.settings.staging_dir / raw.staged_name
        if not path.is_file():
            raise JobError(f"the staged upload {raw.staged_name} is missing; upload it again")
        run.phase = "extract"
        extracted = extract(run.provider, app.settings, app.ctx.packs, path, raw.ext,
                            run.usage_cb)
        cs = cs.model_copy(update={"extracted": [*cs.extracted, extracted]})
        with app.db.transaction():
            run.save(changeset_json=cs.model_dump_json())
    run.phase = "write"
    tctx = ToolContext(ctx=app.ctx, cs=_base_changeset(cs), source_refs=[raw.ref])
    outcome = run_propose(run.provider, app.settings, tctx, [extracted], None, run.usage_cb)
    _save_outcome(run, tctx.cs, outcome)


def _ingest_note(run: JobRun, note_id: str | None = None) -> None:
    cs = run.changeset()
    note_id = note_id or (run.job.payload or {}).get("note_id")
    note = next((n for n in cs.notes if n.id == note_id), None)
    if note is None:
        raise JobError(f"the proposal has no note {note_id}")
    run.phase = "write"
    tctx = ToolContext(ctx=run.app.ctx, cs=_base_changeset(cs), source_refs=[note.ref])
    outcome = run_propose(run.provider, run.app.settings, tctx, [], note, run.usage_cb)
    _save_outcome(run, tctx.cs, outcome)


def _ingest_item(run: JobRun) -> None:
    """Temporary bridge until the one-run handler replaces ``_ingest``/``_ingest_note``:
    the first document, else the first note, read from the changeset."""
    cs = run.changeset()
    if cs.raw:
        _ingest(run, cs.raw[0].hash)
    elif cs.notes:
        _ingest_note(run, cs.notes[0].id)
    else:
        raise JobError("the proposal has no document or note")


HANDLERS: dict[str, Callable[[JobRun], None]] = {
    "ingest_item": _ingest_item,
    "ingest": _ingest,
    "ingest_note": _ingest_note,
}


def _error_message(run: JobRun, exc: Exception) -> str:
    if isinstance(exc, ModelUnavailable):
        return (f"Model {exc.model} is unavailable; set {_ENV_VAR[run.phase]} "
                "to a current model")
    if isinstance(exc, ProviderError) and exc.retryable:
        return f"{exc} (a temporary problem; retry the job to try again)"
    if isinstance(exc, JobError | ExtractError | AgentError | ProviderRefused | ProviderError):
        return str(exc) or type(exc).__name__
    log.error("job %s (%s) failed", run.job.id, run.job.kind, exc_info=exc)
    return f"internal error: {type(exc).__name__}: {exc}"


def run_job(app: AppState, job: Job) -> None:
    """Run one claimed job to the end and record the result. Never raises.

    The result (proposal + job status) is written in one transaction, so a crash
    leaves either both or neither; a job requeued after a crash is simply run again
    (handlers start from the source part of the changeset, so a re-run is idempotent).
    """
    with app.job_lock:
        _run_job(app, job)


def _run_job(app: AppState, job: Job) -> None:
    run = JobRun(app, job)
    try:
        handler = HANDLERS.get(job.kind)
        if handler is None:
            raise JobError(f"unknown job kind {job.kind!r}")
        handler(run)  # normally finishes the job itself, with its result
        with app.db.transaction():
            current = app.db.get_job(job.id)
            if current is not None and current.status == "running":
                app.db.finish_job(job.id)
        return
    except Exception as exc:
        message = _error_message(run, exc)
    log.warning("job %s (%s) failed: %s", job.id, job.kind, message)
    try:
        with app.db.transaction():
            app.db.fail_job(job.id, message)
            if job.proposal_id is not None and app.db.get_proposal(job.proposal_id):
                run.save(status="failed", error=message)
    except Exception:
        log.exception("could not record the failure of job %s", job.id)


def run_pending_jobs(app: AppState) -> int:
    """Run queued jobs in this thread until none is left; returns how many ran.

    For tests (and scripts) only: never call it while a ``JobRunner`` is live.
    """
    n = 0
    while (job := app.db.claim_next_job()) is not None:
        run_job(app, job)
        n += 1
    return n


class JobRunner:
    def __init__(self, app: AppState, poll_s: float = 0.5) -> None:
        self.app = app
        self.poll_s = poll_s
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        """Start polling. Must be called with an event loop running, after
        ``AppState.startup_recovery`` (the web app runs it before serving)."""
        if self._task is not None:
            return
        if self.app.job_lock.locked():
            raise RuntimeError("a job from a stopped runner is still running")
        self._task = asyncio.get_running_loop().create_task(self._loop(), name="job-runner")

    async def stop(self) -> None:
        """Stop polling. A job in flight keeps running in its thread and records its
        own result; if the process exits first, it is requeued at the next start."""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def run_one(self) -> bool:
        job = await asyncio.to_thread(self.app.db.claim_next_job)
        if job is None:
            return False
        await asyncio.to_thread(run_job, self.app, job)
        return True

    async def run_until_idle(self) -> int:
        n = 0
        while await self.run_one():
            n += 1
        return n

    async def _loop(self) -> None:
        while True:
            try:
                ran = await self.run_one()
            except asyncio.CancelledError:
                raise
            except Exception:  # e.g. the database is briefly locked
                log.exception("job runner error")
                ran = False
            if not ran:
                await asyncio.sleep(self.poll_s)
