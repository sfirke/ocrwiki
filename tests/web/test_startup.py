"""App startup: crash recovery runs before the index is rebuilt, and an index that
cannot be rebuilt never stops the app from starting."""

from __future__ import annotations

import json
import logging
from datetime import date

from fastapi.testclient import TestClient
from helpers import make_event

from ocrwiki.core.model import dump_event, event_path
from ocrwiki.datarepo.git import GitRepo
from ocrwiki.index import Index
from ocrwiki.proposals.apply import MARKER_NAME
from ocrwiki.web.app import create_app


def _start(settings, fake_provider) -> TestClient:
    return TestClient(create_app(settings, provider_factory=lambda: fake_provider))


def test_interrupted_apply_is_rolled_back_before_the_index_is_built(settings, fake_provider):
    with _start(settings, fake_provider):
        pass  # bootstrap the data repo
    root = settings.data_dir
    head = GitRepo(root).head()
    # a crash after the first write of an approval: marker + half-written event file
    e = make_event(subject="car", kind="note", date=date(2026, 3, 1),
                   summary="Zanzibar halfwritten")
    path = root / event_path(e.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_event(e))
    marker = settings.state_dir / MARKER_NAME
    marker.write_text(json.dumps({"head": head, "staged": [], "tag": None}))

    with _start(settings, fake_provider) as c:
        idx = c.app.state.ocr.ctx.index
        assert idx.search("Zanzibar") == []
    assert not path.exists() and not marker.exists()


def test_startup_survives_an_index_that_cannot_be_built(settings, fake_provider,
                                                        monkeypatch, caplog):
    calls = []

    def broken(self, root, packs):
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(Index, "rebuild", broken)
    caplog.set_level(logging.WARNING)
    with _start(settings, fake_provider) as c:
        assert c.get("/healthz").status_code == 200
        assert len(calls) == 2  # tried, deleted index.db, tried once more
        assert c.app.state.index_errors
        assert "boom" in caplog.text
        assert c.app.state.ocr.ctx.index.search("anything") == []  # an empty index


def test_index_error_banner(client_logged_in):
    client_logged_in.app.state.index_errors = ["Index could not be built: boom"]
    assert "Index could not be built: boom" in client_logged_in.get("/").text
