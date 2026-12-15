"""Hand-edit screens: page text, subject details, events, archive and topics."""

from __future__ import annotations

import hashlib
import html
import re
import subprocess

import pytest
from webutil import HASH, csrf_token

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


# ------------------------------------------------------------------ subject details


def _subject(web, sid):
    from ocrwiki.core.registry import Registry

    return Registry.load(web.root / "subjects/subjects.yaml").get(sid)


def test_rename_subject_commits_alias_and_title(web):
    r = web.get("/subjects/furnace/details")
    assert r.status_code == 200
    base = field(r.text, "base_sha256")
    page = web.root / FURNACE
    r = post(web, "/subjects/furnace/details", name="Old furnace", aliases="boiler",
             base_sha256=base)
    assert r.status_code == 303, r.text
    s = _subject(web, "furnace")
    assert (s.name, s.aliases) == ("Old furnace", ["boiler", "Furnace"])
    assert page.read_text().startswith("# Old furnace\n")
    assert git(web.root, "log", "-1", "--format=%s") == "Edit subject: Old furnace"


def test_details_sets_pack_fields(web):
    base = field(web.get("/subjects/furnace/details").text, "base_sha256")
    r = post(web, "/subjects/furnace/details", name="Furnace", aliases="boiler",
             base_sha256=base, **{"field.make": "Acme", "field.installed": "2019-10-01"})
    assert r.status_code == 303, r.text
    assert _subject(web, "furnace").fields == {"make": "Acme", "installed": "2019-10-01"}


def test_details_bad_field_value_400_keeps_input(web):
    base = field(web.get("/subjects/furnace/details").text, "base_sha256")
    before = head(web.root)
    r = post(web, "/subjects/furnace/details", name="Furnace", aliases="boiler",
             base_sha256=base, **{"field.installed": "last fall"})
    assert r.status_code == 400 and "last fall" in r.text
    assert head(web.root) == before


def test_details_blank_name_400_keeps_input(web):
    base = field(web.get("/subjects/furnace/details").text, "base_sha256")
    r = post(web, "/subjects/furnace/details", name="  ", aliases="kept alias",
             base_sha256=base)
    assert r.status_code == 400
    assert "Enter a name" in r.text and "kept alias" in r.text


def test_details_stale(web):
    base = field(web.get("/subjects/furnace/details").text, "base_sha256")
    assert post(web, "/subjects/furnace/details", name="Furnace", aliases="boiler\nheater",
                base_sha256=base).status_code == 303
    r = post(web, "/subjects/furnace/details", name="Furnace", aliases="other",
             base_sha256=base)
    assert r.status_code == 409 and STALE in html.unescape(r.text)


# ------------------------------------------------------------------ events


def _events(web):
    from ocrwiki.core.model import load_event

    out = {}
    for f in (web.root / "ledger/events").glob("*.json"):
        e = load_event(f.read_text())
        out[e.summary] = (e, _sha(f))
    return out


def test_subject_page_has_editable_rows_with_sources(web):
    page = web.get("/subjects/furnace").text
    e, _ = _events(web)["Tune-up"]
    assert f'action="/subjects/furnace/event/{e.id}"' in page
    assert f'href="/subjects/furnace/event/{e.id}/remove"' in page
    assert "/files/" in page  # sources still linked


def test_edit_event_amount_from_subject_page(web):
    e, base = _events(web)["Tune-up"]
    r = post(web, f"/subjects/furnace/event/{e.id}", date="2026-03-01", summary="Tune-up",
             amount="150.00", category="home.hvac", base=base)
    assert r.status_code == 303, r.text
    assert "Total: $199.99" in web.get("/ledger").text
    assert git(web.root, "log", "-1", "--format=%s") == "Edit event: Tune-up"


def test_edit_event_field_error_400(web):
    e, base = _events(web)["Tune-up"]
    r = post(web, f"/subjects/furnace/event/{e.id}", date="March", summary="Tune-up",
             amount="120.00", category="home.hvac", base=base)
    assert r.status_code == 400 and "Enter a date as YYYY-MM-DD" in r.text


def test_remove_event_from_subject_page_keeps_raw(web):
    e, base = _events(web)["Tune-up"]
    confirm = web.get(f"/subjects/furnace/event/{e.id}/remove")
    assert confirm.status_code == 200 and "Its source document stays filed" in confirm.text
    r = post(web, f"/subjects/furnace/event/{e.id}/remove",
             base=field(confirm.text, "base"))
    assert r.status_code == 303
    assert "Tune-up" not in _events(web)
    assert (web.root / f"raw/{HASH}.pdf").is_file()
    assert git(web.root, "log", "-1", "--format=%s") == "Remove event: Tune-up"


def test_event_edit_stale(web):
    e, base = _events(web)["Tune-up"]
    path = web.root / f"ledger/events/{e.id}.json"
    path.write_text(path.read_text().replace("Tune-up", "Tune-up (fixed)"))
    web.app.state.ocr.ctx.repo.commit_all("fix outside", "Tester <tester@example.com>")
    r = post(web, f"/subjects/furnace/event/{e.id}", date="2026-03-01", summary="Mine",
             amount="120.00", category="home.hvac", base=base)
    assert r.status_code == 409 and STALE in html.unescape(r.text)


def test_event_of_other_subject_404(web):
    e, base = _events(web)["Tune-up"]
    r = post(web, f"/subjects/house/event/{e.id}", date="2026-03-01", summary="x",
             amount="", category="", base=base)
    assert r.status_code == 404


# ------------------------------------------------------------------ archive


def _bases(page: str) -> dict[str, str]:
    return {f"base-{m.group(1)}": m.group(2)
            for m in re.finditer(r'name="base-([a-z0-9-]+)" value="([0-9a-f]{64})"', page)}


def archive(web, sid):
    confirm = web.get(f"/subjects/{sid}/archive")
    assert confirm.status_code == 200
    return post(web, f"/subjects/{sid}/archive", **_bases(confirm.text))


def unarchive(web, sid):
    return post(web, f"/subjects/{sid}/unarchive", **_bases(web.get(f"/subjects/{sid}").text))


def test_archive_subtree_one_commit(web):
    confirm = web.get("/subjects/house/archive").text
    assert "Furnace" in confirm and set(_bases(confirm)) == {"base-house", "base-furnace"}
    before = head(web.root)
    r = archive(web, "house")
    assert r.status_code == 303, r.text
    assert git(web.root, "rev-list", "--count", f"{before}..HEAD") == "1"
    assert git(web.root, "log", "-1", "--format=%s") == "Archive: House"
    house, furnace = _subject(web, "house"), _subject(web, "furnace")
    assert house.archived and house.archived_with is None
    assert furnace.archived and furnace.archived_with == "house"


def test_archived_hidden_from_list_shown_with_toggle_and_search(web):
    archive(web, "house")
    page = web.get("/subjects").text
    assert 'href="/subjects/furnace"' not in page
    assert 'href="/subjects?archived=1"' in page and "Show archived (2)" in page
    shown = web.get("/subjects?archived=1").text
    assert 'href="/subjects/furnace"' in shown and "archived" in shown
    found = web.get("/subjects?q=furn").text
    assert 'href="/subjects/furnace"' in found and "archived" in found


def test_archived_subject_page_banner_and_events(web):
    archive(web, "house")
    page = web.get("/subjects/furnace").text
    assert "Archived" in page and 'action="/subjects/furnace/unarchive"' in page
    assert "Tune-up" in page and "Filter swap" in page
    assert 'href="/subjects/furnace/archive"' not in page


def test_ledger_keeps_archived_events_and_totals(web):
    archive(web, "house")
    page = web.get("/ledger").text
    assert "Total: $169.99" in page
    assert "Furnace (archived)" in page


def test_unarchive_child_under_archived_parent_refused(web):
    archive(web, "house")
    before = head(web.root)
    r = unarchive(web, "furnace")
    assert r.status_code == 400 and "Unarchive House first" in r.text
    assert head(web.root) == before


def test_unarchive_keeps_separately_archived_child(web):
    archive(web, "furnace")
    archive(web, "house")
    r = unarchive(web, "house")
    assert r.status_code == 303, r.text
    assert git(web.root, "log", "-1", "--format=%s") == "Unarchive: House"
    assert not _subject(web, "house").archived
    assert _subject(web, "furnace").archived


def test_review_marks_archived_subject(web):
    from webutil import seed_event

    archive(web, "house")
    state = web.app.state.ocr
    cs = Changeset(events=[seed_event(summary="Late bill")])
    p = state.db.create_proposal("Late bill", None, changeset_json=cs.model_dump_json(),
                                 status="ready")
    assert "Furnace (archived)" in web.get(f"/review/{p.id}").text


# ------------------------------------------------------------------ topic pages


def test_new_topic_commits_page(web):
    assert 'href="/new/topic"' in web.get("/subjects").text
    assert web.get("/new/topic").status_code == 200
    r = post(web, "/new/topic", title="Filter sizes", body="Use 16x25.")
    assert r.status_code == 303 and r.headers["location"].startswith("/topics/filter-sizes?saved=")
    assert (web.root / "wiki/topics/filter-sizes.md").read_text() == \
        "# Filter sizes\n\nUse 16x25."
    assert git(web.root, "log", "-1", "--format=%s") == "New topic: Filter sizes"
    assert "Use 16x25." in web.get("/topics/filter-sizes").text


@pytest.mark.parametrize("title, message", [
    ("???", "Use letters or digits in the title"),
    ("Heating", "A topic page with that name already exists"),
])
def test_new_topic_bad_title_keeps_input(web, title, message):
    before = head(web.root)
    r = post(web, "/new/topic", title=title, body="My body text")
    assert r.status_code == 400 and message in r.text
    assert "My body text" in r.text and html.escape(title) in r.text
    assert head(web.root) == before


def test_new_topic_titled_new_does_not_shadow_route(web):
    r = post(web, "/new/topic", title="New", body="A topic called New.")
    assert r.status_code == 303
    assert "A topic called New." in web.get("/topics/new").text
    assert web.get("/new/topic").status_code == 200


def test_delete_unlinked_topic(web):
    post(web, "/new/topic", title="Old filters", body="x")
    assert 'href="/delete/topic/old-filters"' in web.get("/topics/old-filters").text
    confirm = web.get("/delete/topic/old-filters")
    assert confirm.status_code == 200
    r = post(web, "/delete/topic/old-filters", base_sha256=field(confirm.text, "base_sha256"))
    assert r.status_code == 303 and r.headers["location"].startswith("/subjects?saved=")
    assert not (web.root / "wiki/topics/old-filters.md").exists()
    assert git(web.root, "log", "-1", "--format=%s") == "Delete topic: Old filters"


def test_delete_linked_topic_refused_names_linker(web):
    confirm = web.get("/delete/topic/heating")
    before = head(web.root)
    r = post(web, "/delete/topic/heating", base_sha256=field(confirm.text, "base_sha256"))
    assert r.status_code == 400
    assert "wiki/house/furnace.md links to wiki/topics/heating.md" in r.text
    assert (web.root / HEATING).exists() and head(web.root) == before


# ------------------------------------------------------------------ review fixes


def _set_fields(web, sid, **fields):
    from ocrwiki.core.registry import Registry

    path = web.root / "subjects/subjects.yaml"
    reg = Registry.load(path)
    reg = Registry([s.model_copy(update={"fields": {**s.fields, **fields}}) if s.id == sid
                    else s for s in reg.subjects])
    path.write_text(reg.dump())
    web.app.state.ocr.ctx.repo.commit_all("odd fields", "Tester <tester@example.com>")


def test_rename_keeps_stored_fields_that_no_longer_fit(web):
    _set_fields(web, "house", year_built="circa 1950", address=40)
    page = web.get("/subjects/house/details").text
    data = {m.group(1): html.unescape(m.group(2)) for m in
            re.finditer(r'name="(field\.[a-z_]+)" value="([^"]*)"', page)}
    r = post(web, "/subjects/house/details", name="Old house", aliases="",
             base_sha256=field(page, "base_sha256"), **data)
    assert r.status_code == 303, r.text
    s = _subject(web, "house")
    assert s.name == "Old house"
    assert s.fields["year_built"] == "circa 1950" and s.fields["address"] == 40


def test_topic_saves_show_saved_notice(web):
    text, base = open_form(web, "/edit/topic/heating")
    r = post(web, "/edit/topic/heating", content=text + "\nMore.\n", base_sha256=base)
    assert "Saved as" in web.get(r.headers["location"]).text
    r = post(web, "/new/topic", title="Gutters", body="x")
    assert "Saved as" in web.get(r.headers["location"]).text
    confirm = web.get("/delete/topic/gutters")
    r = post(web, "/delete/topic/gutters", base_sha256=field(confirm.text, "base_sha256"))
    assert "Saved as" in web.get(r.headers["location"]).text


def test_subject_page_loads_row_styles_and_editor_uses_serif(web):
    assert '<link rel="stylesheet" href="/static/review.css">' in web.get("/subjects/furnace").text
    css = web.get("/static/app.css").text
    assert re.search(r"\.page-edit textarea\s*\{[^}]*font-family:\s*var\(--serif\)", css)
