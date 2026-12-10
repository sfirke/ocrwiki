"""Site-wide page bits: the nav and error pages."""

from __future__ import annotations

HTML = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


def test_nav_has_no_settings_link_yet(client_logged_in):
    assert 'href="/settings"' not in client_logged_in.get("/").text


def test_browser_404_is_an_html_page(client_logged_in):
    r = client_logged_in.get("/no/such/page", headers=HTML)
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert "<h1>Not Found</h1>" in r.text and 'href="/"' in r.text


def test_route_404_detail_is_shown(client_logged_in):
    r = client_logged_in.get("/review/999", headers=HTML)
    assert r.status_code == 404 and "No such proposal" in r.text


def test_htmx_404_is_plain_text(client_logged_in):
    r = client_logged_in.get("/review/999", headers={"HX-Request": "true", **HTML})
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text == "No such proposal"


def test_non_browser_404_stays_json(client_logged_in):
    r = client_logged_in.get("/no/such/page", headers={"Accept": "application/json"})
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_405_keeps_allow_header(client_logged_in):
    r = client_logged_in.get("/review/1/approve", headers=HTML)
    assert r.status_code == 405 and "POST" in r.headers["allow"]
