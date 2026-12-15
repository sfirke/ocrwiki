"""The home page (top-level subjects as cards) and type pictures."""

from __future__ import annotations

import pytest

from ocrwiki.web.app import STATIC_DIR
from ocrwiki.web.routes.files import FILE_CSP

FOLDER = STATIC_DIR / "pictures" / "folder.svg"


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
