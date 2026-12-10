"""Per-process application state shared by the web app, the inbox and the job runner."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from ocrwiki.ai.provider import Provider
from ocrwiki.appdb import AppDB
from ocrwiki.config import Settings
from ocrwiki.proposals.apply import RepoContext, recover_interrupted_apply

log = logging.getLogger(__name__)

# statuses an apply tag may record for its proposal (default "approved")
_APPLIED_STATUSES = ("approved", "kept")


@dataclass
class AppState:
    settings: Settings
    db: AppDB
    ctx: RepoContext
    provider_factory: Callable[[], Provider]
    # held while a job runs (ocrwiki.jobs.run_job): one job at a time per process
    job_lock: threading.Lock = field(default_factory=threading.Lock, repr=False,
                                     compare=False)

    def startup_recovery(self) -> None:
        """Undo or finish an approval a crash interrupted, then requeue jobs that were
        running. Safe to call more than once.

        An apply tagged ``{"proposal_id": N}`` (optionally ``"status": "kept"``) whose
        commit landed marks that proposal approved (or kept) with the commit sha; one
        that did not land leaves the proposal as it was, ready to approve again.
        """
        rec = recover_interrupted_apply(self.ctx)
        if rec is not None:
            tag = rec.tag if isinstance(rec.tag, dict) else {}
            pid = tag.get("proposal_id")
            status = tag.get("status", "approved")
            if rec.committed and isinstance(pid, int) and status in _APPLIED_STATUSES:
                self.db.update_proposal(pid, status=status, commit_sha=rec.sha, error=None)
                log.warning("recovered an interrupted apply: proposal %s %s as %s",
                            pid, status, rec.sha)
            elif rec.committed:
                log.warning("recovered an interrupted apply committed as %s (tag %r)",
                            rec.sha, rec.tag)
            else:
                log.warning("rolled back an interrupted apply (tag %r); it can be retried",
                            rec.tag)
        n = self.db.requeue_running()
        if n:
            log.warning("requeued %d job(s) interrupted by a restart", n)
