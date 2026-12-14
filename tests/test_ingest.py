
import pytest
from helpers import PNG, sha

from ocrwiki.ingest import MAX_UPLOAD_BYTES, accept_item
from ocrwiki.proposals.changeset import Changeset


def test_document_only_item(app, pdf_bytes):
    o = accept_item(app, [("receipt.pdf", pdf_bytes)], "")
    h = sha(pdf_bytes)
    p = app.db.get_proposal(o.proposal_id)
    assert o.status == "queued" and o.filename == "receipt.pdf" and p.title == "receipt.pdf"
    assert p.status == "working" and p.source_ref == f"sha256:{h}" and p.batch_id is None
    cs = Changeset.model_validate_json(p.changeset_json)
    assert cs.raw[0].name == "receipt.pdf" and cs.notes == []
    assert (app.settings.staging_dir / f"{h}.pdf").read_bytes() == pdf_bytes
    assert [f.name for f in app.settings.staging_dir.iterdir()] == [f"{h}.pdf"]  # no temp left
    [job] = app.db.list_jobs()
    assert (job.kind, job.payload, job.proposal_id) == ("ingest_item", {}, o.proposal_id)


def test_text_only_item(app):
    o = accept_item(app, [], "Cleaned the gutters\nDownspout was clogged", "House")
    p = app.db.get_proposal(o.proposal_id)
    cs = Changeset.model_validate_json(p.changeset_json)
    assert p.title == "Cleaned the gutters" and p.source_ref == cs.notes[0].ref
    assert cs.raw == [] and cs.about == "House"
    assert cs.notes[0].text == "Cleaned the gutters\nDownspout was clogged"


def test_files_and_text_item(app, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes), ("b.png", PNG)], "Second visit")
    p = app.db.get_proposal(o.proposal_id)
    cs = Changeset.model_validate_json(p.changeset_json)
    assert [r.name for r in cs.raw] == ["a.pdf", "b.png"] and len(cs.notes) == 1
    assert p.source_ref == cs.raw[0].ref and p.title == "Second visit"
    assert len(app.db.list_proposals()) == 1 and len(app.db.list_jobs()) == 1


def test_title_without_text_counts_more_files(app, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes), ("b.png", PNG)], "  ")
    assert app.db.get_proposal(o.proposal_id).title == "a.pdf and 1 more"


def test_nothing_to_add(app):
    o = accept_item(app, [], " \n ")
    assert o.status == "rejected" and o.message == "Add a file or write what happened"
    assert app.db.list_proposals() == [] and app.db.list_jobs() == []


@pytest.mark.parametrize("name,data,msg", [
    ("a.pdf", b"", "a.pdf: empty"),
    ("a.docx", b"PK\x03\x04..", "a.docx: unsupported"),
    ("big.pdf", b"%PDF-" + b"0" * (50 * 2**20), "big.pdf: larger than 50 MB"),
])
def test_rejected_uploads(app, name, data, msg):
    o = accept_item(app, [(name, data)], "")
    assert o.status == "rejected" and o.message.startswith(msg) and app.db.list_jobs() == []
    assert o.proposal_id is None and app.db.list_proposals() == []
    assert not app.settings.staging_dir.exists() or list(app.settings.staging_dir.iterdir()) == []


def test_one_bad_file_rejects_all(app, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes), ("x.docx", b"PK\x03\x04..")], "hi")
    assert o.status == "rejected" and o.message.startswith("x.docx: unsupported")
    assert app.db.list_proposals() == []
    assert not app.settings.staging_dir.exists() or not any(app.settings.staging_dir.glob("*"))


def test_exactly_the_limit_is_accepted(app):
    data = b"%PDF-" + b"0" * (MAX_UPLOAD_BYTES - 5)
    assert accept_item(app, [("max.pdf", data)], "").status == "queued"


def test_extension_comes_from_content_and_title_drops_path(app):
    o = accept_item(app, [("../../etc/evil.pdf", PNG)], "")
    h = sha(PNG)
    assert o.status == "queued" and o.filename == "evil.pdf"
    assert (app.settings.staging_dir / f"{h}.png").exists()
    o2 = accept_item(app, [("C:\\Users\\x\\" + "y" * 500 + ".jpg", b"\xff\xd8\xff" + b"1")], "")
    title = app.db.get_proposal(o2.proposal_id).title
    assert "\\" not in title and len(title) <= 200 and title.startswith("yyy")


def test_same_file_twice_is_kept_once(app, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes), ("a2.pdf", pdf_bytes)], "")
    cs = Changeset.model_validate_json(app.db.get_proposal(o.proposal_id).changeset_json)
    assert o.status == "queued" and len(cs.raw) == 1 and len(app.db.list_jobs()) == 1


def test_committed_duplicate_points_to_text_only(app, pdf_bytes):
    h = sha(pdf_bytes)
    (app.ctx.root / "raw" / f"{h}.pdf").write_bytes(pdf_bytes)
    o = accept_item(app, [("again.pdf", pdf_bytes)], "note")
    assert o.status == "rejected" and o.existing == f"raw/{h}.pdf"
    assert o.message == (f"again.pdf is already filed (raw/{h}.pdf). "
                         "To add to it, submit only what happened.")
    assert app.db.list_jobs() == [] and app.db.list_proposals() == []


@pytest.mark.parametrize("status,dup", [("working", True), ("ready", True), ("failed", True),
                                        ("rejected", False), ("kept", False)])
def test_open_proposal_is_duplicate(app, pdf_bytes, status, dup):
    first = accept_item(app, [("a.pdf", pdf_bytes)], "")
    app.db.update_proposal(first.proposal_id, status=status)
    o = accept_item(app, [("b.pdf", pdf_bytes)], "")
    if dup:
        assert o.status == "rejected" and o.existing == f"proposal {first.proposal_id}"
        assert o.message == (f"b.pdf is already in proposal {first.proposal_id}. "
                             "Reject that proposal, then submit again with your text.")
    else:
        assert o.status == "queued"


def test_duplicate_of_second_file_in_open_item(app, pdf_bytes):
    first = accept_item(app, [("a.png", PNG), ("b.pdf", pdf_bytes)], "")
    o = accept_item(app, [("b.pdf", pdf_bytes)], "")
    assert o.status == "rejected" and f"proposal {first.proposal_id}" in o.message


def test_item_limits(app, pdf_bytes):
    o = accept_item(app, [(f"{i}.pdf", pdf_bytes + bytes([i])) for i in range(21)], "")
    assert o.status == "rejected" and "20 files" in o.message
    assert app.db.list_proposals() == []


def test_item_total_size_limit(app, monkeypatch, pdf_bytes):
    import ocrwiki.ingest as ingest_mod

    monkeypatch.setattr(ingest_mod, "MAX_ITEM_BYTES", len(pdf_bytes) + 5)
    o = accept_item(app, [("a.pdf", pdf_bytes), ("b.png", PNG)], "")
    assert o.status == "rejected" and "MB" in o.message and app.db.list_proposals() == []


def test_text_longer_than_the_note_cap_is_rejected(app, monkeypatch):
    import ocrwiki.ingest as ingest_mod

    monkeypatch.setattr(ingest_mod, "MAX_UPLOAD_BYTES", 10)
    o = accept_item(app, [], "x" * 11)
    assert o.status == "rejected" and o.message == "What happened is longer than 50 MB"
    assert app.db.list_proposals() == []
    assert accept_item(app, [], "x" * 10).status == "queued"


def test_staging_error_rejects_the_item_and_cleans_up(app, pdf_bytes, monkeypatch):
    import ocrwiki.ingest as ingest_mod

    real = ingest_mod._stage

    def flaky(staging, name, data):
        if name.endswith(".pdf"):
            raise OSError("No space left on device")
        return real(staging, name, data)

    monkeypatch.setattr(ingest_mod, "_stage", flaky)
    o = accept_item(app, [("b.png", PNG), ("a.pdf", pdf_bytes)], "")
    assert o.status == "rejected" and o.message == "a.pdf: could not store the file"
    assert list(app.settings.staging_dir.iterdir()) == []
    assert app.db.list_proposals() == [] and app.db.list_jobs() == []


def test_db_failure_removes_this_items_staged_files(app, pdf_bytes, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(app.db, "enqueue_job", broken)
    with pytest.raises(RuntimeError):
        accept_item(app, [("a.pdf", pdf_bytes), ("b.png", PNG)], "")
    assert list(app.settings.staging_dir.iterdir()) == []
    assert app.db.list_proposals() == []


def test_find_open_proposal(app, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes)], "")
    ref = f"sha256:{sha(pdf_bytes)}"
    assert app.db.find_open_proposal(ref).id == o.proposal_id
    app.db.update_proposal(o.proposal_id, status="approved")
    assert app.db.find_open_proposal(ref) is None


def test_about_is_cleaned_to_one_line(app, pdf_bytes):
    o = accept_item(app, [("a.pdf", pdf_bytes)], "", about="  the   Odyssey\n")
    cs = Changeset.model_validate_json(app.db.get_proposal(o.proposal_id).changeset_json)
    assert cs.about == "the Odyssey"
    o = accept_item(app, [("c.jpg", b"\xff\xd8\xff1")], "", about="   ")
    cs = Changeset.model_validate_json(app.db.get_proposal(o.proposal_id).changeset_json)
    assert cs.about is None
    o = accept_item(app, [], "Rotated the tires", about="Fusion" + "x" * 500)
    cs = Changeset.model_validate_json(app.db.get_proposal(o.proposal_id).changeset_json)
    assert cs.about.startswith("Fusion") and len(cs.about) == 200
