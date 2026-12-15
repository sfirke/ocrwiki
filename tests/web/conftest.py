"""Fixtures for web tests: an app over a temp DATA_DIR with a FakeProvider.

``client`` is a fresh install (no user yet); ``client_logged_in`` has finished setup
and is signed in; ``csrf`` is its session CSRF token. Helpers (``csrf_token``,
``prelogin_token``, ``do_setup``...) live in ``webutil``.
"""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient
from webutil import (
    FURNACE_PAGE,
    HASH,
    NOTE_ID,
    PDF,
    csrf_token,
    do_setup,
    make_settings,
    new_setup_token,
    seed_event,
)

from ocrwiki.core.model import Subject, dump_event, event_path
from ocrwiki.core.registry import Registry


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path / "data")


@pytest.fixture
def client(settings, fake_provider):
    from ocrwiki.web.app import create_app

    app = create_app(settings, provider_factory=lambda: fake_provider)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def setup_token(client) -> str:
    return new_setup_token(client)


@pytest.fixture
def client_logged_in(client, setup_token):
    r = do_setup(client, setup_token)
    assert r.status_code == 303, r.text
    return client


@pytest.fixture
def csrf(client_logged_in) -> str:
    return csrf_token(client_logged_in)


@pytest.fixture
def client_with_data(client_logged_in):
    web = client_logged_in
    ctx = web.app.state.ocr.ctx
    root = ctx.root
    reg = Registry([
        Subject(id="house", type="home.property", name="House"),
        Subject(id="furnace", type="home.appliance", name="Furnace", parent="house",
                aliases=["boiler"]),
    ])
    (root / "subjects").mkdir(exist_ok=True)
    (root / "subjects" / "subjects.yaml").write_text(reg.dump())
    (root / "wiki" / "house").mkdir(parents=True, exist_ok=True)
    (root / "wiki" / "topics").mkdir(exist_ok=True)
    (root / "wiki" / "house.md").write_text(
        "# House\n\n<!-- ledger:start -->\n_No events yet._\n<!-- ledger:end -->\n")
    (root / "wiki" / "house" / "furnace.md").write_text(FURNACE_PAGE)
    (root / "wiki" / "topics" / "heating.md").write_text("# Heating\n\nAbout heating.\n")
    (root / "raw" / "notes").mkdir(parents=True, exist_ok=True)
    (root / "raw" / f"{HASH}.pdf").write_bytes(PDF)
    (root / "raw" / "notes" / f"{NOTE_ID}.md").write_text("<script>alert(1)</script>\nnote\n")
    (root / "ledger" / "events").mkdir(parents=True, exist_ok=True)
    events = [
        seed_event(date=date(2026, 3, 1), summary="Tune-up"),
        seed_event(date=date(2026, 5, 1), summary="Filter swap",
               fields={"cost": {"amount": "49.99", "currency": "USD"}}),
    ]
    for e in events:
        (root / event_path(e.id)).write_text(dump_event(e))
    ctx.index.rebuild(root, ctx.packs)
    ctx.repo.commit_all("seed <b>data</b>", "Tester <tester@example.com>")
    web.root = root
    return web


@pytest.fixture
def client_with_vendor_event(client_with_data):
    """client_with_data plus a contractor (Acme Heating) and a furnace repair it did."""
    from webutil import add_subjects

    web = client_with_data
    ctx = web.app.state.ocr.ctx
    e = seed_event(date=date(2026, 6, 1), kind="home.repair", summary="New igniter",
                   fields={"contractor": "acme", "cost": {"amount": "80.00", "currency": "USD"}})
    (ctx.root / event_path(e.id)).write_text(dump_event(e))
    add_subjects(web, Subject(id="acme", type="home.contractor", name="Acme Heating"))
    return web
