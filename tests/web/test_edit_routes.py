"""Hand-edit screens: page text, subject details, events, archive and topics."""

from __future__ import annotations

import hashlib
import html
import re
import subprocess

import pytest
from webutil import csrf_token

from ocrwiki.hand_edit import DIRTY, STALE
from ocrwiki.proposals.changeset import Changeset, PageEdit
from ocrwiki.wiki.sections import END, START

FURNACE = "wiki/house/furnace.md"
HEATING = "wiki/topics/heating.md"


def git(root, *args) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def head(root) -> str:
    return git(root, "rev-parse", "HEAD")


def field(page: str, name: str) -> str:
    m = re.search(rf'name="{name}" value="([^"]*)"', page)
    assert m, f"no {name} field"
    return html.unescape(m.group(1))


def textarea(page: str) -> str:
    m = re.search(r"<textarea[^>]*>\n?(.*?)</textarea>", page, re.S)
    assert m, "no textarea"
    return html.unescape(m.group(1))


@pytest.fixture
def web(client_with_data):
    client_with_data.csrf = csrf_token(client_with_data)
    return client_with_data


def post(web, url, **data):
    return web.post(url, data={"csrf_token": web.csrf, **data}, follow_redirects=False)


def open_form(web, url):
    r = web.get(url)
    assert r.status_code == 200, r.text
    return textarea(r.text), field(r.text, "base_sha256")


# ------------------------------------------------------------------ page text


def test_edit_subject_page_commits_and_keeps_section(web):
    text, base = open_form(web, "/subjects/furnace/edit")
    assert f"{START}\n{END}" in text  # the generated section is collapsed
    assert "ledger section between the markers is filled in automatically" in \
        web.get("/subjects/furnace/edit").text
    before = head(web.root)
    r = post(web, "/subjects/furnace/edit", content=text + "\nA line I wrote.\n",
             base_sha256=base)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/subjects/furnace?saved=")
    assert git(web.root, "rev-list", "--count", f"{before}..HEAD") == "1"
    assert git(web.root, "log", "-1", "--format=%s") == "Edit page: Furnace"
    page = (web.root / FURNACE).read_text()
    assert "A line I wrote." in page
    assert "Tune-up" in page.split(START)[1]  # section regenerated from the ledger
    assert "Saved as" in web.get(r.headers["location"]).text


def test_edit_topic_page_commits(web):
    text, base = open_form(web, "/edit/topic/heating")
    r = post(web, "/edit/topic/heating", content=text.replace("About heating.", "Radiators."),
             base_sha256=base)
    assert r.status_code == 303 and r.headers["location"].startswith("/topics/heating?saved=")
    assert "Radiators." in (web.root / HEATING).read_text()
    assert git(web.root, "log", "-1", "--format=%s") == "Edit page: Heating"


def test_edit_links_on_pages(web):
    assert 'href="/subjects/furnace/edit"' in web.get("/subjects/furnace").text
    assert 'href="/edit/topic/heating"' in web.get("/topics/heating").text


def test_edit_with_dirty_repo_shows_dirty_and_keeps_text(web):
    text, base = open_form(web, "/subjects/furnace/edit")
    (web.root / "wiki/house.md").write_text("# House\n\nchanged outside the app\n")
    before = head(web.root)
    r = post(web, "/subjects/furnace/edit", content=text + "\nMine.\n", base_sha256=base)
    assert r.status_code == 400
    assert html.escape(DIRTY, quote=False) in r.text or DIRTY in html.unescape(r.text)
    assert "Mine." in textarea(r.text)
    assert head(web.root) == before


def test_second_tab_gets_stale_and_keeps_text(web):
    text, base = open_form(web, "/subjects/furnace/edit")
    assert post(web, "/subjects/furnace/edit", content=text + "\nFirst.\n",
                base_sha256=base).status_code == 303
    after_first = head(web.root)
    r = post(web, "/subjects/furnace/edit", content=text + "\nSecond.\n", base_sha256=base)
    assert r.status_code == 409
    assert STALE in html.unescape(r.text)
    assert "Second." in textarea(r.text)
    assert head(web.root) == after_first


@pytest.mark.parametrize("breakage", ["deleted", "duplicated", "typed"])
def test_broken_markers_rejected(web, breakage):
    text, base = open_form(web, "/subjects/furnace/edit")
    if breakage == "deleted":
        bad = text.replace(START, "").replace(END, "")
    elif breakage == "duplicated":
        bad = text + f"\n{START}\n{END}\n"
    else:
        bad = text.replace(f"{START}\n", f"{START}\nmy own row\n")
    before = head(web.root)
    r = post(web, "/subjects/furnace/edit", content=bad, base_sha256=base)
    assert r.status_code == 400
    assert "ledger section markers" in r.text or "generated" in r.text
    assert head(web.root) == before


def test_unchanged_save_says_no_changes(web):
    text, base = open_form(web, "/subjects/furnace/edit")
    post(web, "/subjects/furnace/edit", content=text, base_sha256=base)  # syncs the section
    text, base = open_form(web, "/subjects/furnace/edit")
    before = head(web.root)
    r = post(web, "/subjects/furnace/edit", content=text, base_sha256=base)
    assert r.status_code == 303 and head(web.root) == before
    assert "No changes" in web.get(r.headers["location"]).text


def test_edit_needs_csrf(web):
    r = web.post("/subjects/furnace/edit", data={"content": "x", "base_sha256": "0" * 64})
    assert r.status_code == 403


def test_edit_unknown_subject_and_topic_traversal_404(web):
    assert web.get("/subjects/nope/edit").status_code == 404
    assert web.get("/edit/topic/..%2Fhouse").status_code == 404
    assert web.get("/edit/topic/nope").status_code == 404


def test_overlap_notice_names_ready_proposal(web):
    state = web.app.state.ocr
    other = Changeset(page_edits=[PageEdit(path=FURNACE, base_sha256=None, content="x")])
    p = state.db.create_proposal("Other", None, changeset_json=other.model_dump_json(),
                                 status="ready")
    text, base = open_form(web, "/subjects/furnace/edit")
    r = post(web, "/subjects/furnace/edit", content=text + "\nMine.\n", base_sha256=base)
    page = web.get(r.headers["location"]).text
    assert f"Proposal {p.id} also changes this; it will need a re-run." in page


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
