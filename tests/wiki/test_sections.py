from datetime import date

import pytest
from helpers import make_event

from ocrwiki.core.model import Subject
from ocrwiki.wiki.sections import (
    END,
    START,
    SectionError,
    collapse_section,
    format_money,
    render_ledger_section,
    replace_section,
    restore_section,
    section_unchanged,
    split_page,
)

CAR = Subject(id="car", type="vehicle.vehicle", name="Car")
H = "a" * 64
NOTE = "note:" + "0" * 26


def cost(amount, cur="USD"):
    return {"cost": {"amount": amount, "currency": cur}}


def test_replace_section_keeps_narrative():
    page = "# Car\n\nStory.\n\n<!-- ledger:start -->\nold\n<!-- ledger:end -->\n\nMore."
    out = replace_section(page, "new")
    assert out.startswith("# Car\n\nStory.") and "new" in out
    assert "old" not in out and out.endswith("More.")
    assert out == "# Car\n\nStory.\n\n<!-- ledger:start -->\nnew\n<!-- ledger:end -->\n\nMore."


def test_split_page_parts():
    before, inside, after = split_page(f"a\n{START}\nx\n{END}\nb")
    assert (before, inside, after) == ("a\n", "\nx\n", "\nb")


@pytest.mark.parametrize("page", [
    "no markers",
    f"{START}\nonly start",
    f"only end\n{END}",
    f"{START}\n{START}\n{END}",
    f"{START}\n{END}\n{END}",
    f"{END}\n{START}",
])
def test_bad_markers_raise(page):
    with pytest.raises(SectionError):
        split_page(page)
    with pytest.raises(SectionError):
        replace_section(page, "x")


def test_section_unchanged():
    a = f"x\n{START}\nsame\n{END}\ny"
    assert section_unchanged(a, f"different narrative\n{START}\nsame\n{END}")
    assert not section_unchanged(a, f"x\n{START}\nother\n{END}\ny")


def test_empty_events():
    assert render_ledger_section(CAR, [], "wiki/car.md", None, {}) == "_No events yet._"


def test_section_source_links_are_relative(builtin_packs):
    ref = "sha256:" + H
    md = render_ledger_section(CAR, [make_event(sources=[ref])], "wiki/car.md",
                               builtin_packs, {ref: H + ".pdf"})
    assert f"[source](../raw/{H}.pdf)" in md


def test_nested_page_and_note_links(builtin_packs):
    ref = "sha256:" + H
    e = make_event(sources=[ref, NOTE])
    md = render_ledger_section(CAR, [e], "wiki/home/hvac/furnace.md", builtin_packs,
                               {ref: H + ".pdf", NOTE: f"notes/{'0' * 26}.md"})
    assert f"[source](../../../raw/{H}.pdf)" in md
    assert f"[note](../../../raw/notes/{'0' * 26}.md)" in md


def test_missing_raw_name_is_plain_text(builtin_packs):
    ref = "sha256:" + H
    md = render_ledger_section(CAR, [make_event(sources=[ref])], "wiki/car.md", builtin_packs, {})
    assert ref in md and "](" not in md.split("| --- |")[1]


def test_totals_amounts_and_last_lines(builtin_packs):
    events = [
        make_event(kind="vehicle.service", date=date(2026, 1, 5), summary="Oil",
                   fields=cost("12.00")),
        make_event(kind="vehicle.service", date=date(2026, 3, 1), summary="Brakes",
                   fields=cost("100.505")),
        make_event(kind="vehicle.service", date=date(2026, 2, 1), summary="Trip",
                   fields=cost("5", "EUR")),
        make_event(kind="note", date=date(2026, 2, 2), summary="Hello"),
    ]
    md = render_ledger_section(CAR, events, "wiki/car.md", builtin_packs, {})
    assert "Last event: 2026-03-01 — Brakes" in md
    assert "Last Service: 2026-03-01" in md
    assert "Last Note: 2026-02-02" in md
    assert md.index("Last Note") < md.index("Last Service")
    assert "Total: 5.00 EUR" in md and "Total: $112.51" in md
    assert md.index("Total: 5.00 EUR") < md.index("Total: $")  # sorted by currency code
    rows = [ln for ln in md.splitlines() if ln.startswith("| 2026")]
    assert [r.split(" | ")[0] for r in rows] == [
        "| 2026-03-01", "| 2026-02-02", "| 2026-02-01", "| 2026-01-05"]
    assert "| $12.00 |" in md and "| 5.00 EUR |" in md


def test_summary_is_escaped_in_cells(builtin_packs):
    e = make_event(summary="a | b\nc\r\nd")
    md = render_ledger_section(CAR, [e], "wiki/car.md", builtin_packs, {})
    assert "a \\| b c d" in md
    assert len([ln for ln in md.splitlines() if ln.startswith("| 2026")]) == 1
    assert "Last event: 2026-01-02 — a | b c d" in md


def test_deterministic_and_order_independent(builtin_packs):
    evs = [make_event(date=date(2026, 1, 2), summary=s, fields={}) for s in "abc"]
    one = render_ledger_section(CAR, evs, "wiki/car.md", builtin_packs, {})
    two = render_ledger_section(CAR, list(reversed(evs)), "wiki/car.md", builtin_packs, {})
    assert one == two == render_ledger_section(CAR, evs, "wiki/car.md", builtin_packs, {})


def test_format_money():
    assert format_money(1200, "USD") == "$12.00"
    assert format_money(1200, "EUR") == "12.00 EUR"
    assert format_money(-5, "USD") == "-$0.05"
    assert format_money(123456789, "USD") == "$1,234,567.89"
    assert format_money(124000, "EUR") == "1,240.00 EUR"
    assert format_money(-100000, "USD") == "-$1,000.00"


def test_summary_cannot_inject_markers(builtin_packs):
    evil = "evil <!-- ledger:end --> tail <!-- ledger:start -->"
    e = make_event(summary=evil, kind="evil <!-- ledger:end -->")
    page = f"# T\n\n{START}\nold\n{END}\n"
    for _ in range(2):
        inside = render_ledger_section(CAR, [e], "wiki/car.md", builtin_packs, {})
        assert "<!--" not in inside
        page = replace_section(page, inside)
        assert split_page(page)[0] == "# T\n\n"


def test_huge_amount_is_ignored(builtin_packs):
    e = make_event(kind="vehicle.service", fields=cost("9" * 40))
    md = render_ledger_section(CAR, [e], "wiki/car.md", builtin_packs, {})
    assert "Total" not in md


PAGE = f"# Car\n\nHi\n\n{START}\n- Last event: x\n\n| a |\n{END}\n\nAfter\n"


def test_collapse_empties_the_section():
    assert collapse_section(PAGE) == f"# Car\n\nHi\n\n{START}\n{END}\n\nAfter\n"


def test_collapse_then_restore_is_identity():
    assert restore_section(collapse_section(PAGE), PAGE) == PAGE


def test_restore_keeps_edits_outside_the_markers():
    edited = collapse_section(PAGE).replace("Hi", "Hello")
    assert restore_section(edited, PAGE) == PAGE.replace("Hi", "Hello")


def test_restore_leaves_typed_section_for_the_check():
    edited = collapse_section(PAGE).replace(f"{START}\n", f"{START}\nmine\n")
    assert restore_section(edited, PAGE) == edited


def test_restore_leaves_broken_markers_for_the_check():
    edited = collapse_section(PAGE).replace(END, "")
    assert restore_section(edited, PAGE) == edited


def test_collapse_without_markers_is_noop():
    assert collapse_section("# Topic\n") == "# Topic\n"
    assert restore_section("# Topic 2\n", "# Topic\n") == "# Topic 2\n"
