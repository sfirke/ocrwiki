import threading
from datetime import date

import pytest
from helpers import make_event

from ocrwiki.core.model import dump_event
from ocrwiki.index import Index, LedgerFilter


def money(amount, cur="USD"):
    return {"amount": amount, "currency": cur}


def write_repo(root, registry, events, pages=None, texts=None):
    (root / "subjects").mkdir(parents=True, exist_ok=True)
    (root / "subjects" / "subjects.yaml").write_text(registry.dump())
    (root / "ledger" / "events").mkdir(parents=True, exist_ok=True)
    for e in events:
        (root / "ledger" / "events" / f"{e.id}.json").write_text(dump_event(e))
    for rel, text in (pages or {}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    for h, text in (texts or {}).items():
        (root / "extracted").mkdir(exist_ok=True)
        (root / "extracted" / f"{h}.txt").write_text(text)


@pytest.fixture
def events():
    return [
        make_event(subject="car", kind="vehicle.service", date=date(2026, 3, 1),
                   summary="Oil change", fields={"cost": money("49.99")}),
        make_event(subject="car", kind="vehicle.repair", date=date(2026, 5, 1),
                   summary="Brake job", fields={"cost": money("120.00")}),
        make_event(subject="car", kind="note", date=date(2026, 4, 1), summary="Snow tires noted"),
        make_event(subject="furnace", kind="home.service", date=date(2026, 2, 1),
                   summary="Furnace tune-up", fields={"cost": money("89.50")}),
    ]


@pytest.fixture
def index_with_events(tmp_path, registry_with_furnace, builtin_packs, events):
    root = tmp_path / "repo"
    write_repo(
        root, registry_with_furnace, events,
        pages={"wiki/car.md": "# The Car\n\nTimes are good.\n"},
        texts={"b" * 64: "\n\nReceipt from Joe's Garage\nOil filter\n"},
    )
    idx = Index(tmp_path / "state" / "index.db")
    idx.rebuild(root, builtin_packs)
    return idx


def test_totals_by_currency(index_with_events):
    r = index_with_events.ledger(LedgerFilter(subject="car"))
    assert r.totals == {"USD": 4999 + 12000}


def test_descendants_included(index_with_events):
    r = index_with_events.ledger(LedgerFilter(subject="home"))
    assert [x.subject for x in r.rows] == ["furnace"]
    assert r.rows[0].subject_name == "Furnace"
    assert r.rows[0].amount_cents == 8950
    r = index_with_events.ledger(LedgerFilter(subject="home", include_descendants=False))
    assert r.rows == []


def test_sort_injection_rejected(index_with_events):
    with pytest.raises(ValueError):
        index_with_events.ledger(LedgerFilter(), sort="date; DROP TABLE events")


def test_amount_sort_nulls_last_both_directions(index_with_events):
    for desc in (True, False):
        r = index_with_events.ledger(LedgerFilter(subject="car"), sort="amount", desc=desc)
        amounts = [x.amount_cents for x in r.rows]
        assert amounts[-1] is None
        assert amounts[:2] == ([12000, 4999] if desc else [4999, 12000])


def test_filters_and_row_fields(index_with_events):
    r = index_with_events.ledger(LedgerFilter(kind="vehicle.service"))
    assert len(r.rows) == 1
    row = r.rows[0]
    assert row.kind_label == "Service" and row.currency == "USD"
    assert row.sources and row.date == "2026-03-01"
    r = index_with_events.ledger(
        LedgerFilter(subject="car", date_from=date(2026, 4, 1), date_to=date(2026, 4, 30)))
    assert [x.summary for x in r.rows] == ["Snow tires noted"]
    assert r.rows[0].kind_label == "Note" and r.rows[0].amount_cents is None


def test_events_for_not_descendants_date_desc(index_with_events):
    assert [e.date for e in index_with_events.events_for("car")] == [
        date(2026, 5, 1), date(2026, 4, 1), date(2026, 3, 1)]
    assert index_with_events.events_for("home") == []


def test_subjects(index_with_events):
    assert [s.id for s in index_with_events.subjects()] == [
        "car", "furnace", "home", "joes-garage"]


def test_search_tolerates_fts_syntax(index_with_events):
    assert isinstance(index_with_events.search('snow "tires'), list)
    assert isinstance(index_with_events.search("AND OR NEAR( * ^ -x"), list)
    assert index_with_events.search("   ") == []


def test_search_kinds_refs_titles(index_with_events):
    page = index_with_events.search("good")[0]
    assert (page.kind, page.ref, page.title) == ("page", "wiki/car.md", "The Car")
    assert "[good]" in page.snippet
    doc = index_with_events.search("filter")[0]
    assert (doc.kind, doc.ref, doc.title) == (
        "doc", "sha256:" + "b" * 64, "Receipt from Joe's Garage")
    ev = index_with_events.search("brake")[0]
    assert (ev.kind, ev.title) == ("event", "Brake job")


def test_rebuild_after_delete(tmp_path, registry_with_furnace, builtin_packs, events):
    root = tmp_path / "repo"
    write_repo(root, registry_with_furnace, events)
    idx = Index(tmp_path / "index.db")
    idx.rebuild(root, builtin_packs)
    before = idx.ledger(LedgerFilter())
    for p in tmp_path.glob("index.db*"):
        p.unlink()
    idx.rebuild(root, builtin_packs)
    assert idx.ledger(LedgerFilter()) == before
    assert len(before.rows) == 4


def test_rebuild_fresh_repo(tmp_path, builtin_packs):
    root = tmp_path / "repo"
    root.mkdir()
    idx = Index(tmp_path / "index.db")
    idx.rebuild(root, builtin_packs)
    assert idx.subjects() == []
    assert idx.ledger(LedgerFilter()).rows == []
    assert idx.search("x") == []


def test_rebuild_skips_bad_events(tmp_path, registry, builtin_packs, events, caplog):
    root = tmp_path / "repo"
    write_repo(root, registry, events[:1])
    (root / "ledger" / "events" / "broken.json").write_text("{not json")
    (root / "ledger" / "events" / "invalid.json").write_text('{"id": "x"}')
    idx = Index(tmp_path / "index.db")
    idx.rebuild(root, builtin_packs)
    assert len(idx.ledger(LedgerFilter()).rows) == 1
    assert sorted(idx.last_rebuild_errors) == [
        "ledger/events/broken.json", "ledger/events/invalid.json"]
    assert "skipping event file" in caplog.text


def test_amount_rounding_and_missing(tmp_path, registry, builtin_packs):
    root = tmp_path / "repo"
    evs = [
        make_event(subject="car", kind="vehicle.service", fields={"cost": money("0.005")}),
        make_event(subject="car", kind="vehicle.service", fields={}),
    ]
    write_repo(root, registry, evs)
    idx = Index(tmp_path / "index.db")
    idx.rebuild(root, builtin_packs)
    rows = idx.ledger(LedgerFilter(), sort="amount").rows
    assert [(r.amount_cents, r.currency) for r in rows] == [(1, "USD"), (None, None)]


def test_readers_during_rebuild(tmp_path, registry, builtin_packs, events):
    root = tmp_path / "repo"
    write_repo(root, registry, events[:3])
    idx = Index(tmp_path / "index.db")
    idx.rebuild(root, builtin_packs)
    errors = []

    def read():
        try:
            for _ in range(30):
                assert len(idx.ledger(LedgerFilter()).rows) == 3
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=read)
    t.start()
    for _ in range(10):
        idx.rebuild(root, builtin_packs)
    t.join()
    assert errors == []


def test_huge_amount_is_skipped_not_fatal(tmp_path, registry, builtin_packs):
    root = tmp_path / "repo"
    ev = make_event(subject="car", kind="vehicle.service",
                    fields={"cost": money("99999999999999999999")})
    write_repo(root, registry, [ev])
    idx = Index(tmp_path / "index.db")
    idx.rebuild(root, builtin_packs)
    [row] = idx.ledger(LedgerFilter()).rows
    assert (row.amount_cents, row.currency) == (None, None)
    assert idx.last_rebuild_errors == [f"ledger/events/{ev.id}.json"]


def test_duplicate_event_ids_keep_the_first(tmp_path, registry, builtin_packs, events):
    root = tmp_path / "repo"
    write_repo(root, registry, events[:1])
    copy = root / "ledger" / "events" / "zz-copy.json"
    copy.write_text(dump_event(events[0].model_copy(update={"summary": "Copy"})))
    idx = Index(tmp_path / "index.db")
    idx.rebuild(root, builtin_packs)
    [row] = idx.ledger(LedgerFilter()).rows
    assert row.summary == "Oil change"
    assert idx.last_rebuild_errors == ["ledger/events/zz-copy.json"]
    assert [h.ref for h in idx.search("Copy")] == []
