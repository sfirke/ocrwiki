import threading

import pytest

from ocrwiki.appdb import AppDB


@pytest.fixture
def db(tmp_path):
    d = AppDB(tmp_path / "state" / "app.db")
    d.migrate()
    yield d
    d.close()


def test_migrate_is_idempotent_and_versioned(db):
    db.migrate()
    assert db._conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert db._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_claim_next_job_is_exclusive(db):
    db.enqueue_job("extract", {"a": 1})
    first = db.claim_next_job()
    assert first is not None and first.status == "running" and first.payload == {"a": 1}
    assert db.claim_next_job() is None


def test_claim_next_job_exclusive_across_threads(db):
    for i in range(20):
        db.enqueue_job("k", {"i": i})
    claimed, lock = [], threading.Lock()

    def work():
        while (job := db.claim_next_job()) is not None:
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == sorted(set(claimed)) and len(claimed) == 20


def test_requeue_running(db):
    db.enqueue_job("k", {})
    db.enqueue_job("k", {})
    db.claim_next_job()
    assert db.requeue_running() == 1
    assert [j.status for j in db.list_jobs()] == ["queued", "queued"]
    assert len(db.list_jobs("queued")) == 2


def test_finish_and_fail_job(db):
    a = db.enqueue_job("k", {})
    b = db.enqueue_job("k", {})
    db.finish_job(a.id)
    db.fail_job(b.id, "boom")
    assert db.get_job(a.id).status == "done"
    failed = db.get_job(b.id)
    assert failed.status == "failed" and failed.error == "boom"


def test_proposal_roundtrip_and_update(db):
    batch = db.create_batch("b")
    p = db.create_proposal("T", "src", batch_id=batch, changeset_json='{"x": 1}')
    assert p.status == "working" and p.chat == [] and p.agent_messages == []
    assert p.changeset_json == '{"x": 1}'
    updated = db.update_proposal(
        p.id, status="ready", chat=[{"role": "user", "content": "hi"}], check_errors=["e"]
    )
    assert updated.status == "ready" and updated.chat[0]["content"] == "hi"
    assert updated.check_errors == ["e"]
    assert [x.id for x in db.list_proposals(status="ready", batch_id=batch)] == [p.id]
    assert db.list_proposals(status="failed") == []


def test_update_proposal_rejects_unknown_fields(db):
    p = db.create_proposal("T")
    with pytest.raises(ValueError):
        db.update_proposal(p.id, **{"status='x' --": 1})
    with pytest.raises(ValueError):
        db.update_proposal(p.id, id=5)


def test_usage_by_month(db):
    for _ in range(2):
        db.record_usage(
            job_id=1, proposal_id=7, purpose="extract", model="m1", input_tokens=10,
            output_tokens=5,
        )
    db.record_usage(
        job_id=1, proposal_id=None, purpose="write", model="m2", input_tokens=1, output_tokens=2
    )
    month = db._exec("SELECT strftime('%Y-%m', 'now')")[0][0]
    assert db.usage_by_month() == [(month, "m1", 20, 10), (month, "m2", 1, 2)]
    assert db.usage_for_proposal(7) == (20, 10)


def test_meta(db):
    assert db.meta_get("k") is None
    db.meta_set("k", "v")
    db.meta_set("k", "w")
    assert db.meta_get("k") == "w"


def test_update_proposal_none_chat_becomes_empty_list(db):
    p = db.create_proposal("T")
    u = db.update_proposal(p.id, chat=None, agent_messages=None)
    assert u.chat == [] and u.agent_messages == []
