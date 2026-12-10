from pathlib import Path

import pytest

from ocrwiki.core.model import Subject
from ocrwiki.core.registry import Registry
from ocrwiki.packs.loader import BUILTIN_PACKS_DIR, PackSet

FIXTURE_PACKS = Path(__file__).parent / "fixtures" / "packs"


@pytest.fixture(autouse=True)
def isolated_git_config(tmp_path_factory, monkeypatch):
    """Every test runs git with an empty global config and no system config."""
    empty = tmp_path_factory.mktemp("gitcfg") / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def builtin_packs() -> PackSet:
    packs, errors = PackSet.load(BUILTIN_PACKS_DIR)
    assert errors == []
    return packs


@pytest.fixture
def garden_packs() -> PackSet:
    packs, errors = PackSet.load(FIXTURE_PACKS)
    assert errors == []
    return packs


@pytest.fixture
def registry() -> Registry:
    return Registry([
        Subject(id="car", type="vehicle.vehicle", name="Car"),
        Subject(id="joes-garage", type="vehicle.shop", name="Joe's Garage"),
        Subject(id="home", type="home.property", name="Home"),
    ])


@pytest.fixture
def registry_with_furnace(registry) -> Registry:
    return Registry([
        *registry.subjects,
        Subject(id="furnace", type="home.appliance", name="Furnace", parent="home"),
    ])


@pytest.fixture
def pdf_bytes() -> bytes:
    """A small PDF with a text layer (enough text that extraction skips vision)."""
    import io

    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 750, "Seed shop receipt - carrot seeds 5 g, basil seeds 2 g, total 7.40 USD")
    c.save()
    return buf.getvalue()


@pytest.fixture
def fake_provider():
    from ocrwiki.ai.provider import FakeProvider

    return FakeProvider([])


@pytest.fixture
def app(tmp_path, garden_packs, fake_provider):
    """An AppState over the garden data repo (no git), a migrated app.db and a
    FakeProvider (``fake_provider``; tests append to its ``script``)."""
    from helpers import garden_ctx

    from ocrwiki.appdb import AppDB
    from ocrwiki.state import AppState

    ctx, _ = garden_ctx(tmp_path / "data", garden_packs)
    db = AppDB(ctx.settings.app_db_path)
    db.migrate()
    yield AppState(settings=ctx.settings, db=db, ctx=ctx, provider_factory=lambda: fake_provider)
    db.close()
