"""The home page (top-level subjects as cards) and type pictures."""

from __future__ import annotations

import re
from datetime import date

import pytest
from webutil import seed_event

from ocrwiki.core.model import Subject, dump_event, event_path
from ocrwiki.web.app import STATIC_DIR
from ocrwiki.web.routes.files import FILE_CSP

FOLDER = STATIC_DIR / "pictures" / "folder.svg"


def text(html: str) -> str:
    """The page's text with tags removed, for checking a facts line."""
    return re.sub(r"<[^>]+>", "", html)


# -- pictures ----------------------------------------------------------------------
def test_picture_from_pack(client_logged_in):
    r = client_logged_in.get("/pictures/home.property.svg")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["content-security-policy"] == FILE_CSP
    assert r.content.lstrip().startswith(b"<svg")
    assert r.content != FOLDER.read_bytes()


def test_picture_fallback_for_type_without_one(client_logged_in):
    folder = FOLDER.read_bytes()
    assert client_logged_in.get("/pictures/home.system.svg").content == folder
    r = client_logged_in.get("/pictures/gone.thing.svg")
    assert r.status_code == 200 and r.content == folder
    assert r.headers["content-security-policy"] == FILE_CSP


@pytest.mark.parametrize("path", ["/pictures/..%2Fapp.svg", "/pictures/A.B.svg",
                                  "/pictures/home.property.png", "/pictures/a.b.c.svg"])
def test_picture_bad_name_404(client_logged_in, path):
    assert client_logged_in.get(path).status_code == 404


def test_picture_needs_login(client):
    r = client.get("/pictures/home.property.svg", follow_redirects=False)
    assert r.status_code == 303 and b"<svg" not in r.content


# -- home page ---------------------------------------------------------------------
def add_subjects(web, *subjects):
    from ocrwiki.core.registry import Registry

    ctx = web.app.state.ocr.ctx
    path = ctx.root / "subjects" / "subjects.yaml"
    reg = Registry.load(path)
    for s in subjects:
        reg.add(s)
    path.write_text(reg.dump())
    ctx.index.rebuild(ctx.root, ctx.packs)
    ctx.repo.commit_all("add subjects", "Tester <tester@example.com>")


def test_home_cards_things_with_rolled_up_facts(client_with_data):
    html = client_with_data.get("/").text
    assert 'class="thing-card"' in html and 'href="/subjects/house"' in html
    assert 'src="/pictures/home.property.svg"' in html
    assert "2 events · last 2026-05-01 · $169.99" in text(html)
    assert '<span class="nowrap">last 2026-05-01</span>' in html
    assert 'href="/subjects/furnace"' not in html


def test_vendors_not_on_home(client_with_data):
    add_subjects(client_with_data,
                 Subject(id="acme", type="home.contractor", name="Acme Heating"))
    html = client_with_data.get("/").text
    assert "Acme Heating" not in html and "Vendors" not in html


def test_archived_root_not_shown(client_with_data):
    add_subjects(client_with_data,
                 Subject(id="old-car", type="vehicle.vehicle", name="Old car", archived=True))
    assert "Old car" not in client_with_data.get("/").text


def test_unknown_type_is_a_thing_with_fallback(client_with_data):
    add_subjects(client_with_data, Subject(id="hive", type="bees.hive", name="Hive"))
    html = client_with_data.get("/").text
    card = html[html.index('href="/subjects/hive"'):]
    assert 'src="/pictures/bees.hive.svg"' in card and "No events yet." in text(card)


def test_one_event_is_singular(client_with_data):
    add_subjects(client_with_data, Subject(id="car", type="vehicle.vehicle", name="Car"))
    web = client_with_data
    ctx = web.app.state.ocr.ctx
    e = seed_event(subject="car", kind="vehicle.reading", category=None,
                   date=date(2026, 6, 2), fields={})
    (ctx.root / event_path(e.id)).write_text(dump_event(e))
    ctx.index.rebuild(ctx.root, ctx.packs)
    html = web.get("/").text
    assert "1 event · last 2026-06-02" in text(html)
    assert "1 event · last 2026-06-02 ·" not in text(html)  # no amount, no total part


def test_facts_line_multi_currency(client_with_data):
    ctx = client_with_data.app.state.ocr.ctx
    e = seed_event(date=date(2026, 2, 1), fields={"cost": {"amount": "10.00", "currency": "CAD"}})
    (ctx.root / event_path(e.id)).write_text(dump_event(e))
    ctx.index.rebuild(ctx.root, ctx.packs)
    html = client_with_data.get("/").text
    assert "3 events · last 2026-05-01 · 10.00 CAD · $169.99" in text(html)


def test_things_sorted_by_name(client_with_data):
    add_subjects(client_with_data, Subject(id="boat", type="vehicle.vehicle", name="anchor boat"))
    html = client_with_data.get("/").text
    assert html.index('href="/subjects/boat"') < html.index('href="/subjects/house"')


def test_empty_home_points_to_ingest(client_logged_in):
    html = client_logged_in.get("/").text
    assert 'class="thing-card"' not in html
    assert 'href="/ingest"' in html[html.index("<main"):]


def test_ready_count_line(client_logged_in):
    client_logged_in.app.state.ocr.db.create_proposal(title="a", status="ready")
    html = client_logged_in.get("/").text
    assert '<span class="fact">1</span> proposal ready to file.' in html
    client_logged_in.app.state.ocr.db.create_proposal(title="b", status="ready")
    assert '<span class="fact">2</span> proposals ready to file.' in client_logged_in.get("/").text


def test_no_ready_line_when_none(client_logged_in):
    assert "ready to file" not in client_logged_in.get("/").text
