import json
import logging
import subprocess

import pytest
from fastapi.testclient import TestClient
from webutil import (
    API_KEY,
    PASSWORD,
    SECRET_KEY,
    USERNAME,
    csrf_token,
    do_setup,
    make_settings,
    new_setup_token,
    prelogin_token,
)

from ocrwiki.index import Index
from ocrwiki.web.app import create_app


def _login(client, username=USERNAME, password=PASSWORD, token=None):
    data = {"username": username, "password": password,
            "csrf_token": token or prelogin_token(client, "/login")}
    return client.post("/login", data=data, follow_redirects=False)


def _logout(client):
    r = client.post("/logout", data={"csrf_token": csrf_token(client)}, follow_redirects=False)
    assert r.status_code == 303
    return r


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          check=True).stdout


# -- first run / setup ------------------------------------------------------------------
def test_first_visit_redirects_to_setup(client):
    assert client.get("/", follow_redirects=False).headers["location"] == "/setup"


def test_htmx_request_gets_hx_redirect(client):
    r = client.get("/", headers={"HX-Request": "true"}, follow_redirects=False)
    assert r.headers["HX-Redirect"] == "/setup"
    assert "location" not in r.headers


def test_startup_logs_setup_token(settings, fake_provider, caplog):
    caplog.set_level(logging.WARNING)
    with TestClient(create_app(settings, provider_factory=lambda: fake_provider)):
        pass
    lines = [r.getMessage() for r in caplog.records if "Setup token:" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].endswith("  (open /setup)")


def test_setup_page_offers_builtin_packs_checked(client):
    html = client.get("/setup").text
    for name in ("home", "vehicle"):
        assert f'name="packs" value="{name}" checked' in html


def test_setup_with_token_creates_admin_and_enables_packs(client, setup_token, settings):
    r = do_setup(client, setup_token)
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    root = settings.data_dir
    for name in ("home", "vehicle"):
        assert (root / "packs" / name / "pack.yaml").is_file()
        assert _git(root, "ls-files", f"packs/{name}/pack.yaml").strip()
    assert _git(root, "status", "--porcelain") == ""
    log = _git(root, "log", "--format=%an <%ae>|%s")
    assert f"{USERNAME} <{USERNAME}@ocrwiki.local>|Enable pack home" in log
    # packs were reloaded, so the running app knows them
    assert set(client.app.state.ocr.ctx.packs.packs) == {"home", "vehicle"}
    # and the new admin is signed in
    assert client.get("/", follow_redirects=False).status_code == 200


def test_setup_only_checked_packs(client, setup_token, settings):
    assert do_setup(client, setup_token, packs=["home"]).status_code == 303
    assert (settings.data_dir / "packs" / "home").is_dir()
    assert not (settings.data_dir / "packs" / "vehicle").exists()


def test_setup_wrong_token_fails(client, setup_token):
    r = do_setup(client, "not-the-token")
    assert r.status_code == 400
    assert "Invalid or already used setup token" in r.text
    assert client.app.state.ocr.db.user_count() == 0


def test_setup_password_mismatch(client, setup_token):
    r = do_setup(client, setup_token, password_confirm=PASSWORD + "x")
    assert r.status_code == 400
    assert "Passwords do not match" in r.text
    assert client.app.state.ocr.db.user_count() == 0


def test_setup_short_password(client, setup_token):
    r = do_setup(client, setup_token, password="short", password_confirm="short")
    assert r.status_code == 400
    assert "at least 12 characters" in r.text


def test_setup_closed_after_first_user(client_logged_in):
    assert client_logged_in.get("/setup").status_code == 404
    _logout(client_logged_in)
    assert client_logged_in.get("/setup").status_code == 404
    token = prelogin_token(client_logged_in, "/login")
    r = client_logged_in.post("/setup", data={"csrf_token": token, "token": "x",
                                              "username": "eve", "password": PASSWORD,
                                              "password_confirm": PASSWORD})
    assert r.status_code == 404
    assert client_logged_in.app.state.ocr.db.user_count() == 1


# -- CSRF ---------------------------------------------------------------------------------
def test_post_without_csrf_is_403(client_logged_in):
    assert client_logged_in.post("/logout").status_code == 403


def test_post_with_wrong_csrf_is_403(client_logged_in):
    r = client_logged_in.post("/logout", data={"csrf_token": "nope"})
    assert r.status_code == 403


def test_csrf_header_accepted(client_logged_in, csrf):
    r = client_logged_in.post("/logout", headers={"X-CSRF-Token": csrf},
                              follow_redirects=False)
    assert r.status_code == 303


def test_body_has_hx_headers_with_csrf(client_logged_in, csrf):
    html = client_logged_in.get("/").text
    attr = html.split("hx-headers='", 1)[1].split("'", 1)[0]
    assert json.loads(attr) == {"X-CSRF-Token": csrf}


def test_setup_without_prelogin_token_is_403(client, setup_token):
    r = do_setup(client, setup_token, csrf_token="forged")
    assert r.status_code == 403
    assert client.app.state.ocr.db.user_count() == 0


def test_login_csrf_blocked(client_logged_in):
    _logout(client_logged_in)
    # no form token at all
    r = client_logged_in.post("/login", data={"username": USERNAME, "password": PASSWORD})
    assert r.status_code == 403
    # a token whose cookie is missing (a cross-site form cannot set our cookie)
    token = prelogin_token(client_logged_in, "/login")
    client_logged_in.cookies.delete("ocrwiki_prelogin")
    assert _login(client_logged_in, token=token).status_code == 403


def test_prelogin_token_must_be_signed(client_logged_in):
    _logout(client_logged_in)
    client_logged_in.cookies.set("ocrwiki_prelogin", "abc.def")
    assert _login(client_logged_in, token="abc.def").status_code == 403


# -- login / logout -------------------------------------------------------------------
def test_login_and_logout(client_logged_in):
    _logout(client_logged_in)
    assert client_logged_in.get("/", follow_redirects=False).headers["location"] == "/login"
    r = _login(client_logged_in)
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    assert client_logged_in.get("/").status_code == 200


def test_logout_deletes_server_session(client_logged_in):
    old = client_logged_in.cookies.get("ocrwiki_session")
    _logout(client_logged_in)
    client_logged_in.cookies.set("ocrwiki_session", old)
    assert client_logged_in.get("/", follow_redirects=False).headers["location"] == "/login"


def test_login_rotates_session(client_logged_in):
    old = client_logged_in.cookies.get("ocrwiki_session")
    client_logged_in.cookies.delete("ocrwiki_session")
    token = prelogin_token(client_logged_in, "/login")
    client_logged_in.cookies.set("ocrwiki_session", old)
    r = _login(client_logged_in, token=token)  # the old session ends, a new one starts
    assert r.status_code == 303
    new = r.cookies.get("ocrwiki_session")
    assert new and new != old
    client_logged_in.cookies.clear()
    client_logged_in.cookies.set("ocrwiki_session", old)
    assert client_logged_in.get("/", follow_redirects=False).status_code == 303


@pytest.mark.parametrize("username", [USERNAME, "nobody"])
def test_bad_login_is_generic(client_logged_in, username):
    _logout(client_logged_in)
    r = _login(client_logged_in, username=username, password="wrong password!!")
    assert r.status_code == 401
    assert "Invalid username or password" in r.text
    assert "ocrwiki_session" not in r.headers.get("set-cookie", "")


def test_login_rate_limited(client_logged_in):
    _logout(client_logged_in)
    for _ in range(5):
        assert _login(client_logged_in, password="wrong password!!").status_code == 401
    r = _login(client_logged_in)  # even the right password is refused now
    assert r.status_code == 429
    assert "Too many attempts, try again in 15 minutes" in r.text


def test_login_success_resets_limiter(client_logged_in):
    _logout(client_logged_in)
    for _ in range(4):
        _login(client_logged_in, password="wrong password!!")
    assert _login(client_logged_in).status_code == 303
    _logout(client_logged_in)
    for _ in range(4):
        assert _login(client_logged_in, password="wrong password!!").status_code == 401
    assert _login(client_logged_in).status_code == 303


def test_login_page_redirects_to_setup_before_first_user(client):
    assert client.get("/login", follow_redirects=False).headers["location"] == "/setup"


# -- cookies ----------------------------------------------------------------------------
def test_cookie_flags(tmp_path, fake_provider):
    settings = make_settings(tmp_path / "data", insecure=False)
    app = create_app(settings, provider_factory=lambda: fake_provider)
    with TestClient(app, base_url="https://testserver") as client:
        page = client.get("/setup")
        pre = page.headers["set-cookie"]
        assert pre.startswith("__Host-ocrwiki_prelogin=")
        assert "Secure" in pre and "Path=/" in pre and "Domain" not in pre
        r = do_setup(client, new_setup_token(client))
        assert r.status_code == 303
        cookie = next(v for k, v in r.headers.multi_items()
                      if k == "set-cookie" and v.startswith("ocrwiki_session="))
        assert "Secure" in cookie
        assert "HttpOnly" in cookie
        assert "SameSite=lax" in cookie
        assert "Path=/" in cookie
        assert "Max-Age=2592000" in cookie


def test_insecure_cookies_drop_secure(client, setup_token):
    r = do_setup(client, setup_token)
    cookie = next(v for k, v in r.headers.multi_items()
                  if k == "set-cookie" and v.startswith("ocrwiki_session="))
    assert "Secure" not in cookie
    assert "HttpOnly" in cookie


# -- pages, banners, headers ------------------------------------------------------------
def test_home_has_nav(client_logged_in):
    html = client_logged_in.get("/").text
    for label in ("Ingest", "Review", "Subjects", "Ledger", "Log out"):
        assert label in html
    assert 'src="/static/htmx.min.js"' in html
    assert 'href="/static/app.css"' in html
    assert "pico" not in html


def test_review_count_in_nav(client_logged_in):
    db = client_logged_in.app.state.ocr.db
    db.create_proposal(title="a", status="ready")
    db.create_proposal(title="b", status="ready")
    db.create_proposal(title="c", status="working")
    assert "Review (2)" in client_logged_in.get("/").text


def test_banner_no_remote(client_logged_in):
    assert "Not backed up: set DATA_REMOTE" in client_logged_in.get("/").text


def test_banner_last_push_failed(client_logged_in):
    db = client_logged_in.app.state.ocr.db
    db.meta_set("last_push", json.dumps({"ok": False, "error": "<b>denied</b>",
                                         "at": "2026-12-10T00:00:00+00:00"}))
    html = client_logged_in.get("/").text
    assert "Last push failed: &lt;b&gt;denied&lt;/b&gt;" in html
    db.meta_set("last_push", json.dumps({"ok": True, "error": None, "at": "x"}))
    assert "Last push failed" not in client_logged_in.get("/").text
    db.meta_set("last_push", "not json")
    assert client_logged_in.get("/").status_code == 200


def test_banner_pack_errors(client_logged_in, settings, csrf):
    (settings.data_dir / "packs" / "home" / "pack.yaml").write_text("name: home\n: [\n")
    from ocrwiki.web.deps import reload_packs

    reload_packs(client_logged_in.app)
    html = client_logged_in.get("/").text
    assert "pack &#39;home&#39;" in html or "pack 'home'" in html


def test_static_assets_served(client):
    js = client.get("/static/htmx.min.js")
    assert js.status_code == 200
    assert js.text.startswith("/* htmx 2.0.")
    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/review.css").status_code == 200
    font = client.get("/static/fonts/XCharter-Roman.woff2")
    assert font.status_code == 200 and font.content[:4] == b"wOF2"


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.text == "ok"


def test_security_headers(client):
    for path in ("/healthz", "/setup", "/static/app.css", "/"):
        h = client.get(path, follow_redirects=False).headers
        assert h["X-Content-Type-Options"] == "nosniff"
        assert h["Referrer-Policy"] == "same-origin"
        assert h["X-Frame-Options"] == "DENY"
        csp = h["Content-Security-Policy"]
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "'unsafe-inline'" not in csp


def test_no_inline_script_or_style(client_logged_in):
    pages = [client_logged_in.get("/").text]
    _logout(client_logged_in)
    pages.append(client_logged_in.get("/login").text)
    for html in pages:
        assert "<script>" not in html and "<style" not in html
        assert " style=" not in html and "hx-on" not in html and " onclick" not in html
    assert '"includeIndicatorStyles": false' in pages[0]


def test_no_secret_in_html(client, setup_token, settings):
    assert settings.secret_key == SECRET_KEY and settings.anthropic_api_key == API_KEY
    bodies = [client.get("/setup").text]
    assert do_setup(client, setup_token).status_code == 303
    client_logged_in = client
    bodies += [client_logged_in.get(p).text for p in ("/", "/healthz")]
    _logout(client_logged_in)
    bodies += [client_logged_in.get(p).text for p in ("/login",)]
    bad = _login(client_logged_in, password="wrong password!!")
    bodies.append(bad.text)
    for body in bodies:
        assert SECRET_KEY not in body
        assert API_KEY not in body


# -- startup ------------------------------------------------------------------------------
def test_corrupt_index_db_is_rebuilt(settings, fake_provider):
    settings.state_dir.mkdir(parents=True)
    settings.index_db_path.write_bytes(b"this is not a sqlite database at all" * 200)
    with TestClient(create_app(settings, provider_factory=lambda: fake_provider)) as c:
        assert c.get("/healthz").status_code == 200
    assert Index(settings.index_db_path).subjects() == []


def test_shutdown_stops_runner(settings, fake_provider):
    app = create_app(settings, provider_factory=lambda: fake_provider)
    with TestClient(app):
        assert app.state.runner._task is not None
    assert app.state.runner._task is None


# -- fix round 1 ------------------------------------------------------------------------
def test_login_rate_limit_survives_rotating_forwarded_for(settings, fake_provider):
    """A spoofed X-Forwarded-For per attempt still hits the per-username cap."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    app = create_app(settings, provider_factory=lambda: fake_provider)
    with TestClient(ProxyHeadersMiddleware(app, trusted_hosts="*")) as c:
        from ocrwiki.auth import ensure_setup_token

        token = ensure_setup_token(app.state.ocr.db)
        assert do_setup(c, token).status_code == 303
        _logout(c)
        for i in range(25):
            data = {"username": USERNAME, "password": "wrong password!!",
                    "csrf_token": prelogin_token(c, "/login")}
            r = c.post("/login", data=data, headers={"X-Forwarded-For": f"10.0.0.{i}"},
                       follow_redirects=False)
            assert r.status_code == 401, i
        data = {"username": USERNAME, "password": PASSWORD,
                "csrf_token": prelogin_token(c, "/login")}
        r = c.post("/login", data=data, headers={"X-Forwarded-For": "10.0.1.1"},
                   follow_redirects=False)
        assert r.status_code == 429
        assert "Too many attempts, try again in 15 minutes" in r.text


def test_unsafe_request_without_session_fails_closed(client, setup_token):
    hits = []
    client.app.post("/probe")(lambda: hits.append(1) or "changed")
    r = client.post("/probe", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    r = client.post("/probe", headers={"HX-Request": "true"}, follow_redirects=False)
    assert r.headers["HX-Redirect"] == "/setup"
    assert do_setup(client, setup_token).status_code == 303
    _logout(client)
    r = client.post("/probe", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert hits == []


def test_prelogin_token_expires(client_logged_in, monkeypatch):
    import time

    from ocrwiki.web import deps

    _logout(client_logged_in)
    token = prelogin_token(client_logged_in, "/login")
    monkeypatch.setattr(deps, "_now", lambda: time.time() + 3601)
    assert _login(client_logged_in, token=token).status_code == 403


def test_csrf_failure_is_html_page(client_logged_in):
    r = client_logged_in.post("/logout")
    assert r.status_code == 403
    assert r.headers["content-type"].startswith("text/html")
    assert "<html" in r.text and "CSRF" in r.text
    r = client_logged_in.post("/logout", headers={"HX-Request": "true"})
    assert r.status_code == 403
    assert r.headers["content-type"].startswith("text/plain")


def test_record_push_redacts_credentials(client):
    from ocrwiki.web.deps import last_push, record_push

    db = client.app.state.ocr.db
    record_push(db, False, "fatal: unable to access 'https://sam:s3cr3t@example.com/r.git'")
    got = last_push(db)
    assert got["ok"] is False and "s3cr3t" not in got["error"] and "sam:" not in got["error"]
    assert got["at"]


def test_setup_pack_failure_is_shown(client, setup_token, monkeypatch):
    from ocrwiki.packs.manage import PackError
    from ocrwiki.web.routes import auth as auth_routes

    real = auth_routes.enable_pack

    def flaky(repo, name, author):
        if name == "vehicle":
            raise PackError("disk full")
        return real(repo, name, author)

    monkeypatch.setattr(auth_routes, "enable_pack", flaky)
    assert do_setup(client, setup_token).status_code == 303
    html = client.get("/").text
    assert "Could not enable pack vehicle: disk full" in html
    assert "Could not enable pack" not in client.get("/").text  # shown once
