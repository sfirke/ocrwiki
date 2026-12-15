"""Subjects, Ledger and file serving screens."""

from __future__ import annotations

import csv
import io
import re
from datetime import date

import pytest
from webutil import HASH, NOTE_ID, PDF, add_subjects, seed_event

from ocrwiki.core.model import Subject, dump_event, event_path


# -- ledger ------------------------------------------------------------------------
def test_ledger_sorted_and_totalled(client_with_data):
    r = client_with_data.get("/ledger")
    assert r.status_code == 200
    assert "Total: $169.99" in r.text
    assert r.text.index("Filter swap") < r.text.index("Tune-up")  # newest first
    r = client_with_data.get("/ledger?sort=amount&desc=0")
    assert r.text.index("Filter swap") < r.text.index("Tune-up")  # 49.99 before 120
    r = client_with_data.get("/ledger?sort=amount&desc=1")
    assert r.text.index("Tune-up") < r.text.index("Filter swap")


def test_ledger_header_links_and_partial(client_with_data):
    r = client_with_data.get("/ledger")
    assert 'hx-target="#ledger-table"' in r.text
    assert 'href="/ledger?sort=amount' in r.text
    p = client_with_data.get("/ledger?sort=amount", headers={"HX-Request": "true"})
    assert "<html" not in p.text and 'id="ledger-table"' in p.text


@pytest.mark.parametrize("qs", [
    "sort=bogus", "desc=2", "from=yesterday", "to=2026-13-40", "subject=nope",
])
def test_ledger_bad_params_are_400(client_with_data, qs):
    assert client_with_data.get(f"/ledger?{qs}").status_code == 400
    assert client_with_data.get(f"/ledger.csv?{qs}").status_code == 400


def test_ledger_filters(client_with_data):
    r = client_with_data.get("/ledger?from=2026-04-01&subject=furnace")
    assert "Filter swap" in r.text and "Tune-up" not in r.text
    assert "Total: $49.99" in r.text


def test_ledger_csv_and_formula_neutralised(client_with_data):
    web = client_with_data
    state = web.app.state.ocr
    e = seed_event(date=date(2026, 6, 1), summary='=HYPERLINK("http://x")', fields={})
    (web.root / event_path(e.id)).write_text(dump_event(e))
    state.ctx.index.rebuild(web.root, state.ctx.packs)
    r = web.get("/ledger.csv")
    assert r.headers["content-type"] == "text/csv; charset=utf-8"
    assert r.headers["content-disposition"] == 'attachment; filename="ledger.csv"'
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert rows[0][0] == "date"
    summaries = [row[4] for row in rows[1:]]
    assert "'=HYPERLINK(\"http://x\")" in summaries
    assert not any(s.startswith("=") for s in summaries)
    tune_up = ["2026-03-01", "Furnace", "home.service", "home.hvac", "Tune-up", "120.00", "USD"]
    assert tune_up in rows


# -- subjects ----------------------------------------------------------------------
def test_subjects_tree_and_filter(client_with_data):
    r = client_with_data.get("/subjects")
    assert r.status_code == 200
    assert r.text.index("House") < r.text.index("Furnace")
    assert 'hx-trigger="keyup changed delay:300ms"' in r.text
    p = client_with_data.get("/subjects?q=boiler", headers={"HX-Request": "true"})
    assert "Furnace" in p.text and "House" not in p.text and "<html" not in p.text
    assert "Furnace" in client_with_data.get("/subjects?q=boiler").text


def test_subject_page_links_rewritten(client_with_data):
    r = client_with_data.get("/subjects/furnace")
    assert r.status_code == 200
    assert f'href="/files/{HASH}"' in r.text
    assert f'href="/files/note/{NOTE_ID}"' in r.text
    assert 'href="/subjects/house"' in r.text
    assert 'href="/topics/heating"' in r.text
    assert "Tune-up" in r.text
    assert "History in git" in r.text
    assert "seed &lt;b&gt;data&lt;/b&gt;" in r.text  # git output is escaped


def test_subject_events_show_kind_labels(client_with_data):
    html = client_with_data.get("/subjects/furnace").text
    assert "<td>Service</td>" in html and "home.service" not in html


def test_subject_unknown_is_404(client_with_data):
    assert client_with_data.get("/subjects/nope").status_code == 404


def test_subject_shows_flash(client_with_data):
    r = client_with_data.get("/subjects/furnace?approved=abc1234")
    assert "Approved as abc1234" in r.text
    assert "Approved as" not in client_with_data.get("/subjects/furnace?approved=<b>").text


def test_topic_page(client_with_data):
    assert "About heating" in client_with_data.get("/topics/heating").text
    assert client_with_data.get("/topics/missing").status_code == 404
    assert client_with_data.get("/topics/..%2f..%2fsubjects%2fsubjects").status_code == 404


# -- files -------------------------------------------------------------------------
def test_files_path_traversal_404(client_logged_in):
    assert client_logged_in.get("/files/..%2f..%2fetc%2fpasswd").status_code == 404
    assert client_logged_in.get("/files/note/..%2f..%2fetc%2fpasswd").status_code == 404
    assert client_logged_in.get("/files/staged/..%2f..%2fx").status_code == 404


def test_files_bad_hash_404(client_with_data):
    assert client_with_data.get(f"/files/{HASH.upper()}").status_code == 404
    assert client_with_data.get(f"/files/{HASH[:-1]}").status_code == 404
    assert client_with_data.get(f"/files/note/{NOTE_ID.lower()}").status_code == 404


def test_files_require_login(client):
    for path in (f"/files/{HASH}", f"/files/staged/{HASH}", f"/files/note/{NOTE_ID}",
                 "/subjects", "/subjects/x", "/topics/x", "/ledger", "/ledger.csv"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303, path


def test_serves_raw_pdf_with_headers(client_with_data):
    r = client_with_data.get(f"/files/{HASH}")
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"] == f'inline; filename="{HASH}.pdf"'
    assert r.headers["x-content-type-options"] == "nosniff"
    csp = r.headers["content-security-policy"]
    assert csp == "default-src 'none'; frame-ancestors 'none'"
    # normal pages keep the app-wide policy
    page_csp = client_with_data.get("/ledger").headers["content-security-policy"]
    assert "script-src 'self'" in page_csp


def test_serves_staged_file(client_with_data):
    staging = client_with_data.app.state.ocr.settings.staging_dir
    staging.mkdir(parents=True, exist_ok=True)
    (staging / f"{HASH}.png").write_bytes(b"\x89PNG")
    r = client_with_data.get(f"/files/staged/{HASH}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert client_with_data.get(f"/files/staged/{'cd' * 32}").status_code == 404


def test_notes_are_plain_text(client_with_data):
    r = client_with_data.get(f"/files/note/{NOTE_ID}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_symlinked_raw_file_404(client_with_data, tmp_path):
    secret = tmp_path / "secret.pdf"
    secret.write_bytes(b"secret")
    other = "cd" * 32
    (client_with_data.root / "raw" / f"{other}.pdf").symlink_to(secret)
    assert client_with_data.get(f"/files/{other}").status_code == 404


def test_unknown_extension_not_served(client_with_data):
    other = "ef" * 32
    (client_with_data.root / "raw" / f"{other}.svg").write_text("<svg/>")
    assert client_with_data.get(f"/files/{other}").status_code == 404


def test_lfs_pointer_404(client_with_data):
    other = "12" * 32
    (client_with_data.root / "raw" / f"{other}.pdf").write_text(
        "version https://git-lfs.github.com/spec/v1\noid sha256:" + other + "\nsize 5\n")
    r = client_with_data.get(f"/files/{other}")
    assert r.status_code == 404 and "LFS" in r.text


def test_csp_per_type(client_with_data):
    staging = client_with_data.app.state.ocr.settings.staging_dir
    staging.mkdir(parents=True, exist_ok=True)
    (staging / f"{HASH}.png").write_bytes(b"\x89PNG")
    for url in (f"/files/staged/{HASH}", f"/files/note/{NOTE_ID}"):
        assert "sandbox" in client_with_data.get(url).headers["content-security-policy"]
    assert "sandbox" not in client_with_data.get(f"/files/{HASH}").headers[
        "content-security-policy"]


def test_trailing_newline_rejected(client_with_data):
    assert client_with_data.get(f"/files/{HASH}%0a").status_code == 404
    assert client_with_data.get(f"/files/note/{NOTE_ID}%0a").status_code == 404


def test_symlinked_directories_404(client_with_data, tmp_path):
    root = client_with_data.root
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / f"{NOTE_ID}.md").write_text("x")
    notes = root / "raw" / "notes"
    for f in notes.iterdir():
        f.unlink()
    notes.rmdir()
    notes.symlink_to(outside, target_is_directory=True)
    assert client_with_data.get(f"/files/note/{NOTE_ID}").status_code == 404


def test_csv_bom_and_extra_prefixes(client_with_data):
    web = client_with_data
    state = web.app.state.ocr
    for i, summary in enumerate(["\nx", "＝cmd"]):
        e = seed_event(date=date(2026, 7, 1 + i), summary=summary, fields={})
        (web.root / event_path(e.id)).write_text(dump_event(e))
    state.ctx.index.rebuild(web.root, state.ctx.packs)
    r = web.get("/ledger.csv")
    assert r.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    summaries = [row[4] for row in rows[1:]]
    assert "'\nx" in summaries and "'＝cmd" in summaries


def test_ledger_400_is_html_page(client_with_data):
    r = client_with_data.get("/ledger?sort=bogus")
    assert r.status_code == 400 and "text/html" in r.headers["content-type"]


# -- inside and breadcrumb ---------------------------------------------------------
def test_inside_lists_descendants(client_with_data):
    html = client_with_data.get("/subjects/house").text
    inside = html[html.index("<h2>Inside</h2>"):html.index("<h2>Events</h2>")]
    assert 'href="/subjects/furnace"' in inside


def test_inside_absent_for_leaf(client_with_data):
    assert "<h2>Inside</h2>" not in client_with_data.get("/subjects/furnace").text


def test_inside_hides_under_archived(client_with_data):
    add_subjects(client_with_data,
                 Subject(id="boiler-room", type="home.structure", name="Boiler room",
                         parent="house", archived=True),
                 Subject(id="pump", type="home.appliance", name="Pump", parent="boiler-room"))
    html = client_with_data.get("/subjects/house").text
    inside = html[html.index("<h2>Inside</h2>"):html.index("<h2>Events</h2>")]
    assert "Boiler room" not in inside and "Pump" not in inside
    assert 'href="/subjects/furnace"' in inside


def test_inside_of_archived_subject_shows_its_children(client_with_data):
    add_subjects(client_with_data,
                 Subject(id="boiler-room", type="home.structure", name="Boiler room",
                         parent="house", archived=True),
                 Subject(id="pump", type="home.appliance", name="Pump", parent="boiler-room"))
    html = client_with_data.get("/subjects/boiler-room").text
    assert 'href="/subjects/pump"' in html[html.index("<h2>Inside</h2>"):]


def test_breadcrumb_starts_at_home(client_with_data):
    html = client_with_data.get("/subjects/furnace").text
    crumbs = html[html.index('aria-label="breadcrumb"'):html.index("<h1>")]
    assert '<a href="/">Home</a>' in crumbs and 'href="/subjects/house"' in crumbs


# -- vendors on events -------------------------------------------------------------
def test_event_row_shows_vendor(client_with_vendor_event):
    html = client_with_vendor_event.get("/subjects/furnace").text
    assert 'by <a href="/subjects/acme">Acme Heating</a>' in html


def test_ledger_shows_vendor(client_with_vendor_event):
    html = client_with_vendor_event.get("/ledger").text
    assert '<a href="/subjects/acme">Acme Heating</a>' in html


def test_dangling_vendor_ref_is_dropped(client_with_vendor_event):
    from ocrwiki.core.registry import Registry

    web = client_with_vendor_event
    ctx = web.app.state.ocr.ctx
    path = ctx.root / "subjects" / "subjects.yaml"
    reg = Registry([s for s in Registry.load(path).subjects if s.id != "acme"])
    path.write_text(reg.dump())
    ctx.index.rebuild(ctx.root, ctx.packs)
    assert web.get("/subjects/furnace").status_code == 200
    assert "Acme Heating" not in web.get("/ledger").text
    assert "/subjects/acme" not in web.get("/subjects/furnace").text


def test_parent_page_shows_rollup_like_its_card(client_with_data):
    html = client_with_data.get("/subjects/house").text
    events = html[html.index("<h2>Events</h2>"):]
    assert 'href="/ledger?subject=house"' in events
    plain = re.sub(r"<[^>]+>", "", events)
    assert "2 events · last 2026-05-01 · $169.99" in plain


def test_leaf_page_has_no_rollup(client_with_data):
    assert "/ledger?subject=furnace" not in client_with_data.get("/subjects/furnace").text
