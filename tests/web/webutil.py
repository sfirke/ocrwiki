"""Helpers for web tests (shared by tests/web/conftest.py and the test modules)."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from ocrwiki.config import load_settings

SECRET_KEY = "test-secret-key-7f3c9a1e5b"
API_KEY = "sk-ant-test-api-key-2d8e6b4f"
USERNAME = "admin"
PASSWORD = "correct horse battery"

_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def make_settings(data_dir, insecure: bool = True):
    env = {"SECRET_KEY": SECRET_KEY, "ANTHROPIC_API_KEY": API_KEY, "DATA_DIR": str(data_dir)}
    if insecure:
        env["OCRWIKI_INSECURE_COOKIES"] = "1"
    return load_settings(env)


def form_token(html: str) -> str:
    m = _CSRF_RE.search(html)
    assert m, "no csrf_token field in page"
    return m.group(1)


def csrf_token(client: TestClient) -> str:
    """The session CSRF token of a signed-in client (from the nav's logout form)."""
    r = client.get("/")
    assert r.status_code == 200, r.status_code
    return form_token(r.text)


def prelogin_token(client: TestClient, path: str) -> str:
    r = client.get(path)
    assert r.status_code == 200, r.status_code
    return form_token(r.text)


def new_setup_token(client: TestClient) -> str:
    from ocrwiki.auth import ensure_setup_token

    token = ensure_setup_token(client.app.state.ocr.db)
    assert token
    return token


def do_setup(client: TestClient, token: str, packs=("home", "vehicle"), **overrides):
    data = {
        "csrf_token": prelogin_token(client, "/setup"),
        "token": token,
        "username": USERNAME,
        "password": PASSWORD,
        "password_confirm": PASSWORD,
        "packs": list(packs),
    }
    data.update(overrides)
    return client.post("/setup", data=data, follow_redirects=False)


# -- seeded data (client_with_data) ------------------------------------------------
HASH = "ab" * 32
NOTE_ID = "01HZX3Q9V5K2M8N4P6R7S9T0WA"
PDF = b"%PDF-1.4 test\n"
FURNACE_PAGE = f"""# Furnace

See the [house](../house.md), the [invoice](../../raw/{HASH}.pdf) and
the [note](../../raw/notes/{NOTE_ID}.md), or the [topic](../topics/heating.md).

<!-- ledger:start -->
_No events yet._
<!-- ledger:end -->
"""


def seed_event(**kw):
    from helpers import make_event

    base = dict(subject="furnace", kind="home.service", category="home.hvac",
                sources=[f"sha256:{HASH}"],
                fields={"cost": {"amount": "120.00", "currency": "USD"}})
    base.update(kw)
    return make_event(**base)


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
