import asyncio
import dataclasses

import pytest
from helpers import PNG, sha

from ocrwiki.ai.provider import (
    ModelUnavailable,
    ProviderError,
    ProviderRefused,
    reply_text,
    reply_tools,
    tool_use,
)
from ocrwiki.ingest import accept_item
from ocrwiki.jobs import JobRunner, run_pending_jobs
from ocrwiki.proposals.apply import Recovery
from ocrwiki.proposals.changeset import Changeset

EVENT = {"subject": "kitchen-bed", "kind": "garden.planting", "date": "2026-04-02",
         "summary": "Planted carrots", "category": None,
         "fields_json": '{"crop": "carrot"}', "sources": None, "tags": None}
FIELDS = {"document": {"kind": "receipt"}, "items": []}


def agent_script(summary="Planted carrots in the kitchen bed"):
    return [reply_tools(tool_use("add_event", EVENT)),
            reply_tools(tool_use("finish", {"summary": summary}))]


def upload(app, pdf_bytes) -> int:
    o = accept_item(app, [("receipt.pdf", pdf_bytes)], "")
    assert o.status == "queued"
    return o.proposal_id


async def wait_idle(app, timeout=10.0):
    async with asyncio.timeout(timeout):
        while app.db.list_jobs("queued") or app.db.list_jobs("running"):
            await asyncio.sleep(0.01)


def cs_of(app, pid) -> Changeset:
    return Changeset.model_validate_json(app.db.get_proposal(pid).changeset_json)


@pytest.mark.anyio
async def test_runner_completes_ingest(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, *agent_script()]
    pid = upload(app, pdf_bytes)
    runner = JobRunner(app, poll_s=0.01)
    runner.start()
    try:
        await wait_idle(app)
    finally:
        await runner.stop()
    p = app.db.get_proposal(pid)
    assert p.status == "ready" and p.error is None
    cs = cs_of(app, pid)
    assert len(cs.events) == 1 and cs.events[0].sources == [p.source_ref]
    assert len(cs.extracted) == 1 and cs.extracted[0].method == "text-layer"
    assert p.check_errors == []
    assert p.agent_messages and p.agent_messages[0]["role"] == "user"
    assert p.chat == [{"role": "agent", "text": "Planted carrots in the kitchen bed"}]
    [job] = app.db.list_jobs()
    assert job.status == "done"
    assert app.db.usage_for_proposal(pid) == (3, 3)  # 1 extract + 2 write calls
    assert [c["method"] for c in fake_provider.calls] == ["json", "chat", "chat"]


@pytest.mark.anyio
async def test_restart_requeues_running_job(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, *agent_script()]
    pid = upload(app, pdf_bytes)
    claimed = app.db.claim_next_job()  # the process died while this job was running
    assert app.db.get_job(claimed.id).status == "running"
    app.startup_recovery()  # the web app's startup does this before starting the runner
    runner = JobRunner(app, poll_s=0.01)
    runner.start()
    try:
        await wait_idle(app)
    finally:
        await runner.stop()
    assert app.db.get_job(claimed.id).status == "done"
    assert app.db.get_proposal(pid).status == "ready"


@pytest.mark.anyio
async def test_stop_does_not_wait_for_the_job_in_flight(app, fake_provider, pdf_bytes,
                                                         monkeypatch):
    import threading

    import ocrwiki.jobs as jobs_mod

    gate, started = threading.Event(), threading.Event()
    real = jobs_mod.HANDLERS["ingest_item"]

    def slow(run):
        started.set()
        gate.wait(5)
        real(run)

    monkeypatch.setitem(jobs_mod.HANDLERS, "ingest_item", slow)
    fake_provider.script += [FIELDS, *agent_script()]
    pid = upload(app, pdf_bytes)
    runner = JobRunner(app, poll_s=0.01)
    runner.start()
    await asyncio.to_thread(started.wait, 5)
    async with asyncio.timeout(1):
        await runner.stop()
    [job] = app.db.list_jobs()
    assert job.status == "running"  # a crash now would leave it for requeue_running
    gate.set()
    await wait_idle(app)  # the abandoned thread still records its result
    assert app.db.get_job(job.id).status == "done"
    assert app.db.get_proposal(pid).status == "ready"


@pytest.mark.anyio
async def test_unavailable_model_message(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, ModelUnavailable(app.settings.write_model)]
    pid = upload(app, pdf_bytes)
    runner = JobRunner(app)
    await runner.run_until_idle()
    p = app.db.get_proposal(pid)
    want = (f"Model {app.settings.write_model} is unavailable; set WRITE_MODEL to a "
            "current model")
    assert p.status == "failed" and p.error == want
    assert app.db.list_jobs()[0].error == want


def test_unavailable_extract_model_names_extract_env(app, fake_provider, pdf_bytes):
    fake_provider.script += [ModelUnavailable(app.settings.extract_model)]
    pid = upload(app, pdf_bytes)
    run_pending_jobs(app)
    assert "set EXTRACT_MODEL" in app.db.get_proposal(pid).error


def test_phase_decides_env_var_when_models_are_equal(app, fake_provider, pdf_bytes):
    app.settings = dataclasses.replace(app.settings, write_model=app.settings.extract_model)
    fake_provider.script += [FIELDS, ModelUnavailable(app.settings.extract_model)]
    pid = upload(app, pdf_bytes)
    run_pending_jobs(app)
    assert "set WRITE_MODEL" in app.db.get_proposal(pid).error


def test_retry_after_agent_failure_reuses_extraction(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, ProviderError("overloaded", retryable=True)]
    pid = upload(app, pdf_bytes)
    run_pending_jobs(app)
    p = app.db.get_proposal(pid)
    assert p.status == "failed" and "overloaded" in p.error and "retry" in p.error.lower()
    assert len(cs_of(app, pid).extracted) == 1  # saved before the agent ran

    fake_provider.calls.clear()
    fake_provider.script += agent_script()
    app.db.update_proposal(pid, status="working", error=None)
    app.db.enqueue_job("ingest_item", {}, pid)
    run_pending_jobs(app)
    assert app.db.get_proposal(pid).status == "ready"
    assert [c["method"] for c in fake_provider.calls] == ["chat", "chat"]  # no extract call
    assert len(cs_of(app, pid).extracted) == 1


def test_retry_after_a_later_files_extraction_error_keeps_the_earlier_one(
        app, fake_provider, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes), ("b.pdf", pdf_bytes + b"%x")], "")
    pid = o.proposal_id
    fake_provider.script += [FIELDS, ProviderError("overloaded", retryable=True)]
    run_pending_jobs(app)
    p = app.db.get_proposal(pid)
    assert p.status == "failed" and "overloaded" in p.error
    assert len(cs_of(app, pid).extracted) == 1  # file 1 is saved

    fake_provider.calls.clear()
    fake_provider.script += [FIELDS, *agent_script()]  # one extraction reply, then the agent
    app.db.update_proposal(pid, status="working", error=None)
    app.db.enqueue_job("ingest_item", {}, pid)
    run_pending_jobs(app)
    assert app.db.get_proposal(pid).status == "ready"
    assert fake_provider.script == []  # file 1 was not extracted again
    assert [c["method"] for c in fake_provider.calls].count("chat") == 2
    assert len(fake_provider.calls) == 3  # file 2's extraction and two agent turns
    assert len(cs_of(app, pid).extracted) == 2


@pytest.mark.parametrize("exc,text", [
    (ProviderRefused("the model refused"), "the model refused"),
    (ProviderError("bad request"), "bad request"),
])
def test_provider_errors_fail_with_their_message(app, fake_provider, pdf_bytes, exc, text):
    fake_provider.script += [FIELDS, exc]
    pid = upload(app, pdf_bytes)
    run_pending_jobs(app)
    p = app.db.get_proposal(pid)
    assert p.status == "failed" and text in p.error


def test_missing_staged_file_fails_cleanly(app, fake_provider, pdf_bytes):
    pid = upload(app, pdf_bytes)
    for f in app.settings.staging_dir.iterdir():
        f.unlink()
    run_pending_jobs(app)
    p = app.db.get_proposal(pid)
    assert p.status == "failed" and "staged" in p.error


def test_internal_error_fails_job_and_runner_continues(app, fake_provider, pdf_bytes,
                                                        monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("oops")
        return real(*a, **k)

    import ocrwiki.jobs as jobs_mod

    real = jobs_mod.run_propose
    monkeypatch.setattr(jobs_mod, "run_propose", boom)
    fake_provider.script += [FIELDS]
    first = upload(app, pdf_bytes)
    second = accept_item(app, [], "Watered the herb bed").proposal_id
    fake_provider.script += [reply_text("Nothing to record")]
    assert run_pending_jobs(app) == 2
    p = app.db.get_proposal(first)
    assert p.status == "failed" and p.error.startswith("internal error: KeyError")
    assert app.db.get_proposal(second).status == "ready"


def test_note_job(app, fake_provider):
    fake_provider.script += [reply_text("Nothing to record")]
    pid = accept_item(app, [], "Watered the herb bed").proposal_id
    run_pending_jobs(app)
    p = app.db.get_proposal(pid)
    assert p.status == "ready" and p.chat == [{"role": "agent", "text": "Nothing to record"}]
    assert [c["method"] for c in fake_provider.calls] == ["chat"]
    assert app.db.usage_for_proposal(pid) == (1, 1)


def test_unknown_job_kind_fails(app):
    job = app.db.enqueue_job("frobnicate", {})
    run_pending_jobs(app)
    got = app.db.get_job(job.id)
    assert got.status == "failed" and "unknown job kind 'frobnicate'" in got.error


def test_job_result_does_not_reopen_a_closed_proposal(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, *agent_script()]
    pid = upload(app, pdf_bytes)
    app.db.update_proposal(pid, status="rejected")
    run_pending_jobs(app)
    assert app.db.get_proposal(pid).status == "rejected"


@pytest.mark.parametrize("rec,status,sha", [
    (Recovery(committed=True, sha="abc123", tag={"proposal_id": None}), "approved", "abc123"),
    (Recovery(committed=False, tag={"proposal_id": None}), "ready", None),
])
def test_startup_recovery(app, monkeypatch, rec, status, sha):
    pid = app.db.create_proposal("x", status="ready").id
    rec = dataclasses.replace(rec, tag={"proposal_id": pid})
    monkeypatch.setattr("ocrwiki.state.recover_interrupted_apply", lambda ctx: rec)
    job = app.db.enqueue_job("ingest_note", {}, pid)
    app.db.claim_next_job()
    app.startup_recovery()
    p = app.db.get_proposal(pid)
    assert (p.status, p.commit_sha) == (status, sha)
    assert app.db.get_job(job.id).status == "queued"


def test_startup_recovery_records_kept(app, monkeypatch):
    pid = app.db.create_proposal("x", status="ready").id
    rec = Recovery(committed=True, sha="abc", tag={"proposal_id": pid, "status": "kept"})
    monkeypatch.setattr("ocrwiki.state.recover_interrupted_apply", lambda ctx: rec)
    app.startup_recovery()
    assert app.db.get_proposal(pid).status == "kept"


def test_startup_recovery_without_marker_is_a_noop(app):
    pid = app.db.create_proposal("x", status="ready").id
    app.startup_recovery()  # garden repo has no marker (and no git)
    assert app.db.get_proposal(pid).status == "ready"


def test_requeued_job_reruns_idempotently(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, *agent_script()]
    pid = upload(app, pdf_bytes)
    run_pending_jobs(app)
    [job] = app.db.list_jobs()
    assert app.db.get_proposal(pid).status == "ready" and len(cs_of(app, pid).events) == 1
    # a crash after the work but as if the job had never been finished
    app.db._exec("UPDATE jobs SET status='running' WHERE id=?", (job.id,))
    app.startup_recovery()
    fake_provider.calls.clear()
    fake_provider.script += agent_script()
    run_pending_jobs(app)
    cs = cs_of(app, pid)
    assert len(cs.events) == 1 and len(cs.extracted) == 1
    assert [c["method"] for c in fake_provider.calls] == ["chat", "chat"]
    assert app.db.get_job(job.id).status == "done"


def test_result_and_job_status_are_written_together(app, fake_provider, pdf_bytes,
                                                     monkeypatch):
    fake_provider.script += [FIELDS, *agent_script()]
    pid = upload(app, pdf_bytes)

    def broken(job_id):
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(app.db, "finish_job", broken)
    run_pending_jobs(app)
    p = app.db.get_proposal(pid)
    assert p.status == "failed" and "disk I/O error" in p.error
    assert cs_of(app, pid).events == []  # the agent's result was rolled back
    assert len(cs_of(app, pid).extracted) == 1


def test_failure_is_recorded_all_or_nothing(app, fake_provider, pdf_bytes, monkeypatch):
    fake_provider.script += [ProviderRefused("no")]
    pid = upload(app, pdf_bytes)
    real = app.db.update_proposal

    def broken(proposal_id, **fields):
        if fields.get("status") == "failed":
            raise RuntimeError("disk I/O error")
        return real(proposal_id, **fields)

    monkeypatch.setattr(app.db, "update_proposal", broken)
    run_pending_jobs(app)
    [job] = app.db.list_jobs()
    assert job.status == "running" and job.error is None  # requeued at the next start
    assert app.db.get_proposal(pid).status == "working"


@pytest.mark.anyio
async def test_start_refuses_while_a_job_is_still_running(app):
    with app.job_lock:
        with pytest.raises(RuntimeError, match="still running"):
            JobRunner(app).start()


def test_about_survives_the_job_and_reaches_the_agent(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, *agent_script()]
    o = accept_item(app, [("r.pdf", pdf_bytes)], "", about="Kitchen bed")
    pid = o.proposal_id
    run_pending_jobs(app)
    assert app.db.get_proposal(pid).status == "ready"
    assert cs_of(app, pid).about == "Kitchen bed"
    chat = next(c for c in fake_provider.calls if c["method"] == "chat")
    assert "Kitchen bed" in chat["messages"][0].content[0].text


def test_item_with_two_files_and_note_runs_once(app, fake_provider, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes), ("b.pdf", pdf_bytes + b"%x")], "Igniter")
    fake_provider.script += [FIELDS, FIELDS, *agent_script()]
    assert run_pending_jobs(app) == 1
    p = app.db.get_proposal(o.proposal_id)
    cs = cs_of(app, o.proposal_id)
    assert p.status == "ready" and len(cs.extracted) == 2
    assert cs.events[0].sources == [*(r.ref for r in cs.raw), cs.notes[0].ref]


def test_agent_title_replaces_placeholder(app, fake_provider, pdf_bytes):
    fake_provider.script += [FIELDS, reply_tools(tool_use("finish", {
        "summary": "s", "title": "  Carrot seeds\nbought  "}))]
    pid = upload(app, pdf_bytes)
    run_pending_jobs(app)
    assert app.db.get_proposal(pid).title == "Carrot seeds bought"


@pytest.mark.parametrize("title", [None, "   "])
def test_blank_title_keeps_placeholder(app, fake_provider, pdf_bytes, title):
    finish = {"summary": "s"} if title is None else {"summary": "s", "title": title}
    fake_provider.script += [FIELDS, reply_tools(tool_use("finish", finish))]
    pid = upload(app, pdf_bytes)
    run_pending_jobs(app)
    assert app.db.get_proposal(pid).title == "receipt.pdf"


def test_unreadable_file_stops_before_the_agent(app, fake_provider, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes), ("bad.png", PNG)], "")
    fake_provider.script += [FIELDS]  # only the PDF's extraction; no agent turns
    run_pending_jobs(app)
    p = app.db.get_proposal(o.proposal_id)
    cs = cs_of(app, o.proposal_id)
    assert p.status == "failed" and p.error == "A file could not be read"
    assert [u.hash for u in cs.unreadable] == [sha(PNG)] and len(cs.extracted) == 1
    assert fake_provider.script == []  # no write-model call was made


def test_legacy_ingest_job_still_runs(app, fake_provider, pdf_bytes):
    pid = upload(app, pdf_bytes)
    fake_provider.script += [FIELDS, *agent_script()]
    assert run_pending_jobs(app) == 1
    # a job queued by the old version, with its old payload, on the same proposal
    app.db.update_proposal(pid, status="working")
    app.db.enqueue_job("ingest", {"hash": sha(pdf_bytes), "ext": "pdf"}, pid)
    fake_provider.script += agent_script()  # extraction is reused, not redone
    assert run_pending_jobs(app) == 1
    assert app.db.get_proposal(pid).status == "ready"
