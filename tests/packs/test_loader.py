import re
import shutil
from pathlib import Path

import pytest
from helpers import make_event

from ocrwiki.core.model import Subject
from ocrwiki.packs.loader import _SOURCE_PATTERN, BUILTIN_PACKS_DIR, PackError, PackSet, load_pack


def copy_builtins(dest):
    for d in BUILTIN_PACKS_DIR.iterdir():
        if d.is_dir():
            shutil.copytree(d, dest / d.name)


def test_builtin_packs_load_clean(tmp_path):
    copy_builtins(tmp_path)
    (tmp_path / ".gitkeep").write_text("")
    (tmp_path / "empty").mkdir()
    packs, errors = PackSet.load(tmp_path)
    assert errors == []
    assert packs.event_kind("vehicle.service").amount_field == "cost"
    assert set(packs.packs) == {"home", "vehicle"}


def test_builtin_content_matches_spec(builtin_packs):
    home, vehicle = builtin_packs.packs["home"], builtin_packs.packs["vehicle"]
    assert set(home.subject_types) == {"property", "system", "appliance", "structure"}
    assert set(home.contact_types) == {"contractor"}
    assert len(home.categories) == 15 and len(vehicle.categories) == 14
    assert set(vehicle.event_kinds) == {"service", "repair", "upgrade", "inspection", "incident",
                                        "quote", "fuel-or-charge", "reading", "bill"}
    assert builtin_packs.event_kind("home.incident").fields["properties"]["severity"]["enum"] == [
        "low", "medium", "high"]
    assert builtin_packs.event_kind("note").fields["properties"] == {}
    assert builtin_packs.subject_type("vehicle.shop").is_contact


def test_money_field_validates(builtin_packs, registry):
    e = make_event(kind="vehicle.service", fields={"cost": {"amount": "49.99", "currency": "USD"}})
    assert builtin_packs.validate_event(e, registry) == []
    bad = make_event(kind="vehicle.service", fields={"cost": 49.99})
    assert builtin_packs.validate_event(bad, registry)
    bad = make_event(kind="vehicle.service",
                     fields={"cost": {"amount": "1.234", "currency": "USD"}})
    assert builtin_packs.validate_event(bad, registry)


def test_quantity_and_date(builtin_packs, registry):
    ok = make_event(kind="vehicle.service", fields={
        "odometer": {"value": 12000, "unit": "mi"}, "next_due": "2027-01-01"})
    assert builtin_packs.validate_event(ok, registry) == []
    bad = make_event(kind="vehicle.service", fields={
        "odometer": {"value": 12000, "unit": "parsec"}, "next_due": "soon"})
    msgs = builtin_packs.validate_event(bad, registry)
    assert any(m.startswith("fields.odometer.unit") for m in msgs)
    assert any(m.startswith("fields.next_due") for m in msgs)


def test_reference_must_match_type(builtin_packs, registry_with_furnace):
    e = make_event(kind="vehicle.service", fields={"shop": "furnace"})
    msgs = builtin_packs.validate_event(e, registry_with_furnace)
    assert msgs == ["fields.shop: subject 'furnace' is type home.appliance, expected vehicle.shop"]
    ok = make_event(kind="vehicle.service", fields={"shop": "joes-garage"})
    assert builtin_packs.validate_event(ok, registry_with_furnace) == []
    missing = make_event(kind="vehicle.service", fields={"shop": "nope"})
    assert any("nope" in m for m in builtin_packs.validate_event(missing, registry_with_furnace))


def test_other_event_errors(builtin_packs, registry):
    assert any(m.startswith("kind") for m in
               builtin_packs.validate_event(make_event(kind="vehicle.nope"), registry))
    assert any(m.startswith("subject") for m in
               builtin_packs.validate_event(make_event(subject="ghost"), registry))
    assert any(m.startswith("category") for m in
               builtin_packs.validate_event(make_event(category="vehicle.nope"), registry))
    assert builtin_packs.validate_event(make_event(category="vehicle.oil"), registry) == []
    msgs = builtin_packs.validate_event(
        make_event(kind="vehicle.service", fields={"bogus": 1}), registry)
    assert msgs == ["fields.bogus: unknown field"]
    assert builtin_packs.validate_event(make_event(fields={"x": 1}), registry)  # note: no fields


def test_validate_subject(builtin_packs, registry):
    ok = Subject(id="c", type="vehicle.vehicle", name="C", fields={"subtype": "car"})
    assert builtin_packs.validate_subject(ok) == []
    assert builtin_packs.validate_subject(
        Subject(id="c", type="vehicle.vehicle", name="C", fields={"subtype": "boat"}))
    assert builtin_packs.validate_subject(
        Subject(id="c", type="vehicle.vehicle", name="C", fields={"zzz": 1}))
    assert builtin_packs.validate_subject(Subject(id="c", type="nope.nope", name="C"))


def test_broken_pack_reported_not_loaded(tmp_path):
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad/pack.yaml").write_text("name: bad\nevent_kinds: 3\n")
    packs, errors = PackSet.load(tmp_path)
    assert errors[0].pack == "bad" and "bad" not in packs.packs


def test_name_must_match_directory(tmp_path):
    (tmp_path / "foo").mkdir()
    (tmp_path / "foo/pack.yaml").write_text("name: other\n")
    packs, errors = PackSet.load(tmp_path)
    assert [e.pack for e in errors] == ["foo"] and not packs.packs


def test_template_must_have_ledger_markers(tmp_path):
    copy_builtins(tmp_path)
    t = tmp_path / "vehicle/templates/vehicle.md"
    t.write_text("# {{name}}\n<!-- ledger:start -->\n")
    with pytest.raises(PackError, match="ledger:end"):
        load_pack(tmp_path / "vehicle")
    t.write_text("# {{name}}\nfoo <!-- ledger:start --> <!-- ledger:end -->\n")
    with pytest.raises(PackError):
        load_pack(tmp_path / "vehicle")


def test_reference_to_unknown_type_rejected(tmp_path):
    (tmp_path / "p/templates").mkdir(parents=True)
    (tmp_path / "p/pack.yaml").write_text(
        "name: p\nevent_kinds:\n  k:\n    fields:\n"
        "      r: {x-type: reference, subject_type: p.missing}\n")
    with pytest.raises(PackError, match="p.missing"):
        load_pack(tmp_path / "p")


def test_garden_pack_loads(garden_packs, registry):
    assert set(garden_packs.packs) == {"garden"}
    assert garden_packs.subject_type("garden.bed")
    harvest = garden_packs.event_kind("garden.harvest")
    assert harvest.fields["properties"]["weight"]["properties"]["unit"]["enum"] == ["g", "kg"]
    assert garden_packs.event_kind("garden.planting")
    assert set(garden_packs.event_kinds()) == {"garden.planting", "garden.harvest"}


def test_listings_skip_hidden_but_lookup_works(tmp_path):
    copy_builtins(tmp_path)
    y = tmp_path / "home/pack.yaml"
    y.write_text(y.read_text() + "hidden: true\n")
    packs, errors = PackSet.load(tmp_path)
    assert errors == []
    assert all(q.startswith("vehicle.") for q in packs.subject_types())
    assert all(q.startswith("vehicle.") for q in packs.event_kinds())
    assert all(q.startswith("vehicle.") for q in packs.categories())
    assert packs.event_kind("home.repair") is not None
    assert "home" not in packs.prompt_text().replace("household", "")


def test_from_packs_and_templates(builtin_packs):
    ps = PackSet.from_packs(list(builtin_packs.packs.values()))
    assert set(ps.packs) == {"home", "vehicle"}
    subj = Subject(id="f", type="home.appliance", name="Furnace")
    page = ps.render_template("home.appliance", subj)
    assert page.startswith("# Furnace\n") and "{{name}}" not in page
    assert "<!-- ledger:start -->\n<!-- ledger:end -->" in page
    with pytest.raises(KeyError):
        ps.template_for("nope.nope")


def test_prompt_text(builtin_packs):
    text = builtin_packs.prompt_text()
    assert "`vehicle.service`" in text and "cost (money)" in text
    assert "`home.hvac`" in text and "Extraction hints" in text


def test_builtin_dir_is_inside_package():
    import ocrwiki

    assert BUILTIN_PACKS_DIR.is_relative_to(__import__("pathlib").Path(ocrwiki.__file__).parent)
    assert (BUILTIN_PACKS_DIR / "AGENTS.md").is_file()


@pytest.mark.parametrize("cost", [
    {"amount": "49.99\n", "currency": "USD"},
    {"amount": "\u0661\u0662", "currency": "USD"},
    {"amount": "49.99", "currency": "USD\n"},
])
def test_money_rejects_newline_and_unicode_digits(builtin_packs, registry, cost):
    e = make_event(kind="vehicle.service", fields={"cost": cost})
    assert builtin_packs.validate_event(e, registry)


def test_source_pattern_rejects_trailing_newline():
    ref = "note:" + "0" * 26
    assert re.search(_SOURCE_PATTERN, ref)
    assert not re.search(_SOURCE_PATTERN, ref + "\n")


@pytest.mark.parametrize("amount,ok", [
    ("999999999999", True), ("-999999999999.5", True), ("9999999999999", False),
    ("99999999999999999999", False),
])
def test_money_amount_is_capped_at_twelve_digits(builtin_packs, registry, amount, ok):
    e = make_event(kind="vehicle.service",
                   fields={"cost": {"amount": amount, "currency": "USD"}})
    assert (builtin_packs.validate_event(e, registry) == []) is ok


# -- type pictures -----------------------------------------------------------------
FIXTURE_PACKS = Path(__file__).parent.parent / "fixtures" / "packs"
GOOD_SVG = b"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'></svg>"


def garden_with_picture(tmp_path, rel="pictures/bed.svg", content=GOOD_SVG):
    dest = tmp_path / "garden"
    shutil.copytree(FIXTURE_PACKS / "garden", dest)
    yaml_path = dest / "pack.yaml"
    yaml_path.write_text(yaml_path.read_text().replace(
        "    template: templates/bed.md\n",
        f"    template: templates/bed.md\n    picture: {rel}\n"))
    if content is not None:
        target = (dest / rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return dest


def test_builtin_pictures(builtin_packs):
    for q in ("home.property", "vehicle.vehicle"):
        assert builtin_packs.subject_type(q).picture.lstrip().startswith(b"<svg")
    assert builtin_packs.subject_type("home.system").picture is None


def test_picture_loaded(tmp_path):
    pack = load_pack(garden_with_picture(tmp_path))
    assert pack.subject_types["bed"].picture == GOOD_SVG


@pytest.mark.parametrize("content", [
    None,
    b"not xml",
    b"<html></html>",
    b"<svg xmlns='http://www.w3.org/2000/svg'>" + b" " * (64 * 1024) + b"</svg>",
])
def test_picture_rejected(tmp_path, content):
    with pytest.raises(PackError, match="picture"):
        load_pack(garden_with_picture(tmp_path, content=content))


def test_picture_must_be_svg_file(tmp_path):
    with pytest.raises(PackError, match="picture"):
        load_pack(garden_with_picture(tmp_path, rel="pictures/bed.png"))


def test_picture_path_cannot_escape_pack(tmp_path):
    (tmp_path / "outside.svg").write_bytes(GOOD_SVG)
    with pytest.raises(PackError, match="escapes"):
        load_pack(garden_with_picture(tmp_path, rel="../outside.svg", content=None))


def test_vendor_refs(builtin_packs):
    assert builtin_packs.vendor_refs("home.repair", {"contractor": "acme", "cost": {}}) == ["acme"]
    assert builtin_packs.vendor_refs("vehicle.service", {"shop": "dt"}) == ["dt"]
    assert builtin_packs.vendor_refs("home.repair", {}) == []
    assert builtin_packs.vendor_refs("home.repair", {"contractor": 3}) == []
    assert builtin_packs.vendor_refs("nope.kind", {"contractor": "acme"}) == []
    assert builtin_packs.vendor_refs("note", {}) == []
