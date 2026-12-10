import json
import shutil

import pytest
import yaml
from gitutil import AUTHOR, run_git

from ocrwiki.packs.loader import PackSet
from ocrwiki.packs.manage import PackError, PackInUse, enable_pack, remove_pack, set_pack_hidden

pytestmark = pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs not installed")


def test_enable_pack_commits_copy(repo):
    sha = enable_pack(repo, "home", AUTHOR)
    assert sha == repo.head()
    assert (repo.path / "packs" / "home" / "pack.yaml").is_file()
    assert run_git(repo.path, "log", "-1", "--format=%s") == "Enable pack home"
    assert not repo.is_dirty()
    packs, errors = PackSet.load(repo.path / "packs")
    assert errors == [] and "home" in packs.packs


def test_enable_pack_twice_raises(repo):
    enable_pack(repo, "home", AUTHOR)
    with pytest.raises(PackError, match="already enabled"):
        enable_pack(repo, "home", AUTHOR)


def test_enable_unknown_pack_raises(repo):
    with pytest.raises(PackError):
        enable_pack(repo, "nope", AUTHOR)
    with pytest.raises(PackError):
        enable_pack(repo, "../x", AUTHOR)


def test_set_pack_hidden_round_trip(repo):
    enable_pack(repo, "home", AUTHOR)
    assert set_pack_hidden(repo, "home", True, AUTHOR) == repo.head()
    packs, _ = PackSet.load(repo.path / "packs")
    assert packs.packs["home"].hidden is True
    data = yaml.safe_load((repo.path / "packs/home/pack.yaml").read_text())
    assert data["hidden"] is True and data["name"] == "home"
    assert set_pack_hidden(repo, "home", True, AUTHOR) is None
    set_pack_hidden(repo, "home", False, AUTHOR)
    packs, _ = PackSet.load(repo.path / "packs")
    assert packs.packs["home"].hidden is False


def test_set_hidden_on_missing_pack_raises(repo):
    with pytest.raises(PackError):
        set_pack_hidden(repo, "home", True, AUTHOR)


def test_remove_unused_pack(repo):
    enable_pack(repo, "home", AUTHOR)
    remove_pack(repo, "home", AUTHOR)
    assert not (repo.path / "packs" / "home").exists()
    assert not repo.is_dirty()


def test_remove_pack_used_by_subject(repo):
    enable_pack(repo, "home", AUTHOR)
    (repo.path / "subjects/subjects.yaml").write_text(
        "subjects:\n- {id: house, type: home.property, name: House}\n")
    repo.commit_all("subject", AUTHOR)
    with pytest.raises(PackInUse):
        remove_pack(repo, "home", AUTHOR)
    assert (repo.path / "packs" / "home").exists()


@pytest.mark.parametrize("key", ["kind", "category"])
def test_remove_pack_used_by_event(repo, key):
    enable_pack(repo, "home", AUTHOR)
    ev = {"id": "E1", "subject": "house", "kind": "note", "category": None, key: "home.thing"}
    (repo.path / "ledger/events/E1.json").write_text(json.dumps(ev))
    repo.commit_all("event", AUTHOR)
    with pytest.raises(PackInUse):
        remove_pack(repo, "home", AUTHOR)
