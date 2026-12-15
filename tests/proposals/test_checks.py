import hashlib
from datetime import date

import pytest
from helpers import make_event
from repoutil import RAW_REF, H, subject_page

from ocrwiki.core.model import Subject, dump_event, event_path, new_ulid, subject_sha256
from ocrwiki.core.registry import Registry
from ocrwiki.proposals.changeset import (
    Changeset,
    Extracted,
    NewSubject,
    NoteFile,
    PageEdit,
    PageRemoval,
    RawFile,
)
from ocrwiki.proposals.checks import (
    CheckError,
    approval_errors,
    decide,
    planned_registry,
    planned_tree,
    run_checks,
)
from ocrwiki.wiki.sections import END, START, split_page

H2 = "b" * 64
NOTE_ID = new_ulid()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def edit(root, path, content):
    """A PageEdit of an existing page, based on the file on disk."""
    return PageEdit(path=path, base_sha256=sha((root / path).read_text()), content=content)


def codes(errors):
    return [e.code for e in errors]


def oil_change(**kw):
    base = dict(subject="car", kind="vehicle.service", summary="Oil change",
                fields={"cost": {"amount": "49.99", "currency": "USD"}}, sources=[RAW_REF])
    base.update(kw)
    return make_event(**base)


RAW = RawFile(hash=H, ext="pdf", staged_name="upload-1.pdf")
MIDAS = Subject(id="midas", type="vehicle.shop", name="Midas")


# ------------------------------------------------------------------ clean


def test_clean_changeset_passes(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    car = (root / "wiki/car.md").read_text()
    narrative = car.replace(
        "## Overview\n\n", f"## Overview\n\nOil changed at Midas ([invoice](../raw/{H}.pdf)).\n")
    ev = oil_change(fields={"cost": {"amount": "49.99", "currency": "USD"}, "shop": "midas"})
    cs = Changeset(
        raw=[RAW],
        extracted=[Extracted(hash=H, text="Oil change 49.99", fields={"total": "49.99"},
                             method="text-layer")],
        new_subjects=[NewSubject(subject=MIDAS, decision="accept")],
        events=[ev],
        page_edits=[edit(root, "wiki/car.md", narrative)],
    )
    assert run_checks(root, cs, registry, builtin_packs) == []
    assert approval_errors(root, cs, registry, builtin_packs) == []

    tree = planned_tree(root, cs, registry, builtin_packs)
    assert tree[f"raw/{H}.pdf"] is None
    assert tree[event_path(ev.id)] == dump_event(ev)
    assert tree[f"extracted/{H}.txt"] == "Oil change 49.99"
    assert "midas" in tree["subjects/subjects.yaml"]
    assert tree["wiki/midas.md"].startswith("# Midas")
    assert "_No events yet._" in split_page(tree["wiki/midas.md"])[1]
    car_after = tree["wiki/car.md"]
    assert "Oil changed at Midas" in car_after
    section = split_page(car_after)[1]
    assert "Oil change" in section and "$49.99" in section
    assert f"[source](../raw/{H}.pdf)" in section
    assert not (root / "wiki/midas.md").exists()  # nothing written


def test_changeset_json_round_trip():
    cs = Changeset(
        raw=[RAW], notes=[NoteFile(id=NOTE_ID, text="hi")],
        extracted=[Extracted(hash=H, text="t", fields={"a": 1}, method="vision")],
        new_subjects=[NewSubject(subject=MIDAS)], events=[oil_change()],
        page_edits=[PageEdit(path="wiki/car.md", base_sha256=None, content="x")],
        removed_events=[new_ulid()],
    )
    assert Changeset.model_validate_json(cs.model_dump_json()) == cs


# --------------------------------------------------------------- broken_link


def test_broken_link(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    car = (root / "wiki/car.md").read_text()
    text = car.replace("## Overview\n", "## Overview\n\nSee [x](x.md), [home](home.md) "
                       "and [up](../../etc/passwd) and [web](https://example.com).\n")
    cs = Changeset(page_edits=[edit(root, "wiki/car.md", text)])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert errors == [
        CheckError(code="broken_link", path="wiki/car.md",
                   message='wiki/car.md: link "../../etc/passwd" points outside the repository'),
        CheckError(code="broken_link", path="wiki/car.md",
                   message='wiki/car.md: link "x.md" → wiki/x.md does not exist'),
    ]


def test_raw_and_note_links_resolve_from_changeset(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    car = (root / "wiki/car.md").read_text()
    text = car.replace("## Overview\n", f"## Overview\n\n[a](../raw/{H}.pdf) "
                       f"[n](../raw/notes/{NOTE_ID}.md) [b](../raw/{H2}.pdf)\n")
    cs = Changeset(raw=[RAW], notes=[NoteFile(id=NOTE_ID, text="note")],
                   page_edits=[edit(root, "wiki/car.md", text)])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert codes(errors) == ["broken_link"]
    assert f"raw/{H2}.pdf does not exist" in errors[0].message


def test_page_changed_by_planned_tree_is_link_checked(make_repo, registry, builtin_packs):
    # the home page has a broken link on disk; a new event regenerates its section,
    # so the page changes and its links are checked
    pages = {"wiki/car.md": subject_page("Car"), "wiki/joes-garage.md": subject_page("Joe's"),
             "wiki/home.md": subject_page("Home", "[gone](gone.md)")}
    root = make_repo(subjects=registry.subjects, pages=pages, raw=[f"{H}.pdf"])
    cs = Changeset(events=[make_event(subject="home", sources=[RAW_REF])])
    assert codes(run_checks(root, cs, registry, builtin_packs)) == ["broken_link"]
    # untouched pages are not checked
    assert run_checks(root, Changeset(), registry, builtin_packs) == []


# ---------------------------------------------------------------- page_count


def test_page_count_missing_page(make_repo, registry, builtin_packs):
    pages = {"wiki/car.md": subject_page("Car"), "wiki/home.md": subject_page("Home")}
    root = make_repo(subjects=registry.subjects, pages=pages)
    errors = run_checks(root, Changeset(), registry, builtin_packs)
    assert errors == [CheckError(
        code="page_count", path="wiki/joes-garage.md",
        message="wiki/joes-garage.md: subject 'joes-garage' has no page; "
                "create it at wiki/joes-garage.md")]


def test_page_count_page_without_subject(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(page_edits=[
        PageEdit(path="wiki/stray.md", base_sha256=None, content="# Stray\n"),
        PageEdit(path="wiki/topics/winter.md", base_sha256=None, content="# Winter\n"),
        PageEdit(path="wiki/../notes.md", base_sha256=None, content="# x\n"),
    ])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert codes(errors) == ["page_count", "page_count"]
    assert {e.path for e in errors} == {"wiki/stray.md", "wiki/../notes.md"}
    assert "belongs to no subject" in errors[1].message


# ------------------------------------------------------------- section_edited


def test_section_edited(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    car = (root / "wiki/car.md").read_text()
    cs = Changeset(page_edits=[edit(root, "wiki/car.md", car.replace("_No events yet._", "hi"))])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert codes(errors) == ["section_edited"]
    assert errors[0].path == "wiki/car.md"
    # planned output still has the generated section
    tree = planned_tree(root, cs, registry, builtin_packs)
    assert split_page(tree["wiki/car.md"])[1] == "\n_No events yet._\n"


def test_section_markers_broken(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    car = (root / "wiki/car.md").read_text()
    cs = Changeset(page_edits=[edit(root, "wiki/car.md", car.replace(END, ""))])
    assert codes(run_checks(root, cs, registry, builtin_packs)) == ["section_edited"]


def test_new_page_without_markers_is_section_edited(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(new_subjects=[NewSubject(subject=MIDAS)],
                   page_edits=[PageEdit(path="wiki/midas.md", base_sha256=None,
                                        content="# Midas\n")])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert codes(errors) == ["section_edited"]
    # a new page with the template's empty section is fine
    ok = cs.model_copy(update={"page_edits": [PageEdit(
        path="wiki/midas.md", base_sha256=None, content=f"# Midas\n\n{START}\n{END}\n")]})
    assert run_checks(root, ok, registry, builtin_packs) == []


# ------------------------------------------------------------- source_dropped

CITED = f"Replaced igniter ([invoice](../raw/{H}.pdf)).\n"


def _cited_repo(make_repo, registry):
    pages = {"wiki/car.md": subject_page("Car", CITED + "\nChecked brakes."),
             "wiki/joes-garage.md": subject_page("Joe's"), "wiki/home.md": subject_page("Home")}
    return make_repo(subjects=registry.subjects, pages=pages, raw=[f"{H}.pdf"])


def test_removed_citation_with_text_kept_fails(make_repo, registry, builtin_packs):
    root = _cited_repo(make_repo, registry)
    car = (root / "wiki/car.md").read_text()
    kept = car.replace(CITED, "Replaced igniter.\n")
    cs = Changeset(page_edits=[edit(root, "wiki/car.md", kept)])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert codes(errors) == ["source_dropped"]
    assert errors[0].path == "wiki/car.md"
    assert f"../raw/{H}.pdf" in errors[0].message and "Replaced igniter" in errors[0].message


def test_removed_citation_with_text_removed_passes(make_repo, registry, builtin_packs):
    root = _cited_repo(make_repo, registry)
    car = (root / "wiki/car.md").read_text()
    cs = Changeset(page_edits=[edit(root, "wiki/car.md", car.replace(CITED, ""))])
    assert run_checks(root, cs, registry, builtin_packs) == []


def test_citation_moved_to_another_line_passes(make_repo, registry, builtin_packs):
    root = _cited_repo(make_repo, registry)
    car = (root / "wiki/car.md").read_text()
    moved = car.replace(CITED, "Replaced igniter.\n").replace(
        "Checked brakes.", f"Checked brakes ([invoice](../raw/{H}.pdf)).")
    cs = Changeset(page_edits=[edit(root, "wiki/car.md", moved)])
    assert run_checks(root, cs, registry, builtin_packs) == []


# ---------------------------------------------------------- invalid_event


def test_invalid_event(make_repo, registry, builtin_packs):
    on_disk = oil_change()
    root = make_repo(subjects=registry.subjects, events=[on_disk], raw=[f"{H}.pdf"])
    bad_fields = oil_change(fields={"cost": "lots"})
    unknown_subject = oil_change(subject="boat")
    no_source = oil_change(sources=["sha256:" + H2])
    missing_note = oil_change(sources=[f"note:{NOTE_ID}"])
    gone = new_ulid()
    cs = Changeset(events=[bad_fields, unknown_subject, no_source, missing_note],
                   removed_events=[gone])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert set(codes(errors)) == {"invalid_event"}
    msgs = "\n".join(e.message for e in errors)
    assert "fields.cost" in msgs
    assert "unknown subject 'boat'" in msgs
    assert f"source sha256:{H2} is not in the repository or this changeset" in msgs
    assert f"source note:{NOTE_ID} is not in the repository or this changeset" in msgs
    assert f"cannot remove event {gone}: it does not exist" in msgs
    assert len(errors) == 5
    assert errors == sorted(errors, key=lambda e: (e.code, e.path or "", e.message))
    # the note given in the changeset makes its source available
    ok = Changeset(events=[missing_note], notes=[NoteFile(id=NOTE_ID, text="x")])
    assert run_checks(root, ok, registry, builtin_packs) == []


# -------------------------------------------------------- invalid_subject


def test_invalid_subject(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(new_subjects=[
        NewSubject(subject=Subject(id="boat", type="marine.boat", name="Boat"), decision="accept"),
        NewSubject(subject=Subject(id="car", type="vehicle.vehicle", name="Car 2")),
        NewSubject(subject=Subject(id="wheel", type="vehicle.vehicle", name="W", parent="nope")),
        NewSubject(subject=Subject(id="x", type="vehicle.vehicle", name="X"), decision="match"),
    ])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert set(codes(errors)) == {"invalid_subject"}
    msgs = "\n".join(e.message for e in errors)
    assert "unknown subject type 'marine.boat'" in msgs
    assert "id 'car' is already taken" in msgs
    assert "unknown parent 'nope'" in msgs
    assert "match_to" in msgs
    assert len(errors) == 4


# ----------------------------------------------------------------- stale


def test_stale(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    car = (root / "wiki/car.md").read_text()
    cs = Changeset(page_edits=[
        PageEdit(path="wiki/car.md", base_sha256="0" * 64, content=car),
        PageEdit(path="wiki/home.md", base_sha256=None,
                 content=(root / "wiki/home.md").read_text()),
    ])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert codes(errors) == ["stale", "stale"]
    assert [e.path for e in errors] == ["wiki/car.md", "wiki/home.md"]


# ------------------------------------------------- planned tree: updates/removals


def test_planned_tree_updates_and_removals(make_repo, registry, builtin_packs):
    keep = oil_change(summary="Tire rotation", date=date(2026, 3, 1))
    update = oil_change(summary="Oil change")
    drop = oil_change(summary="Wiper blades")
    root = make_repo(subjects=registry.subjects, events=[keep, update, drop], raw=[f"{H}.pdf"])
    changed = update.model_copy(update={"summary": "Oil and filter change"})
    cs = Changeset(events=[changed], removed_events=[drop.id])
    assert run_checks(root, cs, registry, builtin_packs) == []
    tree = planned_tree(root, cs, registry, builtin_packs)
    section = split_page(tree["wiki/car.md"])[1]
    assert "Tire rotation" in section and "Oil and filter change" in section
    assert "Wiper blades" not in section and "| Oil change |" not in section
    assert event_path(drop.id) not in tree
    assert tree["wiki/home.md"] == (root / "wiki/home.md").read_text()  # unaffected


def test_moved_event_updates_both_subjects(make_repo, registry, builtin_packs):
    ev = make_event(subject="car", summary="Moved", sources=[RAW_REF])
    root = make_repo(subjects=registry.subjects, events=[ev], raw=[f"{H}.pdf"])
    cs = Changeset(events=[ev.model_copy(update={"subject": "home"})])
    tree = planned_tree(root, cs, registry, builtin_packs)
    assert "Moved" in split_page(tree["wiki/home.md"])[1]
    assert split_page(tree["wiki/car.md"])[1] == "\n_No events yet._\n"


def test_pending_subject_gets_no_template_page(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(new_subjects=[NewSubject(subject=MIDAS)])
    tree = planned_tree(root, cs, registry, builtin_packs)
    assert "wiki/midas.md" not in tree
    assert "midas" in planned_registry(registry, cs)


def test_accepted_subject_page_edit_wins_over_template(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    page = f"# Midas\n\nOur muffler shop.\n\n{START}\n{END}\n"
    cs = Changeset(new_subjects=[NewSubject(subject=MIDAS, decision="accept")],
                   page_edits=[PageEdit(path="wiki/midas.md", base_sha256=None, content=page)])
    tree = planned_tree(root, cs, registry, builtin_packs)
    assert "Our muffler shop." in tree["wiki/midas.md"]
    assert "_No events yet._" in tree["wiki/midas.md"]


# -------------------------------------------------------- decisions and rename


def _house_cs():
    house = Subject(id="new-house", type="home.property", name="New House")
    boiler = Subject(id="boiler", type="home.appliance", name="Boiler", parent="new-house")
    return Changeset(
        new_subjects=[NewSubject(subject=house), NewSubject(subject=boiler)],
        events=[make_event(subject="new-house", sources=[RAW_REF]),
                make_event(subject="boiler", sources=[RAW_REF])],
        page_edits=[
            PageEdit(path="wiki/new-house.md", base_sha256=None,
                     content=f"# New House\n{START}\n{END}\n"),
            PageEdit(path="wiki/new-house/boiler.md", base_sha256=None,
                     content=f"# Boiler\n{START}\n{END}\n"),
            PageEdit(path="wiki/topics/heat.md", base_sha256=None, content="# Heat\n"),
        ],
    )


def test_rename_new_subject(registry, builtin_packs):
    cs = _house_cs()
    out = cs.rename_new_subject("new-house", "Home", taken=set(), registry=registry,
                                packs=builtin_packs)
    assert out is not cs and cs.new_subjects[0].subject.id == "new-house"  # pure
    house, boiler = (ns.subject for ns in out.new_subjects)
    assert (house.id, house.name) == ("home-2", "Home")
    assert boiler.parent == "home-2"
    assert [e.subject for e in out.events] == ["home-2", "boiler"]
    assert [p.path for p in out.page_edits] == [
        "wiki/home-2.md", "wiki/home-2/boiler.md", "wiki/topics/heat.md"]


def test_rename_avoids_other_new_ids(registry, builtin_packs):
    cs = _house_cs()
    out = cs.rename_new_subject("new-house", "Boiler", set(), registry, builtin_packs)
    assert out.new_subjects[0].subject.id == "boiler-2"


def test_rename_rewrites_reference_fields(registry, builtin_packs):
    cs = Changeset(new_subjects=[NewSubject(subject=MIDAS)],
                   events=[oil_change(fields={"shop": "midas"})])
    out = cs.rename_new_subject("midas", "Midas Muffler", set(), registry, builtin_packs)
    assert out.events[0].fields["shop"] == "midas-muffler"


def test_apply_decisions_match(make_repo, registry, builtin_packs):
    cs = _house_cs()
    cs.new_subjects[0].decision = "match"
    cs.new_subjects[0].match_to = "home"
    cs.new_subjects[1].decision = "accept"
    out = cs.apply_subject_decisions(registry, builtin_packs)
    assert [ns.subject.id for ns in out.new_subjects] == ["boiler"]
    assert out.new_subjects[0].subject.parent == "home"
    assert [e.subject for e in out.events] == ["home", "boiler"]
    assert [p.path for p in out.page_edits] == ["wiki/home/boiler.md", "wiki/topics/heat.md"]
    assert out.undecided_subjects() == []

    root = make_repo(subjects=registry.subjects, raw=[f"{H}.pdf"])
    assert approval_errors(root, cs, registry, builtin_packs) == []


def test_approval_errors_reports_undecided(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(new_subjects=[NewSubject(subject=MIDAS)])
    assert run_checks(root, cs, registry, builtin_packs) == []
    assert [ns.subject.id for ns in cs.undecided_subjects()] == ["midas"]
    errors = approval_errors(root, cs, registry, builtin_packs)
    assert codes(errors) == ["undecided_subject"]
    assert "midas" in errors[0].message


@pytest.mark.parametrize("bad", ["../x", "a/b", "", ".", "..", ".hidden", "a\\b"])
def test_raw_file_names_are_safe(bad):
    with pytest.raises(ValueError):
        RawFile(hash=H, ext="pdf", staged_name=bad)


# ------------------------------------------------------------ fix round 1


def test_decide_returns_the_decided_changeset(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects, raw=[f"{H}.pdf"])
    cs = Changeset(
        new_subjects=[NewSubject(subject=MIDAS, decision="match", match_to="joes-garage")],
        events=[oil_change(fields={"shop": "midas"})],
        page_edits=[PageEdit(path="wiki/midas.md", base_sha256=None,
                             content=f"# Midas\n{START}\n{END}\n")],
    )
    decided, errors = decide(root, cs, registry, builtin_packs)
    assert errors == []
    assert decided.new_subjects == [] and decided.page_edits == []
    assert decided.events[0].fields["shop"] == "joes-garage"
    assert cs.events[0].fields["shop"] == "midas"  # input untouched


def test_rename_never_moves_committed_page_edits(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    clash = Subject(id="car", type="vehicle.vehicle", name="Car")
    committed_edit = edit(root, "wiki/car.md", (root / "wiki/car.md").read_text() + "More.\n")
    cs = Changeset(new_subjects=[NewSubject(subject=clash)], page_edits=[committed_edit])
    out = cs.rename_new_subject("car", "Second Car", set(), registry, builtin_packs)
    assert out.new_subjects[0].subject.id == "second-car"
    assert [p.path for p in out.page_edits] == ["wiki/car.md"]


def test_nested_matches_land_under_the_final_parent(registry_with_furnace, builtin_packs):
    house = Subject(id="new-house", type="home.property", name="New House")
    boiler = Subject(id="boiler", type="home.appliance", name="Boiler", parent="new-house")
    valve = Subject(id="valve", type="home.appliance", name="Valve", parent="boiler")
    cs = Changeset(
        new_subjects=[NewSubject(subject=house, decision="match", match_to="home"),
                      NewSubject(subject=boiler, decision="match", match_to="furnace"),
                      NewSubject(subject=valve, decision="accept")],
        page_edits=[
            PageEdit(path="wiki/new-house/boiler.md", base_sha256=None, content="x"),
            PageEdit(path="wiki/new-house/boiler/valve.md", base_sha256=None, content="y"),
        ],
    )
    # the order of the matches must not matter
    for case in (cs, cs.model_copy(update={"new_subjects": cs.new_subjects[::-1]})):
        out = case.apply_subject_decisions(registry_with_furnace, builtin_packs)
        assert [ns.subject.id for ns in out.new_subjects] == ["valve"]
        assert out.new_subjects[0].subject.parent == "furnace"
        assert [p.path for p in out.page_edits] == ["wiki/home/furnace/valve.md"]


def test_rename_never_produces_reserved_id(registry, builtin_packs):
    cs = Changeset(new_subjects=[NewSubject(subject=MIDAS)])
    out = cs.rename_new_subject("midas", "Topics", set(), registry, builtin_packs)
    assert out.new_subjects[0].subject.id == "topics-2"


def test_planned_registry_order_matches_checks(make_repo, registry, builtin_packs):
    # a child listed before its parent: both paths build the registry parents first
    house = Subject(id="new-house", type="home.property", name="New House")
    boiler = Subject(id="boiler", type="home.appliance", name="Boiler", parent="new-house")
    cs = Changeset(new_subjects=[NewSubject(subject=boiler, decision="accept"),
                                 NewSubject(subject=house, decision="accept")])
    reg = planned_registry(registry, cs)
    assert reg.page_path("boiler") == "wiki/new-house/boiler.md"
    root = make_repo(subjects=registry.subjects)
    assert run_checks(root, cs, registry, builtin_packs) == []
    tree = planned_tree(root, cs, registry, builtin_packs)
    assert "wiki/new-house/boiler.md" in tree


@pytest.mark.parametrize("bad", ["../../wiki/car", "x", "/etc/passwd"])
def test_removed_event_ids_must_be_ulids(bad):
    with pytest.raises(ValueError):
        Changeset(removed_events=[bad])


@pytest.mark.parametrize("path", ["wiki/topics/../../.git/config", "/etc/passwd",
                                  "wiki/../../outside.md"])
@pytest.mark.parametrize("base", [None, "0" * 64])
def test_unsafe_page_paths_are_rejected(make_repo, registry, builtin_packs, path, base):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(page_edits=[PageEdit(path=path, base_sha256=base, content="x")])
    errors = run_checks(root, cs, registry, builtin_packs)
    assert set(codes(errors)) <= {"page_count", "stale"}
    assert any(e.code == "page_count" and "not a valid page path" in e.message
               for e in errors)


def test_rename_retitles_the_new_page_heading(registry, builtin_packs):
    out = _house_cs().rename_new_subject("new-house", "Home", set(), registry, builtin_packs)
    pages = {p.path: p.content for p in out.page_edits}
    assert pages["wiki/home-2.md"].startswith("# Home\n")
    assert pages["wiki/home-2/boiler.md"].startswith("# Boiler\n")  # others untouched
    cs = _house_cs()
    cs.page_edits[0].content = f"# Our place\n{START}\n{END}\n"  # a custom title is kept
    out = cs.rename_new_subject("new-house", "Home", set(), registry, builtin_packs)
    assert out.page_edits[0].content.startswith("# Our place\n")


# ------------------------------------------------------------ hand edits


def test_planned_tree_applies_subject_update(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    renamed = registry.get("car").model_copy(update={"name": "Old car", "aliases": ["Car"]})
    cs = Changeset(subject_updates=[renamed])
    reg = planned_registry(registry, cs)
    assert reg.get("car").name == "Old car"
    assert reg.get("home") == registry.get("home")
    tree = planned_tree(root, cs, registry, builtin_packs)
    assert "Old car" in tree["subjects/subjects.yaml"]


def test_planned_registry_skips_update_of_unknown_subject(registry):
    ghost = Subject(id="ghost", type="vehicle.vehicle", name="Ghost")
    assert "ghost" not in planned_registry(registry, Changeset(subject_updates=[ghost]))


def test_planned_tree_drops_removed_page(make_repo, registry, builtin_packs):
    pages = {"wiki/topics/old.md": "# Old\n", **{
        registry.page_path(s.id): subject_page(s.name) for s in registry.subjects}}
    root = make_repo(subjects=registry.subjects, pages=pages)
    gone = PageRemoval(path="wiki/topics/old.md", base_sha256=sha("# Old\n"))
    tree = planned_tree(root, Changeset(removed_pages=[gone]), registry, builtin_packs)
    assert "wiki/topics/old.md" not in tree
    assert "wiki/car.md" in tree


def _upd(registry, sid, **kw):
    return registry.get(sid).model_copy(update=kw)


def _errs(root, cs, registry, packs, code):
    return [e for e in run_checks(root, cs, registry, packs) if e.code == code]


def test_invalid_subject_update_of_unknown_id(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    ghost = Subject(id="ghost", type="vehicle.vehicle", name="Ghost")
    errs = _errs(root, Changeset(subject_updates=[ghost]), registry, builtin_packs,
                 "invalid_subject")
    assert errs and "ghost" in errs[0].message


@pytest.mark.parametrize("change", [{"type": "vehicle.shop"}, {"parent": "home"}])
def test_invalid_subject_update_changes_type_or_parent(make_repo, registry, builtin_packs,
                                                       change):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(subject_updates=[_upd(registry, "car", **change)])
    assert _errs(root, cs, registry, builtin_packs, "invalid_subject")


def test_invalid_subject_update_with_bad_fields(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(subject_updates=[_upd(registry, "home", fields={"year_built": "old"})])
    assert _errs(root, cs, registry, builtin_packs, "invalid_subject")


def test_archive_only_update_skips_field_validation(make_repo, builtin_packs):
    home = Subject(id="home", type="home.property", name="Home", fields={"year_built": "old"})
    reg = Registry([home])
    root = make_repo(subjects=reg.subjects)
    cs = Changeset(subject_updates=[home.model_copy(update={"archived": True,
                                                            "name": "Old home"})])
    assert run_checks(root, cs, reg, builtin_packs) == []


def test_invalid_subject_two_updates_one_id(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(subject_updates=[_upd(registry, "car", name="A"),
                                    _upd(registry, "car", name="B")])
    assert _errs(root, cs, registry, builtin_packs, "invalid_subject")


def test_invalid_subject_update_id_is_a_new_subject(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    cs = Changeset(subject_updates=[_upd(registry, "car", name="A")],
                   new_subjects=[NewSubject(subject=Subject(id="car", type="vehicle.vehicle",
                                                            name="Car"), decision="accept")])
    assert any("car" in e.message for e in
               _errs(root, cs, registry, builtin_packs, "invalid_subject"))


def test_stale_event_base(make_repo, registry, builtin_packs):
    ev = oil_change()
    root = make_repo(subjects=registry.subjects, events=[ev], raw=[f"{H}.pdf"])
    changed = ev.model_copy(update={"summary": "Oil and filter"})
    good = sha(dump_event(ev))
    assert run_checks(root, Changeset(events=[changed], event_bases={ev.id: good}),
                      registry, builtin_packs) == []
    errs = _errs(root, Changeset(events=[changed], event_bases={ev.id: "0" * 64}),
                 registry, builtin_packs, "stale")
    assert [e.path for e in errs] == [event_path(ev.id)]


def test_stale_event_base_of_missing_event(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    ev = oil_change()
    cs = Changeset(removed_events=[ev.id], event_bases={ev.id: "0" * 64})
    assert _errs(root, cs, registry, builtin_packs, "stale")


def test_stale_subject_base(make_repo, registry, builtin_packs):
    root = make_repo(subjects=registry.subjects)
    upd = _upd(registry, "car", name="Old car")
    ok = Changeset(subject_updates=[upd],
                   subject_bases={"car": subject_sha256(registry.get("car"))})
    assert run_checks(root, ok, registry, builtin_packs) == []
    bad = Changeset(subject_updates=[upd], subject_bases={"car": "0" * 64})
    errs = _errs(root, bad, registry, builtin_packs, "stale")
    assert [e.path for e in errs] == ["subjects/subjects.yaml"]


def _topic_repo(make_repo, registry, extra=None):
    pages = {"wiki/topics/old.md": "# Old\n",
             **{registry.page_path(s.id): subject_page(s.name) for s in registry.subjects},
             **(extra or {})}
    return make_repo(subjects=registry.subjects, pages=pages)


def test_stale_removed_page(make_repo, registry, builtin_packs):
    root = _topic_repo(make_repo, registry)
    good = PageRemoval(path="wiki/topics/old.md", base_sha256=sha("# Old\n"))
    assert run_checks(root, Changeset(removed_pages=[good]), registry, builtin_packs) == []
    changed = PageRemoval(path="wiki/topics/old.md", base_sha256="0" * 64)
    assert _errs(root, Changeset(removed_pages=[changed]), registry, builtin_packs, "stale")
    missing = PageRemoval(path="wiki/topics/nope.md", base_sha256="0" * 64)
    assert _errs(root, Changeset(removed_pages=[missing]), registry, builtin_packs, "stale")


def test_page_count_removed_page_outside_topics(make_repo, registry, builtin_packs):
    root = _topic_repo(make_repo, registry)
    rp = PageRemoval(path="wiki/car.md", base_sha256=sha((root / "wiki/car.md").read_text()))
    assert _errs(root, Changeset(removed_pages=[rp]), registry, builtin_packs, "page_count")


def test_page_count_removed_page_also_edited(make_repo, registry, builtin_packs):
    root = _topic_repo(make_repo, registry)
    rp = PageRemoval(path="wiki/topics/old.md", base_sha256=sha("# Old\n"))
    cs = Changeset(removed_pages=[rp], page_edits=[edit(root, "wiki/topics/old.md", "# New\n")])
    assert _errs(root, cs, registry, builtin_packs, "page_count")


def test_broken_link_to_removed_page(make_repo, registry, builtin_packs):
    car = subject_page("Car", "See [old](topics/old.md).")
    root = _topic_repo(make_repo, registry, {"wiki/car.md": car})
    rp = PageRemoval(path="wiki/topics/old.md", base_sha256=sha("# Old\n"))
    errs = _errs(root, Changeset(removed_pages=[rp]), registry, builtin_packs, "broken_link")
    assert [e.path for e in errs] == ["wiki/car.md"]
    assert "wiki/topics/old.md" in errs[0].message and "deletes" in errs[0].message


def test_archived_parent_for_committed_child(make_repo, registry_with_furnace, builtin_packs):
    reg = registry_with_furnace
    root = make_repo(subjects=reg.subjects)
    cs = Changeset(subject_updates=[_upd(reg, "home", archived=True)])
    errs = _errs(root, cs, reg, builtin_packs, "archived_parent")
    assert errs and "furnace" in errs[0].message
    both = Changeset(subject_updates=[_upd(reg, "home", archived=True),
                                      _upd(reg, "furnace", archived=True,
                                           archived_with="home")])
    assert run_checks(root, both, reg, builtin_packs) == []


def test_archived_parent_for_new_subject(make_repo, registry, builtin_packs):
    reg = Registry([_upd(registry, "home", archived=True) if s.id == "home" else s
                    for s in registry.subjects])
    root = make_repo(subjects=reg.subjects)
    new = Subject(id="boiler", type="home.appliance", name="Boiler", parent="home")
    cs = Changeset(new_subjects=[NewSubject(subject=new, decision="accept")])
    assert _errs(root, cs, reg, builtin_packs, "archived_parent")


def test_removal_ignores_old_broken_links_elsewhere(make_repo, registry, builtin_packs):
    home = subject_page("Home", "See [gone](topics/never-existed.md).")
    root = _topic_repo(make_repo, registry, {"wiki/home.md": home})
    rp = PageRemoval(path="wiki/topics/old.md", base_sha256=sha("# Old\n"))
    assert run_checks(root, Changeset(removed_pages=[rp]), registry, builtin_packs) == []
