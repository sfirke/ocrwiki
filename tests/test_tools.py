import hashlib
import json

import pytest
from helpers import GARDEN_REF, garden_ctx

from ocrwiki.core.model import new_ulid
from ocrwiki.proposals.changeset import Changeset
from ocrwiki.tools import TOOL_SPECS, ToolContext, call_tool, dispatch

BED_PAGE = "wiki/kitchen-bed.md"


@pytest.fixture
def repo(tmp_path, garden_packs):
    return garden_ctx(tmp_path / "data", garden_packs)


@pytest.fixture
def ctx(repo):
    return repo[0]


@pytest.fixture
def committed(repo):
    return repo[1]


@pytest.fixture
def tctx(ctx):
    return ToolContext(ctx=ctx, cs=Changeset(), source_refs=[GARDEN_REF])


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".ocrwiki" not in p.relative_to(root).parts
    }


def ok(tctx, name, input):
    text, is_error = call_tool(tctx, name, input)
    assert not is_error, text
    return json.loads(text)


def err(tctx, name, input):
    text, is_error = call_tool(tctx, name, input)
    assert is_error, text
    assert text.startswith("Error: ")
    return text


EVENT = {"subject": "kitchen-bed", "kind": "garden.planting", "date": "2026-04-02",
         "summary": "Planted carrots", "category": "garden.vegetables",
         "fields_json": json.dumps({"crop": "carrot", "seeds": {"value": 5, "unit": "g"}}),
         "sources": None, "tags": None}


# ------------------------------------------------------------------ specs


def _assert_strict(schema, where):
    if "anyOf" in schema:
        for i, alt in enumerate(schema["anyOf"]):
            _assert_strict(alt, f"{where}.anyOf[{i}]")
        return
    if schema.get("type") == "object":
        assert schema.get("additionalProperties") is False, where
        assert sorted(schema.get("required", [])) == sorted(schema["properties"]), where
        for k, sub in schema["properties"].items():
            _assert_strict(sub, f"{where}.{k}")
    if schema.get("type") == "array":
        _assert_strict(schema["items"], f"{where}[]")


def test_every_tool_spec_is_strict_compatible():
    names = [s.name for s in TOOL_SPECS]
    assert len(names) == len(set(names))
    assert {"list_subjects", "read_page", "search", "list_events", "read_agents_md",
            "propose_subject", "add_event", "propose_event_update", "propose_event_source",
            "propose_event_removal", "propose_page_edit", "finish"} == set(names)
    for spec in TOOL_SPECS:
        assert spec.input_schema["type"] == "object"
        _assert_strict(spec.input_schema, spec.name)


# ------------------------------------------------------------------ write tools


def test_write_tools_never_touch_disk(ctx, tctx):
    before = snapshot(ctx.root)
    out = ok(tctx, "propose_subject", {"type": "garden.bed", "name": "North bed",
                                       "aliases": ["back bed"], "parent": None,
                                       "fields_json": '{"sun": "full"}'})
    assert out == {"id": "north-bed", "page_path": "wiki/north-bed.md"}
    ok(tctx, "add_event", {**EVENT, "subject": "north-bed"})
    ok(tctx, "propose_page_edit", {"path": BED_PAGE, "content": "# Kitchen bed\n"})
    assert snapshot(ctx.root) == before and len(tctx.cs.events) == 1
    assert tctx.cs.new_subjects[0].decision == "pending"
    page = tctx.cs.page_edits[0]
    assert page.path == "wiki/north-bed.md" and page.base_sha256 is None
    assert page.content.startswith("# North bed")


def test_propose_subject_assigns_unique_id_and_validates(tctx):
    out = ok(tctx, "propose_subject", {"type": "garden.bed", "name": "Kitchen bed",
                                       "aliases": None, "parent": None, "fields_json": None})
    assert out["id"] == "kitchen-bed-2"
    child = ok(tctx, "propose_subject", {"type": "garden.bed", "name": "Corner",
                                         "parent": "kitchen-bed-2"})
    assert child["page_path"] == "wiki/kitchen-bed-2/corner.md"
    err(tctx, "propose_subject", {"type": "garden.shed", "name": "Shed"})
    err(tctx, "propose_subject", {"type": "garden.bed", "name": "X", "fields_json": '{"sun": 1}'})
    err(tctx, "propose_subject", {"type": "garden.bed", "name": "X", "parent": "nope"})
    err(tctx, "propose_subject", {"type": "garden.bed", "name": "X", "fields_json": "{bad"})
    assert len(tctx.cs.new_subjects) == 2 and len(tctx.cs.page_edits) == 2


def test_add_event_defaults_sources_and_validates(tctx):
    out = ok(tctx, "add_event", EVENT)
    e = tctx.cs.events[0]
    assert out == {"id": e.id} and e.sources == [GARDEN_REF]
    assert e.fields == {"crop": "carrot", "seeds": {"value": 5, "unit": "g"}}
    assert "unknown subject" in err(tctx, "add_event", {**EVENT, "subject": "nope"})
    assert "kind" in err(tctx, "add_event", {**EVENT, "kind": "garden.pruning"})
    assert "date" in err(tctx, "add_event", {**EVENT, "date": "April 2nd"})
    err(tctx, "add_event", {**EVENT, "fields_json": '{"colour": "red"}'})
    err(tctx, "add_event", {**EVENT, "sources": ["not-a-ref"]})
    assert len(tctx.cs.events) == 1


def test_event_update_and_removal(tctx, committed):
    new_id = ok(tctx, "add_event", EVENT)["id"]
    ok(tctx, "propose_event_update", {"id": new_id, "changes_json": '{"summary": "Carrots"}'})
    assert [e.summary for e in tctx.cs.events] == ["Carrots"]
    ok(tctx, "propose_event_update", {"id": committed.id,
                                      "changes_json": '{"date": "2026-06-02"}'})
    upd = tctx.cs.events[1]
    assert upd.id == committed.id and str(upd.date) == "2026-06-02"
    assert upd.summary == "Basil harvest"
    err(tctx, "propose_event_update", {"id": new_id, "changes_json": '{"id": "x"}'})
    err(tctx, "propose_event_update", {"id": new_id, "changes_json": '{"subject": "nope"}'})
    err(tctx, "propose_event_update", {"id": new_ulid(), "changes_json": '{"summary": "x"}'})

    ok(tctx, "propose_event_removal", {"id": new_id})
    assert [e.id for e in tctx.cs.events] == [committed.id] and tctx.cs.removed_events == []
    ok(tctx, "propose_event_removal", {"id": committed.id})
    assert tctx.cs.events == [] and tctx.cs.removed_events == [committed.id]
    err(tctx, "propose_event_update", {"id": committed.id, "changes_json": '{"summary": "x"}'})
    err(tctx, "propose_event_removal", {"id": new_ulid()})
    err(tctx, "propose_event_removal", {"id": "../../AGENTS"})


NEW_REF = "sha256:" + "d" * 64


def test_event_source_appends_current_source(ctx, committed):
    tctx = ToolContext(ctx=ctx, cs=Changeset(), source_refs=[NEW_REF])
    out = ok(tctx, "propose_event_source", {"id": committed.id})
    assert out == {"id": committed.id, "sources": [GARDEN_REF, NEW_REF]}
    upd = tctx.cs.events[0]
    assert upd.id == committed.id and upd.sources == [GARDEN_REF, NEW_REF]
    assert upd.summary == committed.summary and upd.fields == committed.fields
    # a second call changes nothing and says so
    assert "already cites" in err(tctx, "propose_event_source", {"id": committed.id})
    assert tctx.cs.events[0].sources == [GARDEN_REF, NEW_REF]


def test_event_source_on_pending_event_and_errors(ctx, committed):
    tctx = ToolContext(ctx=ctx, cs=Changeset(), source_refs=[NEW_REF])
    new_id = ok(tctx, "add_event", {**EVENT, "sources": [GARDEN_REF]})["id"]
    ok(tctx, "propose_event_source", {"id": new_id})
    assert [e.sources for e in tctx.cs.events] == [[GARDEN_REF, NEW_REF]]
    # the committed event already cites the garden document
    garden = ToolContext(ctx=ctx, cs=Changeset(), source_refs=[GARDEN_REF])
    assert "already cites" in err(garden, "propose_event_source", {"id": committed.id})
    assert garden.cs == Changeset()
    err(tctx, "propose_event_source", {"id": new_ulid()})
    ok(tctx, "propose_event_removal", {"id": committed.id})
    assert "removed" in err(tctx, "propose_event_source", {"id": committed.id})


def test_page_edit_outside_wiki_rejected(tctx):
    for path in ["AGENTS.md", "wiki/../AGENTS.md", "wiki/./kitchen-bed.md", "/wiki/x.md",
                 "wiki/stray.md", "wiki/topics/notes.txt", "ledger/events/x.md"]:
        err(tctx, "propose_page_edit", {"path": path, "content": "x"})
    err(tctx, "propose_page_edit", {"path": BED_PAGE, "content": "x" * 200_001})
    assert tctx.cs == Changeset()


def test_page_edit_base_hash(ctx, tctx):
    disk = (ctx.root / BED_PAGE).read_bytes()
    ok(tctx, "propose_page_edit", {"path": BED_PAGE, "content": "one"})
    ok(tctx, "propose_page_edit", {"path": BED_PAGE, "content": "two"})
    ok(tctx, "propose_page_edit", {"path": "wiki/topics/watering.md", "content": "# W\n"})
    first, topic = tctx.cs.page_edits
    assert first.base_sha256 == hashlib.sha256(disk).hexdigest() and first.content == "two"
    assert topic.base_sha256 is None


# ------------------------------------------------------------------ read tools


def test_list_subjects_includes_pending(tctx):
    ok(tctx, "propose_subject", {"type": "garden.bed", "name": "North bed"})
    subs = ok(tctx, "list_subjects", {"query": ""})
    assert [(s["id"], s["pending"]) for s in subs] == [("kitchen-bed", False),
                                                       ("north-bed", True)]
    assert subs[0]["page_path"] == BED_PAGE and subs[0]["aliases"] == ["herb bed"]
    assert [s["id"] for s in ok(tctx, "list_subjects", {"query": "herb"})] == ["kitchen-bed"]
    assert [s["id"] for s in ok(tctx, "list_subjects", {})] == ["kitchen-bed", "north-bed"]


def test_read_page_prefers_changeset(ctx, tctx):
    assert dispatch(tctx, "read_page", {"path": BED_PAGE}) == (ctx.root / BED_PAGE).read_text()
    ok(tctx, "propose_page_edit", {"path": BED_PAGE, "content": "edited"})
    assert dispatch(tctx, "read_page", {"path": BED_PAGE}) == "edited"
    assert "no such page" in err(tctx, "read_page", {"path": "wiki/topics/none.md"})
    err(tctx, "read_page", {"path": "AGENTS.md"})


def test_list_events_merges_pending(tctx, committed):
    ok(tctx, "add_event", EVENT)
    rows = ok(tctx, "list_events", {"subject_id": "kitchen-bed", "limit": None})
    assert [(r["summary"], r["pending"]) for r in rows] == [("Basil harvest", False),
                                                            ("Planted carrots", True)]
    ok(tctx, "propose_event_update", {"id": committed.id, "changes_json": '{"summary": "B"}'})
    rows = ok(tctx, "list_events", {"subject_id": "kitchen-bed", "limit": 1})
    assert [(r["summary"], r["pending"]) for r in rows] == [("B", True)]
    err(tctx, "list_events", {"subject_id": "nope", "limit": None})


def test_search_and_agents_md(tctx):
    hits = ok(tctx, "search", {"query": "basil"})
    assert any(h["kind"] == "event" and h["title"] == "Basil harvest" for h in hits)
    assert "Match subjects by name first." in dispatch(tctx, "read_agents_md", {})


def test_dispatch_errors_never_raise(tctx, monkeypatch):
    assert "unknown tool" in err(tctx, "rm_rf", {})
    assert "finish" in err(tctx, "finish", {"summary": "x"})
    assert "invalid input" in err(tctx, "read_page", {"path": 3})
    assert "invalid input" in err(tctx, "read_page", {"path": BED_PAGE, "extra": 1})
    err(tctx, "read_page", "not a dict")

    import ocrwiki.tools as tools_mod

    def boom(tctx, query):
        raise RuntimeError("kaput")

    monkeypatch.setitem(tools_mod._TOOLS, "search", boom)
    assert "internal error in search: RuntimeError: kaput" in err(tctx, "search", {"query": "x"})


# ------------------------------------------------------------------ fix round 1


def test_long_page_read_truncated_and_edit_refused(ctx, tctx):
    import ocrwiki.tools as tools_mod

    assert tools_mod.MAX_READ_CHARS >= tools_mod.MAX_PAGE_BYTES
    big = "# Kitchen bed\n" + "y" * (tools_mod.MAX_READ_CHARS + 10)
    (ctx.root / BED_PAGE).write_text(big)
    text = dispatch(tctx, "read_page", {"path": BED_PAGE})
    assert "truncated" in text and len(text) < len(big) + 200
    assert "too long" in err(tctx, "propose_page_edit", {"path": BED_PAGE, "content": "x"})
    assert tctx.cs.page_edits == []


def test_page_at_write_cap_reads_whole(ctx, tctx):
    page = "# Kitchen bed\n" + "y" * (200_000 - 15) + "\n"
    (ctx.root / BED_PAGE).write_text(page)
    assert dispatch(tctx, "read_page", {"path": BED_PAGE}) == page
    ok(tctx, "propose_page_edit", {"path": BED_PAGE, "content": page})


def test_symlinks_refused(ctx, tctx, tmp_path):
    secret = tmp_path / "secret.md"
    secret.write_text("top secret")
    (ctx.root / "wiki" / "topics").mkdir()
    (ctx.root / "wiki" / "topics" / "leak.md").symlink_to(secret)
    assert "symbolic link" in err(tctx, "read_page", {"path": "wiki/topics/leak.md"})
    err(tctx, "propose_page_edit", {"path": "wiki/topics/leak.md", "content": "x"})
    (ctx.root / BED_PAGE).unlink()
    (ctx.root / BED_PAGE).symlink_to(secret)
    assert "top secret" not in err(tctx, "read_page", {"path": BED_PAGE})
    err(tctx, "propose_page_edit", {"path": BED_PAGE, "content": "x"})
    assert tctx.cs.page_edits == []


def test_symlinked_directory_refused(ctx, tctx, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.md").write_text("outside")
    (ctx.root / "wiki" / "topics").symlink_to(outside)
    err(tctx, "read_page", {"path": "wiki/topics/x.md"})
    err(tctx, "propose_page_edit", {"path": "wiki/topics/x.md", "content": "x"})


def test_read_page_rejects_dotdot(ctx, tctx):
    (ctx.root / "x.md").write_text("root file")
    assert "not a page path" in err(tctx, "read_page", {"path": "wiki/../x.md"})


def test_list_subjects_marks_truncation(ctx, tctx, monkeypatch):
    import ocrwiki.tools as tools_mod

    monkeypatch.setattr(tools_mod, "MAX_SUBJECTS", 1)
    ok(tctx, "propose_subject", {"type": "garden.bed", "name": "North bed"})
    subs = ok(tctx, "list_subjects", {"query": ""})
    assert subs[0]["id"] == "kitchen-bed" and "1 more" in subs[1]["truncated"]


def test_encode_shortens_lists_by_whole_items(monkeypatch):
    import ocrwiki.tools as tools_mod

    monkeypatch.setattr(tools_mod, "MAX_RESULT_CHARS", 200)
    items = [{"n": i, "pad": "z" * 20} for i in range(50)]
    out = json.loads(tools_mod._encode(items))
    assert len(json.dumps(out)) < 300
    assert out[:-1] == items[: len(out) - 1] and "more not shown" in out[-1]["truncated"]


NOTE_REF = "sha256:" + "e" * 64


def test_update_of_committed_event_cites_the_item(ctx, committed):
    tctx = ToolContext(ctx=ctx, cs=Changeset(), source_refs=[GARDEN_REF, NEW_REF, NOTE_REF])
    ok(tctx, "propose_event_update", {"id": committed.id,
                                      "changes_json": '{"summary": "Igniter replaced"}'})
    upd = tctx.cs.events[0]
    assert upd.summary == "Igniter replaced"
    assert upd.sources == [GARDEN_REF, NEW_REF, NOTE_REF]
    # a second update adds nothing twice
    ok(tctx, "propose_event_update", {"id": committed.id,
                                      "changes_json": '{"summary": "Igniter swapped"}'})
    assert tctx.cs.events[0].sources == [GARDEN_REF, NEW_REF, NOTE_REF]


def test_update_of_pending_event_leaves_sources(ctx):
    tctx = ToolContext(ctx=ctx, cs=Changeset(), source_refs=[GARDEN_REF])
    new_id = ok(tctx, "add_event", EVENT)["id"]
    tctx.source_refs = [GARDEN_REF, NOTE_REF]
    ok(tctx, "propose_event_update", {"id": new_id, "changes_json": '{"summary": "Carrots"}'})
    assert [(e.summary, e.sources) for e in tctx.cs.events] == [("Carrots", [GARDEN_REF])]


def _event_sha(ctx, eid):
    return hashlib.sha256((ctx.root / f"ledger/events/{eid}.json").read_bytes()).hexdigest()


def test_event_update_records_base(ctx, tctx, committed):
    ok(tctx, "propose_event_update", {"id": committed.id, "changes_json": '{"summary": "x"}'})
    assert tctx.cs.event_bases == {committed.id: _event_sha(ctx, committed.id)}


def test_event_removal_records_base(ctx, tctx, committed):
    ok(tctx, "propose_event_removal", {"id": committed.id})
    assert tctx.cs.event_bases == {committed.id: _event_sha(ctx, committed.id)}


def test_event_source_records_base(ctx, committed):
    tctx = ToolContext(ctx=ctx, cs=Changeset(), source_refs=[NEW_REF])
    ok(tctx, "propose_event_source", {"id": committed.id})
    assert tctx.cs.event_bases == {committed.id: _event_sha(ctx, committed.id)}


def test_new_event_has_no_base(tctx):
    ok(tctx, "add_event", EVENT)
    assert tctx.cs.event_bases == {}


def test_second_update_keeps_first_base(ctx, tctx, committed):
    ok(tctx, "propose_event_update", {"id": committed.id, "changes_json": '{"summary": "x"}'})
    first = _event_sha(ctx, committed.id)
    (ctx.root / f"ledger/events/{committed.id}.json").write_text("{}")
    ok(tctx, "propose_event_update", {"id": committed.id, "changes_json": '{"summary": "y"}'})
    assert tctx.cs.event_bases[committed.id] == first


def test_list_subjects_marks_archived(tctx):
    subs = ok(tctx, "list_subjects", {"query": ""})
    assert subs[0]["archived"] is False


def test_agent_update_after_hand_edit_is_stale(ctx, tctx, committed):
    from ocrwiki.proposals.checks import run_checks

    ok(tctx, "propose_event_update", {"id": committed.id, "changes_json": '{"summary": "x"}'})
    path = ctx.root / f"ledger/events/{committed.id}.json"
    path.write_text(path.read_text().replace("Basil harvest", "Basil harvest (fixed)"))
    errors = run_checks(ctx.root, tctx.cs, ctx.registry(), ctx.packs)
    assert "stale" in [e.code for e in errors]
