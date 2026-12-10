import pytest
from gitutil import run_git

from ocrwiki.config import load_settings
from ocrwiki.datarepo.bootstrap import bootstrap


@pytest.fixture
def settings_tmp(tmp_path):
    return load_settings({"SECRET_KEY": "x", "DATA_DIR": str(tmp_path / "data")})


@pytest.fixture
def repo(settings_tmp):
    return bootstrap(settings_tmp)


@pytest.fixture
def bare_remote(tmp_path):
    path = tmp_path / "remote.git"
    run_git(tmp_path, "init", "--bare", "-b", "main", str(path))
    return path

