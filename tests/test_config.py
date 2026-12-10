from pathlib import Path

import pytest

from ocrwiki.config import ConfigError, load_settings


def test_defaults():
    s = load_settings({"SECRET_KEY": "x"})
    assert s.extract_model == "claude-haiku-5-5"
    assert s.write_model == "claude-sonnet-5-5"
    assert s.data_dir == Path("/data")
    assert s.app_db_path == Path("/data/.ocrwiki/app.db")
    assert s.index_db_path == Path("/data/.ocrwiki/index.db")
    assert s.staging_dir == Path("/data/.ocrwiki/staging")
    assert s.state_dir == Path("/data/.ocrwiki")
    assert s.data_remote is None and s.insecure_cookies is False
    assert s.anthropic_api_key is None


def test_missing_secret_key_raises():
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        load_settings({})


def test_empty_secret_key_raises():
    with pytest.raises(ConfigError, match="SECRET_KEY"):
        load_settings({"SECRET_KEY": ""})


def test_overrides():
    s = load_settings(
        {
            "SECRET_KEY": "x",
            "ANTHROPIC_API_KEY": "k",
            "EXTRACT_MODEL": "m1",
            "WRITE_MODEL": "m2",
            "DATA_DIR": "/tmp/d",
            "DATA_REMOTE": "git@example.com:a/b.git",
            "OCRWIKI_INSECURE_COOKIES": "1",
        }
    )
    assert s.anthropic_api_key == "k"
    assert (s.extract_model, s.write_model) == ("m1", "m2")
    assert s.data_dir == Path("/tmp/d")
    assert s.data_remote == "git@example.com:a/b.git"
    assert s.insecure_cookies is True


@pytest.mark.parametrize("value", ["true", "0", "yes", ""])
def test_insecure_cookies_only_for_exactly_one(value):
    s = load_settings({"SECRET_KEY": "x", "OCRWIKI_INSECURE_COOKIES": value})
    assert s.insecure_cookies is False


def test_forwarded_allow_ips_defaults_to_localhost():
    assert load_settings({"SECRET_KEY": "k"}).forwarded_allow_ips == "127.0.0.1"
    env = {"SECRET_KEY": "k", "FORWARDED_ALLOW_IPS": "10.0.0.2,10.0.0.3"}
    assert load_settings(env).forwarded_allow_ips == "10.0.0.2,10.0.0.3"
