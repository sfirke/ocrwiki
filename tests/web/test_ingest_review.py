"""Ingest and Review screens: upload → job → review → approve / keep / reject."""

from __future__ import annotations

import io
import json
import re
import subprocess

import pytest
from helpers import PNG

from ocrwiki.ai.provider import ModelUnavailable, reply_tools, tool_use
from ocrwiki.jobs import run_pending_jobs
from ocrwiki.proposals.changeset import Changeset

FIELDS = {"document": {"kind": "invoice", "summary": "Furnace tune-up invoice"}, "items": []}
EVENT_DATE = "2026-03-14"


def agent_script(summary="Furnace serviced", event_summary="Annual furnace tune-up"):
    """The agent proposes one new subject (Furnace) and one service event on it."""
    return [
        reply_tools(tool_use("propose_subject", {
            "type": "home.appliance", "name": "Furnace", "aliases": None, "parent": None,
            "fields_json": None})),
        reply_tools(tool_use("add_event", {
            "subject": "furnace", "kind": "home.service", "date": EVENT_DATE,
            "summary": event_summary, "category": "home.hvac",
            "fields_json": json.dumps({"cost": {"amount": "120.00", "currency": "USD"}}),
            "sources": None, "tags": None})),
        reply_tools(tool_use("finish", {"summary": summary})),
    ]


# -- helpers -------------------------------------------------------------------------
def csrf(client) -> dict[str, str]:
    from webutil import csrf_token

    return {"csrf_token": csrf_token(client)}


def hx(client) -> dict[str, str]:
    from webutil import csrf_token

    return {"HX-Request": "true", "X-CSRF-Token": csrf_token(client)}


def proposal_id_from(r) -> int:
    m = re.search(r'href="/review/(\d+)"', r.text)
    assert m, r.text
    return int(m.group(1))


def approve_button(page: str) -> str:
    m = re.search(r"<button[^>]*name=\"action\" value=\"approve\"[^>]*>", page)
    assert m, "no approve button"
    return m.group(0)


def git_log_count(root) -> int:
    out = subprocess.run(["git", "rev-list", "--count", "HEAD"], cwd=root,
                         capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


def state_of(client):
    return client.app.state.ocr


def cs_of(client, pid) -> Changeset:
    return Changeset.model_validate_json(state_of(client).db.get_proposal(pid).changeset_json)


# -- fixtures --------------------------------------------------------------------------
@pytest.fixture
def web(client_logged_in):
    """A signed-in client whose background job runner is stopped, so tests run jobs
    themselves with ``run_jobs``."""
    client_logged_in.portal.call(client_logged_in.app.state.runner.stop)
    return client_logged_in


@pytest.fixture
def run_jobs(web):
    return lambda: run_pending_jobs(state_of(web))


@pytest.fixture
def data_dir(settings):
    return settings.data_dir


def _upload(web, pdf_bytes, run_jobs, fake_provider, script) -> int:
    fake_provider.script += [FIELDS, *script]
    r = web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))],
                 data=csrf(web))
    assert r.status_code == 200, r.text
    pid = proposal_id_from(r)
    assert run_jobs() == 1
    assert state_of(web).db.get_proposal(pid).status == "ready"
    return pid


@pytest.fixture
def pending_proposal(web, pdf_bytes, run_jobs, fake_provider) -> int:
    """A ready proposal with one pending new subject (furnace) and one event."""
    return _upload(web, pdf_bytes, run_jobs, fake_provider, agent_script())


@pytest.fixture
def ready_proposal(web, pending_proposal) -> int:
    """``pending_proposal`` with its new subject accepted: approvable."""
    r = web.post(f"/review/{pending_proposal}/subject/furnace",
                 data={"decision": "accept", **csrf(web)}, follow_redirects=False)
    assert r.status_code == 303
    return pending_proposal


# -- ingest ---------------------------------------------------------------------------
def test_ingest_page_has_one_form(web):
    page = web.get("/ingest").text
    main = page[page.index("<main"):]  # the layout has its own logout form
    assert main.count("<form") == 1 and 'name="text"' in page and 'name="files"' in page
    assert "Batch label" not in page and "What happened" in page
    assert 'type="file"' in page and "multiple" in page and "required" not in page
    assert 'accept=".pdf,.jpg,.jpeg,.png,.heic,.webp,image/*"' in page
    assert "capture" not in page


def test_text_only_submission(web):
    r = web.post("/ingest", data={"text": "Cleaned the gutters", **csrf(web)})
    pid = proposal_id_from(r)
    assert state_of(web).db.get_proposal(pid).title == "Cleaned the gutters"


def test_files_and_text_submission(web, pdf_bytes):
    r = web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))],
                 data={"text": "Second visit", **csrf(web)})
    cs = cs_of(web, proposal_id_from(r))
    assert len(cs.raw) == 1 and len(cs.notes) == 1


def test_empty_submission(web):
    r = web.post("/ingest", data={"text": "", **csrf(web)}, headers=hx(web))
    assert "Add a file or write what happened" in r.text
    assert "Ingest:" not in r.text and "<td>Ingest</td>" not in r.text


def test_ingest_requires_login(client):
    r = client.get("/ingest", follow_redirects=False)
    assert r.status_code == 303


def test_upload_outcomes_rows(web, pdf_bytes):
    files = [
        ("files", ("inv.pdf", pdf_bytes, "application/pdf")),
        ("files", ("copy.pdf", pdf_bytes, "application/pdf")),
        ("files", ("doc.docx", b"PK\x03\x04 not a pdf", "application/octet-stream")),
    ]
    r = web.post("/ingest", files=files, data=csrf(web))
    assert r.status_code == 200
    # one submission is one item: a bad file rejects all of it
    assert "doc.docx: unsupported type" in r.text and "queued" not in r.text
    assert state_of(web).db.list_jobs() == []


def test_upload_over_limit_rejected_without_buffering(web, monkeypatch):
    import ocrwiki.ingest
    import ocrwiki.web.routes.ingest as ingest_routes

    monkeypatch.setattr(ingest_routes, "MAX_UPLOAD_BYTES", 10)
    monkeypatch.setattr(ocrwiki.ingest, "MAX_UPLOAD_BYTES", 10)
    read = []
    real = ingest_routes._read_capped

    async def spy(upload, limit):
        data = await real(upload, limit)
        read.append(len(data))
        return data

    monkeypatch.setattr(ingest_routes, "_read_capped", spy)
    big = b"%PDF-" + b"x" * 1000
    r = web.post("/ingest", files=[("files", ("big.pdf", big, "application/pdf"))],
                 data=csrf(web))
    assert r.status_code == 200
    assert "larger than 50 MB" in r.text
    assert read == [11]  # stopped one byte past the limit
    assert state_of(web).db.list_jobs() == []


def test_form_resets_itself_after_a_queued_submission(web):
    page = web.get("/ingest").text
    assert "data-clear-after-add" in page and '/static/ingest.js' in page
    js = web.get("/static/ingest.js")
    assert js.status_code == 200 and "outcome-queued" in js.text and "reset()" in js.text


def test_upload_too_many_files(web, monkeypatch, pdf_bytes):
    import ocrwiki.web.routes.ingest as ingest_routes

    monkeypatch.setattr(ingest_routes, "MAX_ITEM_FILES", 2)
    files = [("files", (f"f{i}.pdf", pdf_bytes, "application/pdf")) for i in range(3)]
    r = web.post("/ingest", files=files, data=csrf(web))
    assert r.status_code == 400
    assert "at most 2 files" in r.text
    # htmx swaps only 2xx answers, so an HTMX request gets the error with a 200
    r = web.post("/ingest", files=files, headers=hx(web))
    assert r.status_code == 200
    assert "at most 2 files" in r.text and "<html" not in r.text
    assert state_of(web).db.list_jobs() == []


def test_upload_total_size_cap(web, monkeypatch, pdf_bytes):
    import ocrwiki.web.routes.ingest as ingest_routes

    monkeypatch.setattr(ingest_routes, "MAX_ITEM_BYTES", len(pdf_bytes) + 10)
    files = [("files", ("a.pdf", pdf_bytes, "application/pdf")),
             ("files", ("b.pdf", pdf_bytes + b" ", "application/pdf"))]
    r = web.post("/ingest", files=files, headers=hx(web))
    assert r.status_code == 200 and "Upload at most" in r.text and "split the files" in r.text
    assert state_of(web).db.list_jobs() == []


def test_upload_too_many_parts_for_the_form_parser(web):
    files = [("files", (f"f{i}.pdf", b"x", "application/pdf")) for i in range(1001)]
    r = web.post("/ingest", files=files, headers=hx(web))
    assert r.status_code == 200
    assert "The submission could not be read" in r.text
    assert "add at most 20 files at a time and keep the text shorter" in r.text
    r = web.post("/ingest", files=files, data=csrf(web))
    assert r.status_code == 400 and "The submission could not be read" in r.text


def test_zero_byte_upload_row(web, pdf_bytes):
    files = [("files", ("empty.pdf", b"", "application/pdf")),
             ("files", ("inv.pdf", pdf_bytes, "application/pdf"))]
    r = web.post("/ingest", files=files, headers=hx(web))
    assert r.status_code == 200
    assert "empty.pdf: empty file" in r.text
    assert state_of(web).db.list_jobs() == []


def test_upload_needs_csrf(web, pdf_bytes):
    r = web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))])
    assert r.status_code == 403


def test_note_queues_job(web):
    r = web.post("/ingest/note", data={"text": "Changed the furnace filter", **csrf(web)})
    assert r.status_code == 200
    pid = proposal_id_from(r)
    [job] = state_of(web).db.list_jobs()
    assert job.kind == "ingest_item" and job.proposal_id == pid


def test_empty_note_rejected(web):
    r = web.post("/ingest/note", data={"text": "   ", **csrf(web)})
    assert r.status_code == 200 and "Add a file or write what happened" in r.text
    assert state_of(web).db.list_jobs() == []


# -- review list ----------------------------------------------------------------------
def test_review_list_polls_only_while_working(web, pdf_bytes, run_jobs, fake_provider):
    fake_provider.script += [FIELDS, *agent_script()]
    web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))],
             data=csrf(web))
    page = web.get("/review").text
    assert 'hx-trigger="every 2s"' in page and "inv.pdf" in page
    run_jobs()
    page = web.get("/review").text
    assert "every 2s" not in page and "inv.pdf" in page


def test_failed_proposal_shows_error_and_retry(web, pdf_bytes, run_jobs, fake_provider):
    fake_provider.script += [FIELDS, ModelUnavailable("m-old")]
    r = web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))],
                 data=csrf(web))
    pid = proposal_id_from(r)
    run_jobs()
    page = web.get("/review").text
    assert "set WRITE_MODEL to a current model" in page
    assert f'action="/review/{pid}/retry"' in page
    r = web.post(f"/review/{pid}/retry", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303
    p = state_of(web).db.get_proposal(pid)
    assert p.status == "working" and p.error is None
    assert [j.status for j in state_of(web).db.list_jobs()] == ["failed", "queued"]
    fake_provider.script += agent_script()  # extraction is kept; only the agent reruns
    run_jobs()
    assert state_of(web).db.get_proposal(pid).status == "ready"


def test_requeue_uses_ingest_item(web, pdf_bytes, run_jobs, fake_provider):
    fake_provider.script += [FIELDS, ModelUnavailable("m-old")]
    r = web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))],
                 data=csrf(web))
    pid = proposal_id_from(r)
    run_jobs()
    web.post(f"/review/{pid}/retry", data=csrf(web), follow_redirects=False)
    assert [j.kind for j in state_of(web).db.list_jobs()] == ["ingest_item", "ingest_item"]


def test_retry_only_failed(web, pending_proposal):
    r = web.post(f"/review/{pending_proposal}/retry", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/review/{pending_proposal}"
    r = web.post(f"/review/{pending_proposal}/retry", headers=hx(web))
    assert r.status_code == 409 and r.headers["HX-Refresh"] == "true"
    assert [j.status for j in state_of(web).db.list_jobs()] == ["done"]


# -- review + approve -----------------------------------------------------------------
def test_upload_then_review_then_approve(web, pdf_bytes, run_jobs, fake_provider, data_dir):
    r = web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))],
                 data=csrf(web))
    fake_provider.script += [FIELDS, *agent_script()]
    pid = proposal_id_from(r)
    run_jobs()
    page = web.get(f"/review/{pid}").text
    assert "New subjects" in page and "disabled" in approve_button(page)
    assert "Furnace tune-up invoice" in page  # extracted summary
    assert 'value="Annual furnace tune-up"' in page and 'value="120.00"' in page
    assert f'value="{EVENT_DATE}"' in page
    assert "wiki/furnace.md" in page  # page diff
    r = web.post(f"/review/{pid}/subject/furnace", data={"decision": "accept", **csrf(web)},
                 follow_redirects=False)
    assert r.status_code == 303
    page = web.get(f"/review/{pid}").text
    assert "disabled" not in approve_button(page)
    before = git_log_count(data_dir)
    r = web.post(f"/review/{pid}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303
    assert git_log_count(data_dir) == before + 1
    p = state_of(web).db.get_proposal(pid)
    assert p.status == "approved" and p.commit_sha
    assert r.headers["location"] == f"/subjects/furnace?approved={p.commit_sha[:7]}"
    log = subprocess.run(["git", "log", "-1", "--format=%an <%ae>%n%s"], cwd=data_dir,
                         capture_output=True, text=True, check=True).stdout
    assert log.splitlines() == ["admin <admin@ocrwiki.local>", "Ingest: inv.pdf"]
    assert (data_dir / "wiki" / "furnace.md").exists()
    # approved: no more edits (a plain post goes back to the proposal; HTMX gets 409)
    r = web.post(f"/review/{pid}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/review/{pid}"
    assert git_log_count(data_dir) == before + 1
    eid = cs_of(web, pid).events[0].id
    r = web.post(f"/review/{pid}/event/{eid}", data={"summary": "x"}, headers=hx(web))
    assert r.status_code == 409


def test_approve_with_pending_subject_rerenders_errors(web, pending_proposal, data_dir):
    before = git_log_count(data_dir)
    r = web.post(f"/review/{pending_proposal}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 409
    assert "needs a decision" in r.text
    assert git_log_count(data_dir) == before
    assert state_of(web).db.get_proposal(pending_proposal).status == "ready"


def test_approve_dirty_repo_message(web, ready_proposal, data_dir):
    (data_dir / "stray.txt").write_text("hand edit")
    r = web.post(f"/review/{ready_proposal}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 409
    assert "The data folder has changes made outside the app" in r.text
    assert state_of(web).db.get_proposal(ready_proposal).status == "ready"


def test_approve_missing_staged_file_message(web, ready_proposal, settings):
    for f in settings.staging_dir.iterdir():
        f.unlink()
    r = web.post(f"/review/{ready_proposal}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 409
    assert "staged file" in r.text and "is missing" in r.text


def test_approve_flash_shows_on_review_list(web):
    page = web.get("/review?approved=abc1234").text
    assert "Approved as abc1234" in page
    page = web.get("/review?approved=<script>").text
    assert "Approved as" not in page and "<script>" not in page.split("<main>")[1]


# -- subject decisions ----------------------------------------------------------------
def test_rename_subject(web, pending_proposal):
    r = web.post(f"/review/{pending_proposal}/subject/furnace",
                 data={"decision": "rename", "name": "Basement furnace"}, headers=hx(web))
    assert r.status_code == 200
    assert 'hx-swap-oob="true"' in r.text
    cs = cs_of(web, pending_proposal)
    [ns] = cs.new_subjects
    assert ns.subject.id == "basement-furnace" and ns.decision == "accept"
    assert cs.events[0].subject == "basement-furnace"
    assert [pe.path for pe in cs.page_edits] == ["wiki/basement-furnace.md"]
    assert "disabled" not in approve_button(r.text)


def test_rename_empty_name_is_an_error(web, pending_proposal):
    r = web.post(f"/review/{pending_proposal}/subject/furnace",
                 data={"decision": "rename", "name": "  "}, headers=hx(web))
    assert r.status_code == 200 and "Enter a name" in r.text
    assert cs_of(web, pending_proposal).new_subjects[0].decision == "pending"


def test_match_subject_to_existing(web, pending_proposal, data_dir):
    from ocrwiki.core.model import Subject
    from ocrwiki.core.registry import Registry

    state = state_of(web)
    reg = Registry([Subject(id="old-furnace", type="home.appliance", name="Old furnace")])
    (data_dir / "subjects").mkdir(exist_ok=True)
    (data_dir / "subjects" / "subjects.yaml").write_text(reg.dump())
    (data_dir / "wiki").mkdir(exist_ok=True)
    (data_dir / "wiki" / "old-furnace.md").write_text(
        state.ctx.packs.render_template("home.appliance", reg.get("old-furnace")))
    state.ctx.repo.commit_all("Add old furnace", "admin <admin@ocrwiki.local>")
    page = web.get(f"/review/{pending_proposal}").text
    assert '<option value="old-furnace">' in page
    r = web.post(f"/review/{pending_proposal}/subject/furnace",
                 data={"decision": "match", "match_to": "old-furnace", **csrf(web)},
                 follow_redirects=False)
    assert r.status_code == 303
    [ns] = cs_of(web, pending_proposal).new_subjects
    assert ns.decision == "match" and ns.match_to == "old-furnace"
    page = web.get(f"/review/{pending_proposal}").text
    assert "disabled" not in approve_button(page)
    before = git_log_count(data_dir)
    r = web.post(f"/review/{pending_proposal}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303, r.text
    assert git_log_count(data_dir) == before + 1
    assert r.headers["location"].startswith("/subjects/old-furnace?approved=")
    assert not (data_dir / "wiki" / "furnace.md").exists()


def test_match_to_unknown_subject_is_an_error(web, pending_proposal):
    r = web.post(f"/review/{pending_proposal}/subject/furnace",
                 data={"decision": "match", "match_to": "nope"}, headers=hx(web))
    assert r.status_code == 200 and "Pick an existing subject" in r.text
    assert cs_of(web, pending_proposal).new_subjects[0].decision == "pending"


# -- inline event edits ---------------------------------------------------------------
def test_inline_amount_edit_revalidates(web, ready_proposal):
    eid = cs_of(web, ready_proposal).events[0].id
    before = state_of(web).db.get_proposal(ready_proposal).changeset_json
    r = web.post(f"/review/{ready_proposal}/event/{eid}", data={"amount": "abc"},
                 headers=hx(web))
    assert r.status_code == 200
    assert "Enter an amount like 12.50" in r.text and 'value="abc"' in r.text
    assert "disabled" in approve_button(r.text)
    assert state_of(web).db.get_proposal(ready_proposal).changeset_json == before
    r = web.post(f"/review/{ready_proposal}/event/{eid}",
                 data={"amount": "99.5", "date": "2026-03-15", "summary": "Tune-up",
                       "category": "home.hvac"}, headers=hx(web))
    assert r.status_code == 200 and r.text.lstrip().startswith("<tr")
    assert 'value="99.50"' in r.text and 'id="page-changes" hx-swap-oob="true"' in r.text
    assert "disabled" not in approve_button(r.text)
    [e] = cs_of(web, ready_proposal).events
    assert e.fields["cost"] == {"amount": "99.50", "currency": "USD"}
    assert str(e.date) == "2026-03-15" and e.summary == "Tune-up"


def test_inline_bad_date_and_category(web, ready_proposal):
    eid = cs_of(web, ready_proposal).events[0].id
    r = web.post(f"/review/{ready_proposal}/event/{eid}",
                 data={"date": "14/03/2026", "category": "nope.cat"}, headers=hx(web))
    assert "Enter a date as YYYY-MM-DD" in r.text and "Pick a category" in r.text
    assert str(cs_of(web, ready_proposal).events[0].date) == EVENT_DATE


def test_remove_event(web, ready_proposal):
    eid = cs_of(web, ready_proposal).events[0].id
    r = web.post(f"/review/{ready_proposal}/event/{eid}/remove", headers=hx(web))
    assert r.status_code == 200 and 'id="proposal-status"' in r.text
    assert r.text.lstrip().startswith('<section id="events">') and "No events." in r.text
    assert cs_of(web, ready_proposal).events == []
    r = web.post(f"/review/{ready_proposal}/event/{eid}/remove", headers=hx(web))
    assert r.status_code == 404


def test_second_copy_adds_source_to_existing_event(web, ready_proposal, pdf_bytes, run_jobs,
                                                   fake_provider, data_dir):
    page = web.get(f"/review/{ready_proposal}").text
    assert "Existing event" not in page  # a new event carries no label
    r = web.post(f"/review/{ready_proposal}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303
    first = cs_of(web, ready_proposal)
    eid, first_ref = first.events[0].id, first.events[0].sources[0]

    photo = pdf_bytes + b"\n% another copy of the same invoice\n"  # a different hash
    pid = _upload(web, photo, run_jobs, fake_provider, [
        reply_tools(tool_use("propose_event_source", {"id": eid})),
        reply_tools(tool_use("finish", {"summary": "Another copy of the furnace invoice"})),
    ])
    page = web.get(f"/review/{pid}").text
    assert "Existing event: adds this document as a source" in page
    assert "disabled" not in approve_button(page)
    r = web.post(f"/review/{pid}/event/{eid}", data={"summary": "Furnace tune-up"},
                 headers=hx(web))
    assert r.status_code == 200 and "Existing event: changed" in r.text
    r = web.post(f"/review/{pid}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303
    ev_file = next((data_dir / "ledger" / "events").glob(f"{eid}*"))
    text = ev_file.read_text()
    assert first_ref in text and cs_of(web, pid).raw[0].hash in text


# -- page edits -----------------------------------------------------------------------
def test_page_edit_and_diff(web, ready_proposal):
    page = web.get(f"/review/{ready_proposal}").text
    assert 'class="add"' in page and "Edit text" in page
    assert "&lt;!-- ledger:start --&gt;" in page  # regenerated section shown in diff
    content = cs_of(web, ready_proposal).page_edits[0].content
    new = content.replace("# Furnace", "# Furnace\r\n\r\nGas furnace in the basement.")
    r = web.post(f"/review/{ready_proposal}/page",
                 data={"path": "wiki/furnace.md", "content": new}, headers=hx(web))
    assert r.status_code == 200
    assert "+Gas furnace in the basement." in r.text
    assert 'hx-swap-oob="true"' in r.text
    saved = cs_of(web, ready_proposal).page_edits[0].content
    assert "Gas furnace in the basement." in saved and "\r" not in saved


def test_page_edit_unknown_path(web, ready_proposal):
    r = web.post(f"/review/{ready_proposal}/page",
                 data={"path": "wiki/other.md", "content": "x"}, headers=hx(web))
    assert r.status_code == 404


def test_page_edit_breaking_section_flags_error(web, ready_proposal):
    r = web.post(f"/review/{ready_proposal}/page",
                 data={"path": "wiki/furnace.md", "content": "# Furnace\n"}, headers=hx(web))
    assert r.status_code == 200
    assert "ledger section markers" in r.text
    assert "disabled" in approve_button(r.text)
    p = state_of(web).db.get_proposal(ready_proposal)
    assert any(e["code"] == "section_edited" for e in p.check_errors)


# -- reject / keep --------------------------------------------------------------------
def test_reject_removes_staged_file(web, ready_proposal, settings, data_dir):
    staged = list(settings.staging_dir.iterdir())
    assert len(staged) == 1
    before = git_log_count(data_dir)
    r = web.post(f"/review/{ready_proposal}/reject", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/review"
    assert not staged[0].exists()
    assert state_of(web).db.get_proposal(ready_proposal).status == "rejected"
    assert git_log_count(data_dir) == before


def test_reject_deletes_staged_files_under_the_accept_lock(
        web, ready_proposal, settings, monkeypatch):
    import ocrwiki.web.routes.review as review_routes

    held = []

    class SpyLock:
        def __enter__(self):
            held.append(len(list(settings.staging_dir.iterdir())))

        def __exit__(self, *exc):
            held.append("released")

    monkeypatch.setattr(review_routes, "_accept_lock", SpyLock())
    web.post(f"/review/{ready_proposal}/reject", data=csrf(web), follow_redirects=False)
    assert held == [1, "released"]  # the staged file was still there when the lock was taken
    assert list(settings.staging_dir.iterdir()) == []


def test_keep_document_only(web, pending_proposal, data_dir):
    before = git_log_count(data_dir)
    r = web.post(f"/review/{pending_proposal}/keep", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303
    p = state_of(web).db.get_proposal(pending_proposal)
    assert p.status == "kept" and p.commit_sha
    assert r.headers["location"] == f"/review?kept={p.commit_sha[:7]}"
    assert git_log_count(data_dir) == before + 1
    assert list((data_dir / "raw").glob("*.pdf"))
    assert not (data_dir / "wiki" / "furnace.md").exists()


def test_actions_need_csrf(web, ready_proposal):
    r = web.post(f"/review/{ready_proposal}/reject", follow_redirects=False)
    assert r.status_code == 403


def test_unknown_proposal_404(web):
    assert web.get("/review/999").status_code == 404


# -- escaping -------------------------------------------------------------------------
@pytest.fixture
def proposal_with_script_summary(web, pdf_bytes, run_jobs, fake_provider) -> int:
    return _upload(web, pdf_bytes, run_jobs, fake_provider,
                   agent_script(summary="<script>alert(1)</script>",
                                event_summary="<script>alert(2)</script>"))


def test_review_escapes_model_text(web, proposal_with_script_summary):
    page = web.get(f"/review/{proposal_with_script_summary}").text
    assert "<script>alert" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert 'value="&lt;script&gt;alert(2)&lt;/script&gt;"' in page  # the event row


def test_source_preview(web, ready_proposal):
    p = state_of(web).db.get_proposal(ready_proposal)
    h = p.source_ref.removeprefix("sha256:")
    page = web.get(f"/review/{ready_proposal}").text
    assert f'href="/files/staged/{h}"' in page


def test_image_preview(web, run_jobs, fake_provider):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(buf, "PNG")
    r = web.post("/ingest", files=[("files", ("r.png", buf.getvalue(), "image/png"))],
                 data=csrf(web))
    pid = proposal_id_from(r)
    h = state_of(web).db.get_proposal(pid).source_ref.removeprefix("sha256:")
    page = web.get(f"/review/{pid}").text
    assert f'<img src="/files/staged/{h}"' in page


# -- fix round 1 ----------------------------------------------------------------------
def test_actions_while_working(web, pdf_bytes, fake_provider, data_dir):
    r = web.post("/ingest", files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))],
                 data=csrf(web))
    pid = proposal_id_from(r)  # no job has run: still working
    before = git_log_count(data_dir)
    for action in ("approve", "keep", "reject"):
        r = web.post(f"/review/{pid}/{action}", data=csrf(web), follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == f"/review/{pid}"
        r = web.post(f"/review/{pid}/{action}", headers=hx(web))
        assert r.status_code == 409
    r = web.post(f"/review/{pid}/page", data={"path": "wiki/x.md", "content": "x"},
                 headers=hx(web))
    assert r.status_code == 409
    assert state_of(web).db.get_proposal(pid).status == "working"
    assert git_log_count(data_dir) == before


def test_invalid_event_edit_without_htmx(web, ready_proposal):
    eid = cs_of(web, ready_proposal).events[0].id
    before = state_of(web).db.get_proposal(ready_proposal).changeset_json
    r = web.post(f"/review/{ready_proposal}/event/{eid}",
                 data={"amount": "abc", **csrf(web)}, follow_redirects=False)
    assert r.status_code == 400
    assert "Enter an amount like 12.50" in r.text and 'value="abc"' in r.text
    assert "disabled" in approve_button(r.text)
    assert state_of(web).db.get_proposal(ready_proposal).changeset_json == before


def test_event_summary_is_one_capped_line(web, ready_proposal):
    eid = cs_of(web, ready_proposal).events[0].id
    r = web.post(f"/review/{ready_proposal}/event/{eid}",
                 data={"summary": "Tune-up\r\n  and   filter " + "x" * 600}, headers=hx(web))
    assert r.status_code == 200
    summary = cs_of(web, ready_proposal).events[0].summary
    assert summary.startswith("Tune-up and filter x") and len(summary) == 500


def test_edit_text_follows_a_moved_page(web, pdf_bytes, run_jobs, fake_provider, data_dir):
    """A new child of a new subject that is matched elsewhere moves with it; its page
    stays editable under the stored path."""
    from ocrwiki.core.model import Subject
    from ocrwiki.core.registry import Registry

    state = state_of(web)
    reg = Registry([Subject(id="old-furnace", type="home.appliance", name="Old furnace")])
    (data_dir / "subjects").mkdir(exist_ok=True)
    (data_dir / "subjects" / "subjects.yaml").write_text(reg.dump())
    (data_dir / "wiki").mkdir(exist_ok=True)
    (data_dir / "wiki" / "old-furnace.md").write_text(
        state.ctx.packs.render_template("home.appliance", reg.get("old-furnace")))
    state.ctx.repo.commit_all("Add old furnace", "admin <admin@ocrwiki.local>")
    script = [
        reply_tools(tool_use("propose_subject", {
            "type": "home.appliance", "name": "Furnace", "aliases": None, "parent": None,
            "fields_json": None})),
        reply_tools(tool_use("propose_subject", {
            "type": "home.appliance", "name": "Blower", "aliases": None,
            "parent": "furnace", "fields_json": None})),
        reply_tools(tool_use("finish", {"summary": "two subjects"})),
    ]
    pid = _upload(web, pdf_bytes, run_jobs, fake_provider, script)
    assert {pe.path for pe in cs_of(web, pid).page_edits} == {
        "wiki/furnace.md", "wiki/furnace/blower.md"}
    web.post(f"/review/{pid}/subject/furnace",
             data={"decision": "match", "match_to": "old-furnace", **csrf(web)})
    page = web.get(f"/review/{pid}").text
    assert "wiki/old-furnace/blower.md" in page
    assert 'name="path" value="wiki/furnace/blower.md"' in page
    content = next(pe.content for pe in cs_of(web, pid).page_edits
                   if pe.path == "wiki/furnace/blower.md")
    r = web.post(f"/review/{pid}/page",
                 data={"path": "wiki/furnace/blower.md",
                       "content": content.replace("# Blower", "# Blower\n\nVariable speed.")},
                 headers=hx(web))
    assert r.status_code == 200 and "+Variable speed." in r.text


@pytest.mark.parametrize("amount,ok", [("999999999999.99", True), ("9999999999999", False)])
def test_inline_amount_is_capped_at_twelve_digits(web, ready_proposal, amount, ok):
    eid = cs_of(web, ready_proposal).events[0].id
    r = web.post(f"/review/{ready_proposal}/event/{eid}", data={"amount": amount},
                 headers=hx(web))
    assert r.status_code == 200
    assert ("Enter an amount like 12.50" in r.text) is not ok


# -- stale page edits ------------------------------------------------------------------
def _two_notes_editing_one_page(web, run_jobs, fake_provider, data_dir) -> tuple[int, int, str]:
    """Two ready proposals (from notes) that both edit the committed wiki/old-furnace.md."""
    from ocrwiki.core.model import Subject
    from ocrwiki.core.registry import Registry

    state = state_of(web)
    reg = Registry([Subject(id="old-furnace", type="home.appliance", name="Old furnace")])
    (data_dir / "subjects").mkdir(exist_ok=True)
    (data_dir / "subjects" / "subjects.yaml").write_text(reg.dump())
    (data_dir / "wiki").mkdir(exist_ok=True)
    page = state.ctx.packs.render_template("home.appliance", reg.get("old-furnace"))
    (data_dir / "wiki" / "old-furnace.md").write_text(page)
    state.ctx.repo.commit_all("Add old furnace", "admin <admin@ocrwiki.local>")
    pids = []
    for line in ("Filter changed in March.", "Thermostat replaced."):
        fake_provider.script += [
            reply_tools(tool_use("propose_page_edit", {
                "path": "wiki/old-furnace.md",
                "content": page.replace("# Old furnace", f"# Old furnace\n\n{line}")})),
            reply_tools(tool_use("finish", {"summary": line})),
        ]
        r = web.post("/ingest/note", data={"text": line, **csrf(web)})
        pids.append(proposal_id_from(r))
        assert run_jobs() == 1
    for pid in pids:
        assert state.db.get_proposal(pid).status == "ready", state.db.get_proposal(pid).error
    return pids[0], pids[1], page


def test_saving_a_stale_page_edit_rebases_it(web, run_jobs, fake_provider, data_dir):
    first, second, _ = _two_notes_editing_one_page(web, run_jobs, fake_provider, data_dir)
    r = web.post(f"/review/{first}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303, r.text
    page = web.get(f"/review/{second}").text
    assert "has changed since it was read" in page
    assert "disabled" in approve_button(page)
    assert f'action="/review/{second}/rerun"' in page

    current = (data_dir / "wiki" / "old-furnace.md").read_text()
    assert "Filter changed in March." in current
    merged = current.replace("Filter changed in March.",
                             "Filter changed in March.\n\nThermostat replaced.")
    r = web.post(f"/review/{second}/page",
                 data={"path": "wiki/old-furnace.md", "content": merged}, headers=hx(web))
    assert r.status_code == 200
    assert "has changed since it was read" not in r.text
    assert "disabled" not in approve_button(r.text)
    r = web.post(f"/review/{second}/approve", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303, r.text
    final = (data_dir / "wiki" / "old-furnace.md").read_text()
    assert "Filter changed in March." in final and "Thermostat replaced." in final


def test_rerun_a_stale_proposal(web, run_jobs, fake_provider, data_dir):
    first, second, _ = _two_notes_editing_one_page(web, run_jobs, fake_provider, data_dir)
    # nothing stale yet: re-run is not offered
    r = web.post(f"/review/{second}/rerun", data=csrf(web), follow_redirects=False)
    assert r.status_code == 409
    assert state_of(web).db.get_proposal(second).status == "ready"
    web.post(f"/review/{first}/approve", data=csrf(web), follow_redirects=False)
    r = web.post(f"/review/{second}/rerun", data=csrf(web), follow_redirects=False)
    assert r.status_code == 303
    p = state_of(web).db.get_proposal(second)
    assert p.status == "working" and p.error is None
    jobs = [j for j in state_of(web).db.list_jobs() if j.proposal_id == second]
    assert [j.status for j in jobs] == ["done", "queued"]
    assert jobs[-1].kind == "ingest_item"
    fake_provider.script += [reply_tools(tool_use("finish", {"summary": "nothing to add"}))]
    assert run_jobs() == 1
    p = state_of(web).db.get_proposal(second)
    assert p.status == "ready" and cs_of(web, second).page_edits == []


def test_heic_source_is_a_link_not_an_img(web, pending_proposal):
    # browsers other than Safari can't show HEIC, so the review page links to it
    cs = cs_of(web, pending_proposal)
    cs.raw[0].ext = "heic"
    state_of(web).db.update_proposal(pending_proposal, changeset_json=cs.model_dump_json())
    page = web.get(f"/review/{pending_proposal}").text
    raw = f"/files/staged/{cs.raw[0].hash}"
    assert f'<img src="{raw}"' not in page
    assert f'<a href="{raw}">Open inv.pdf</a>' in page


def test_ingest_forms_offer_about_with_subject_names(web, ready_proposal):
    page = web.get("/ingest").text
    assert page.count('name="about"') == 1 and 'list="subject-names"' in page
    assert '<datalist id="subject-names">' in page and 'value="Furnace"' not in page
    r = web.post(f"/review/{ready_proposal}/approve", data=csrf(web))
    assert r.status_code == 200
    assert 'value="Furnace"' in web.get("/ingest").text


def test_upload_and_note_store_about_and_review_shows_it(web, pdf_bytes):
    r = web.post("/ingest", data={"about": "Home", **csrf(web)},
                 files=[("files", ("inv.pdf", pdf_bytes, "application/pdf"))])
    pid = proposal_id_from(r)
    cs = Changeset.model_validate_json(state_of(web).db.get_proposal(pid).changeset_json)
    assert cs.about == "Home"
    assert "For: Home" in web.get(f"/review/{pid}").text.replace("<strong>", "").replace(
        "</strong>", "")
    r = web.post("/ingest/note", data={"text": "Fixed the gate", "about": "Home", **csrf(web)})
    cs = Changeset.model_validate_json(
        state_of(web).db.get_proposal(proposal_id_from(r)).changeset_json)
    assert cs.about == "Home"


# -- items: every file and the unreadable-file decision ---------------------------------
def _submit(web, files, text=""):
    r = web.post("/ingest", files=[("files", (n, d, m)) for n, d, m in files],
                 data={"text": text, **csrf(web)})
    assert r.status_code == 200, r.text
    return proposal_id_from(r)


@pytest.fixture
def unreadable_item(web, pdf_bytes, run_jobs, fake_provider) -> int:
    """inv.pdf (readable) and bad.png (not) with a note: failed, waiting for a decision."""
    fake_provider.script += [FIELDS]
    pid = _submit(web, [("inv.pdf", pdf_bytes, "application/pdf"),
                        ("bad.png", PNG, "image/png")], "Spring visit")
    assert run_jobs() == 1
    assert state_of(web).db.get_proposal(pid).status == "failed"
    return pid


def _queued(web):
    return [j for j in state_of(web).db.list_jobs() if j.status == "queued"]


def test_review_lists_every_file_and_the_note(web, pdf_bytes, run_jobs, fake_provider):
    other = pdf_bytes + b"\n% second\n"
    fake_provider.script += [FIELDS, FIELDS, *agent_script()]
    pid = _submit(web, [("a.pdf", pdf_bytes, "application/pdf"),
                        ("b.pdf", other, "application/pdf")], "Both came with the quote")
    assert run_jobs() == 1
    page = web.get(f"/review/{pid}").text
    cs = cs_of(web, pid)
    assert len(cs.raw) == 2
    for r in cs.raw:
        assert f'href="/files/staged/{r.hash}"' in page
    assert "a.pdf" in page and "b.pdf" in page
    assert "Your note" in page and "Both came with the quote" in page


def test_unreadable_file_offers_proceed(web, unreadable_item):
    page = web.get(f"/review/{unreadable_item}").text
    assert "bad.png could not be read" in page
    assert f'action="/review/{unreadable_item}/proceed"' in page
    assert "Proceed without it" in page
    assert f'action="/review/{unreadable_item}/retry"' in page  # unreadable files are re-read
    assert "Add to what happened" in page
    assert "A file could not be read" not in page  # the generic marker is not repeated
    # the reason is a plain sentence, not the image library's error
    assert "bad.png could not be read. It isn&#39;t an image this app can open." in page
    assert "BytesIO" not in page and "could not read image" not in page


def test_unreadable_panel_shows_a_different_error(web, unreadable_item):
    state_of(web).db.update_proposal(unreadable_item, error="The model is overloaded; retry")
    page = web.get(f"/review/{unreadable_item}").text
    assert "bad.png could not be read" in page
    assert "The model is overloaded; retry" in page
    assert f'action="/review/{unreadable_item}/retry"' in page


def test_proceed_drops_the_file_appends_text_and_requeues(
        web, unreadable_item, run_jobs, fake_provider):
    cs = cs_of(web, unreadable_item)
    bad = next(r for r in cs.raw if r.name == "bad.png")
    staged = state_of(web).settings.staging_dir / bad.staged_name
    assert staged.exists()
    r = web.post(f"/review/{unreadable_item}/proceed",
                 data={"text": "It was the parts list", **csrf(web)}, follow_redirects=False)
    assert r.status_code == 303
    cs = cs_of(web, unreadable_item)
    assert [x.name for x in cs.raw] == ["inv.pdf"]
    assert cs.unreadable == []
    assert not staged.exists()
    assert cs.notes[0].text == "Spring visit\n\nIt was the parts list"
    p = state_of(web).db.get_proposal(unreadable_item)
    assert p.status == "working" and p.error is None
    assert [(j.kind, j.payload, j.proposal_id) for j in _queued(web)] == [
        ("ingest_item", {}, unreadable_item)]
    fake_provider.script += agent_script()
    assert run_jobs() == 1
    assert state_of(web).db.get_proposal(unreadable_item).status == "ready"


def test_proceed_with_nothing_left_is_refused(web, run_jobs):
    pid = _submit(web, [("bad.png", PNG, "image/png")])
    assert run_jobs() == 1
    assert state_of(web).db.get_proposal(pid).status == "failed"
    r = web.post(f"/review/{pid}/proceed", data={"text": "  ", **csrf(web)})
    assert r.status_code == 409
    assert "Write what happened first" in r.text
    assert state_of(web).db.get_proposal(pid).status == "failed"
    assert cs_of(web, pid).raw
    r = web.post(f"/review/{pid}/proceed",
                 data={"text": "Receipt for 2 bags of mulch", **csrf(web)},
                 follow_redirects=False)
    assert r.status_code == 303
    p = state_of(web).db.get_proposal(pid)
    cs = cs_of(web, pid)
    assert cs.raw == [] and cs.notes[0].text == "Receipt for 2 bags of mulch"
    assert p.source_ref == cs.notes[0].ref


def test_proceed_text_over_the_cap_is_refused(web, unreadable_item, monkeypatch):
    import ocrwiki.ingest as ingest_mod

    monkeypatch.setattr(ingest_mod, "MAX_UPLOAD_BYTES", 20)
    r = web.post(f"/review/{unreadable_item}/proceed",
                 data={"text": "z" * 30, **csrf(web)})
    assert r.status_code == 409 and "What happened is longer than 50 MB" in r.text
    assert state_of(web).db.get_proposal(unreadable_item).status == "failed"
    assert cs_of(web, unreadable_item).notes[0].text == "Spring visit"


def test_proceed_twice(web, unreadable_item):
    first = web.post(f"/review/{unreadable_item}/proceed",
                     data={"text": "", **csrf(web)}, follow_redirects=False)
    assert first.status_code == 303
    second = web.post(f"/review/{unreadable_item}/proceed",
                      data={"text": "", **csrf(web)}, follow_redirects=False)
    assert second.status_code == 303  # a plain post goes back to the proposal
    assert len(_queued(web)) == 1
    assert cs_of(web, unreadable_item).notes[0].text == "Spring visit"


def test_retry_with_nothing_to_file_says_so(web, pdf_bytes):
    pid = _submit(web, [("inv.pdf", pdf_bytes, "application/pdf")])
    state_of(web).db.update_proposal(pid, status="failed", changeset_json="{}")
    r = web.post(f"/review/{pid}/retry", data=csrf(web))
    assert r.status_code == 409
    assert "Nothing to file" in r.text
