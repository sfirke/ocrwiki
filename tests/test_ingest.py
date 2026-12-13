import hashlib

import pytest

from ocrwiki.ingest import MAX_UPLOAD_BYTES, accept_files, accept_note
from ocrwiki.proposals.changeset import Changeset

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("name,data,msg", [
    ("a.pdf", b"", "empty"),
    ("a.docx", b"PK\x03\x04..", "unsupported"),
    ("big.pdf", b"%PDF-" + b"0" * (50 * 2**20), "50 MB"),
])
def test_rejected_uploads(app, name, data, msg):
    [o] = accept_files(app, [(name, data)], None)
    assert o.status == "rejected" and msg in o.message and app.db.list_jobs() == []
    assert o.proposal_id is None and app.db.list_proposals() == []
    assert not app.settings.staging_dir.exists() or list(app.settings.staging_dir.iterdir()) == []


def test_exactly_the_limit_is_accepted(app):
    data = b"%PDF-" + b"0" * (MAX_UPLOAD_BYTES - 5)
    [o] = accept_files(app, [("max.pdf", data)], None)
    assert o.status == "queued"


def test_accepted_file_is_staged_with_proposal_and_job(app, pdf_bytes):
    [o] = accept_files(app, [("receipt.pdf", pdf_bytes)], None)
    h = sha(pdf_bytes)
    assert o.status == "queued" and o.filename == "receipt.pdf" and o.existing is None
    staged = app.settings.staging_dir / f"{h}.pdf"
    assert staged.read_bytes() == pdf_bytes
    assert [p.name for p in app.settings.staging_dir.iterdir()] == [f"{h}.pdf"]  # no temp left
    p = app.db.get_proposal(o.proposal_id)
    assert p.status == "working" and p.title == "receipt.pdf" and p.source_ref == f"sha256:{h}"
    assert p.batch_id is None
    cs = Changeset.model_validate_json(p.changeset_json)
    assert [(r.hash, r.ext, r.staged_name) for r in cs.raw] == [(h, "pdf", f"{h}.pdf")]
    assert cs.extracted == [] and cs.events == []
    [job] = app.db.list_jobs()
    assert (job.kind, job.payload, job.proposal_id, job.status) == (
        "ingest", {"hash": h, "ext": "pdf"}, o.proposal_id, "queued")


def test_extension_comes_from_content_and_title_drops_path(app):
    [o] = accept_files(app, [("../../etc/evil.pdf", PNG)], None)
    h = sha(PNG)
    assert o.status == "queued" and o.filename == "evil.pdf"
    assert (app.settings.staging_dir / f"{h}.png").exists()
    assert app.db.get_proposal(o.proposal_id).title == "evil.pdf"
    [o2] = accept_files(app, [("C:\\Users\\x\\" + "y" * 500 + ".jpg", b"\xff\xd8\xff" + b"1")],
                        None)
    title = app.db.get_proposal(o2.proposal_id).title
    assert "\\" not in title and len(title) <= 200 and title.startswith("yyy")


def test_same_file_twice_in_one_upload(app, pdf_bytes):
    a, b = accept_files(app, [("a.pdf", pdf_bytes), ("b.pdf", pdf_bytes)], None)
    assert a.status == "queued" and b.status == "duplicate"
    assert "a.pdf" in b.existing and b.proposal_id is None
    assert len(app.db.list_jobs()) == 1 and len(app.db.list_proposals()) == 1
    # a single accepted file makes no batch
    assert app.db.get_proposal(a.proposal_id).batch_id is None


def test_known_hash_is_duplicate(app, pdf_bytes):
    h = sha(pdf_bytes)
    (app.ctx.root / "raw" / f"{h}.pdf").write_bytes(pdf_bytes)  # already committed
    [o] = accept_files(app, [("again.pdf", pdf_bytes)], None)
    assert o.status == "duplicate" and o.existing == f"raw/{h}.pdf"
    assert app.db.list_jobs() == [] and app.db.list_proposals() == []


@pytest.mark.parametrize("status,dup", [("working", True), ("ready", True), ("failed", True),
                                        ("rejected", False), ("kept", False)])
def test_open_proposal_is_duplicate(app, pdf_bytes, status, dup):
    [first] = accept_files(app, [("a.pdf", pdf_bytes)], None)
    app.db.update_proposal(first.proposal_id, status=status)
    [o] = accept_files(app, [("b.pdf", pdf_bytes)], None)
    if dup:
        assert o.status == "duplicate" and o.existing == f"proposal {first.proposal_id}"
    else:
        assert o.status == "queued"


def test_bulk_upload_shares_one_batch(app, pdf_bytes):
    outs = accept_files(app, [("a.pdf", pdf_bytes), ("b.png", PNG), ("c.txt", b"hello"),
                              ("d.pdf", pdf_bytes)], "March receipts")
    assert [o.status for o in outs] == ["queued", "queued", "rejected", "duplicate"]
    batch_ids = {app.db.get_proposal(o.proposal_id).batch_id for o in outs[:2]}
    assert len(batch_ids) == 1 and None not in batch_ids
    assert {j.batch_id for j in app.db.list_jobs()} == batch_ids


def test_note_is_queued(app):
    o = accept_note(app, "  Watered the herb bed\nsecond line ")
    assert o.status == "queued"
    p = app.db.get_proposal(o.proposal_id)
    cs = Changeset.model_validate_json(p.changeset_json)
    [note] = cs.notes
    assert note.text == "Watered the herb bed\nsecond line"
    assert p.source_ref == f"note:{note.id}" and p.status == "working"
    assert "Watered the herb bed" in p.title and "second line" not in p.title
    [job] = app.db.list_jobs()
    assert job.kind == "ingest_note" and job.proposal_id == o.proposal_id


@pytest.mark.parametrize("text", ["", "   \n\t "])
def test_blank_note_is_rejected(app, text):
    o = accept_note(app, text)
    assert o.status == "rejected" and "empty" in o.message
    assert app.db.list_jobs() == [] and app.db.list_proposals() == []


def test_staging_error_rejects_that_file(app, pdf_bytes, monkeypatch):
    import ocrwiki.ingest as ingest_mod

    real = ingest_mod._stage

    def flaky(staging, name, data):
        if name.endswith(".pdf"):
            raise OSError("No space left on device")
        return real(staging, name, data)

    monkeypatch.setattr(ingest_mod, "_stage", flaky)
    a, b = accept_files(app, [("a.pdf", pdf_bytes), ("b.png", PNG)], None)
    assert a.status == "rejected" and a.message == "could not store the file"
    assert b.status == "queued"
    assert [j.proposal_id for j in app.db.list_jobs()] == [b.proposal_id]


def test_db_failure_removes_this_uploads_staged_files(app, pdf_bytes, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(app.db, "enqueue_job", broken)
    with pytest.raises(RuntimeError):
        accept_files(app, [("a.pdf", pdf_bytes), ("b.png", PNG)], None)
    assert list(app.settings.staging_dir.iterdir()) == []
    assert app.db.list_proposals() == []


def test_find_open_proposal(app, pdf_bytes):
    [o] = accept_files(app, [("a.pdf", pdf_bytes)], None)
    ref = f"sha256:{sha(pdf_bytes)}"
    assert app.db.find_open_proposal(ref).id == o.proposal_id
    app.db.update_proposal(o.proposal_id, status="approved")
    assert app.db.find_open_proposal(ref) is None


def test_about_is_stored_on_each_proposal(app, pdf_bytes):
    outs = accept_files(app, [("a.pdf", pdf_bytes), ("b.png", PNG)], None,
                        about="  the   Odyssey\n")
    for o in outs:
        cs = Changeset.model_validate_json(app.db.get_proposal(o.proposal_id).changeset_json)
        assert cs.about == "the Odyssey"
    [o] = accept_files(app, [("c.jpg", b"\xff\xd8\xff1")], None, about="   ")
    cs = Changeset.model_validate_json(app.db.get_proposal(o.proposal_id).changeset_json)
    assert cs.about is None


def test_note_about(app):
    o = accept_note(app, "Rotated the tires", about="Fusion" + "x" * 500)
    cs = Changeset.model_validate_json(app.db.get_proposal(o.proposal_id).changeset_json)
    assert cs.about.startswith("Fusion") and len(cs.about) == 200
