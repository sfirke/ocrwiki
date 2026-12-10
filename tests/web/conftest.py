"""Fixtures for web tests: an app over a temp DATA_DIR with a FakeProvider.

``client`` is a fresh install (no user yet); ``client_logged_in`` has finished setup
and is signed in; ``csrf`` is its session CSRF token. Helpers (``csrf_token``,
``prelogin_token``, ``do_setup``...) live in ``webutil``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from webutil import csrf_token, do_setup, make_settings, new_setup_token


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
