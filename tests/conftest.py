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
