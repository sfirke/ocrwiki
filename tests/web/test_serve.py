import uvicorn
from fastapi import FastAPI

from ocrwiki import cli


def test_serve_runs_uvicorn_with_one_worker(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    assert cli.main(["serve"]) == 0
    app, kw = calls[0]
    assert isinstance(app, FastAPI)
    assert kw == {"host": "0.0.0.0", "port": 8000, "workers": 1, "proxy_headers": True,
                  "forwarded_allow_ips": "127.0.0.1"}


def test_serve_uses_forwarded_allow_ips(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "172.18.0.1")
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    assert cli.main(["serve"]) == 0
    assert calls[0]["forwarded_allow_ips"] == "172.18.0.1"


def test_serve_without_secret_key_fails(monkeypatch, capsys):
    monkeypatch.delenv("SECRET_KEY", raising=False)
    assert cli.main(["serve"]) == 1
    assert "SECRET_KEY" in capsys.readouterr().err
