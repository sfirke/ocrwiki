# Subject-first home page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `/` shows a card for each top-level thing (house, car), with a type picture and a facts line. Vendors stay off it. Each subject page gains an Inside tree of what's under it.

**Architecture:** Packs gain an optional per-type `picture:` SVG that the loader validates and keeps in memory. A new `routes/home.py` serves the home page and `/pictures/{type}.svg`. Pictures are shown with `<img>`, never inlined, so a pack SVG can't run script in our origin. Facts come from `Index.ledger` with descendants. The subject page reuses the existing `tree()` helper and `_subject_tree.html` macro for Inside.

**Tech Stack:** FastAPI, Jinja2, htmx, pytest; Python stdlib `xml.etree.ElementTree` for the SVG check.

**Spec:** `docs/superpowers/specs/2026-12-14-subjects-home-design.md`

## Global Constraints

- A top-level thing is a subject that is not archived, has `parent is None`, and whose type is not a contact type (`SubjectType.is_contact`). An unknown type counts as a thing.
- The home page shows no vendors (contact-type subjects) at all; owners reach a vendor through the work it did.
- The home page has cards for things only. The Inside section is a plain ruled list.
- Card style follows `docs/style.md`: `--paper-white` card on `--paper`, a 1px `--ink` hairline border, `border-radius` ≤ 2px, no `box-shadow` and no gradient. Facts are in `--mono`.
- Copy: facts line `"{n} event(s) · last {YYYY-MM-DD} · {total}"`; with no events, `"No events yet."`; subject-page section heading `Inside`; first breadcrumb `Home` → `/`.
- No back-compat or migrations: existing data repos simply get fallback pictures until their packs are re-enabled.
- No `Co-Authored-By` or tool attribution in commits.

## Review Focus

1. **A pack picture that's missing, too big (over 64 KiB), not XML, or whose root isn't `<svg>`.** The pack load should fail with a `PackError` naming the type. The app must not crash. *(Task 1 test `test_picture_rejected`.)*
2. **A subject whose type comes from a hidden or removed pack.** The card still renders, with its raw type name and the folder picture. *(Task 3 test `test_unknown_type_is_a_thing_with_fallback`.)*
3. **A crafted picture URL** (`/pictures/..%2Fx.svg`, `/pictures/nope.svg`). This returns the fallback or a 404 and never reads a file outside the pack data. The response carries `FILE_CSP`. *(Task 2 tests.)*
4. **An archived subject with a non-archived child under it.** Inside must not show that child as a top-level entry. Hide every descendant that has an archived ancestor between it and the page's subject. *(Task 4 test `test_inside_hides_under_archived`.)*
5. **Events in two currencies under one thing.** The total shows both, joined with `" · "`, the way the Ledger does it. *(Task 3 test `test_facts_line_multi_currency`.)*

Archived descendants' events still count in a thing's facts line, because the money was really spent. That is deliberate; don't filter them out.

---

### Task 1: Pack pictures in the loader, plus the built-in drawings

**Files:**
- Modify: `src/ocrwiki/packs/loader.py` (`SubjectType`, the type loop in `load_pack`)
- Create: `src/ocrwiki/builtin_packs/home/pictures/property.svg`, `src/ocrwiki/builtin_packs/vehicle/pictures/vehicle.svg`
- Modify: `src/ocrwiki/builtin_packs/home/pack.yaml`, `src/ocrwiki/builtin_packs/vehicle/pack.yaml` (add `picture:` to `property` and `vehicle`)
- Modify: `src/ocrwiki/builtin_packs/AGENTS.md` if it documents pack keys (add one line for `picture`)
- Test: `tests/packs/test_loader.py`

**Interfaces:**
- Produces: `SubjectType.picture: bytes | None = None` (validated SVG bytes) and `PICTURE_MAX_BYTES = 64 * 1024` in `loader.py`.

- [ ] **Step 1: Write the failing tests**

```python
def test_builtin_pictures(builtin_packs):
    for q in ("home.property", "vehicle.vehicle"):
        assert builtin_packs.subject_type(q).picture.lstrip().startswith(b"<svg")
    assert builtin_packs.subject_type("home.system").picture is None

@pytest.mark.parametrize("content", [
    None,                                   # file missing
    b"not xml",
    b"<html></html>",                       # root not svg
    b"<svg xmlns='http://www.w3.org/2000/svg'>" + b" " * (64 * 1024) + b"</svg>",
])
def test_picture_rejected(tmp_path, content):
    # copy the garden fixture pack, add `picture: pictures/bed.svg` to its bed type,
    # write `content` there (skip writing when None)
    ...
    with pytest.raises(PackError, match="picture"):
        load_pack(dest)

def test_picture_path_cannot_escape_pack(tmp_path):
    # picture: ../outside.svg (with a valid SVG at that path) -> PackError "escapes"
```

- [ ] **Step 2: Run them and check they fail**

Run: `uv run pytest tests/packs/test_loader.py -k picture -v`
Expected: FAIL (`AttributeError: picture`, and no PackError is raised)

- [ ] **Step 3: Implement `_read_picture(dir: Path, pack: str, where: str, rel: str) -> bytes` and use it in the type loop**

Resolve the path and check it stays inside the pack, using the same test as `template`. Require a `.svg` suffix and a size ≤ `PICTURE_MAX_BYTES`, then `ElementTree.fromstring`. The root tag must be `svg` or `{http://www.w3.org/2000/svg}svg`. Every error is a `PackError` whose message contains `picture`. `picture` is optional; a non-string value is an error.

Draw the two SVGs as simple line drawings: a `viewBox="0 0 64 64"`, `fill="none"`, `stroke="#1c2230"` (the `--ink` value, since `currentColor` doesn't reach an `<img>`), and `stroke-width="2"`. One is a gabled house with a door and a window. The other is a side view of a minivan.

- [ ] **Step 4: Run the tests and check they pass**

Run: `uv run pytest tests/packs -v`
Expected: PASS, including the existing `test_builtin_packs_load_clean`

- [ ] **Step 5: Commit**

```bash
git add src/ocrwiki/packs/loader.py src/ocrwiki/builtin_packs tests/packs/test_loader.py
git commit -m "Let pack types carry an SVG picture"
```

---

### Task 2: The picture route

**Files:**
- Create: `src/ocrwiki/web/routes/home.py`
- Create: `src/ocrwiki/web/static/pictures/folder.svg` (fallback: a file folder in the same drawing style)
- Modify: `src/ocrwiki/web/app.py` (`include_router(home.router)`)
- Test: `tests/web/test_home.py` (new)

**Interfaces:**
- Consumes: `SubjectType.picture` (Task 1); `FILE_CSP` from `routes/files.py`.
- Produces: `GET /pictures/{qname}.svg`, where `qname` matches `^[a-z0-9-]+(\.[a-z0-9-]+)?$`. Also `picture_url(qname: str) -> str` in `routes/home.py`, which returns `f"/pictures/{qname}.svg"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_picture_from_pack(client_logged_in):
    r = client_logged_in.get("/pictures/home.property.svg")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["content-security-policy"] == FILE_CSP
    assert b"<svg" in r.content

def test_picture_fallback_for_type_without_one(client_logged_in):
    folder = (STATIC_DIR / "pictures" / "folder.svg").read_bytes()
    assert client_logged_in.get("/pictures/home.system.svg").content == folder
    assert client_logged_in.get("/pictures/gone.thing.svg").content == folder

@pytest.mark.parametrize("path", ["/pictures/..%2Fapp.svg", "/pictures/A.B.svg",
                                  "/pictures/home.property.png"])
def test_picture_bad_name_404(client_logged_in, path):
    assert client_logged_in.get(path).status_code == 404

def test_picture_needs_login(client):
    assert client.get("/pictures/home.property.svg", follow_redirects=False).status_code in (303, 401)
```

- [ ] **Step 2: Run them and check they fail**

Run: `uv run pytest tests/web/test_home.py -v`
Expected: FAIL with 404

- [ ] **Step 3: Implement `picture(qname: str, request: Request, user: CurrentUser) -> Response`**

Use the route `@router.get("/pictures/{name}")`. Strip the `.svg` suffix and check the rest against the regex; on a mismatch return 404. Otherwise return the type's `picture` bytes, or the folder file, with `media_type="image/svg+xml"` and the `Content-Security-Policy: FILE_CSP` header.

- [ ] **Step 4: Run the tests and check they pass**

Run: `uv run pytest tests/web/test_home.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/ocrwiki/web/routes/home.py src/ocrwiki/web/static/pictures src/ocrwiki/web/app.py tests/web/test_home.py
git commit -m "Serve subject type pictures"
```

---

### Task 3: Home page with thing cards

**Files:**
- Modify: `src/ocrwiki/web/routes/home.py` (move `home()` here from `app.py`)
- Modify: `src/ocrwiki/web/app.py` (delete the inline `home()`)
- Rewrite: `src/ocrwiki/web/templates/home.html`
- Modify: `src/ocrwiki/web/static/app.css` (`.things`, `.thing-card`)
- Test: `tests/web/test_home.py`

**Interfaces:**
- Consumes: `picture_url` (Task 2); `Index.ledger(LedgerFilter(subject=id, include_descendants=True))`; `format_money(cents, currency)` from `ocrwiki.wiki.sections`; `PackSet.subject_type`.
- Produces: `home_context(state) -> dict` with:
  - `things: list[Thing]`, where `Thing` is a frozen dataclass with `subject: Subject`, `type_label: str`, `picture: str`, `facts: str`, sorted by `subject.name.casefold()`

- [ ] **Step 1: Write the failing tests** (on `client_with_data`, which has a house, a furnace under it, and two furnace events: 2026-03-01 for $120.00 and 2026-05-01 for $49.99)

```python
def add_subjects(web, *subjects):  # append to subjects.yaml, rebuild index, commit
    ...

def test_home_cards_things_with_rolled_up_facts(client_with_data):
    html = client_with_data.get("/").text
    assert 'class="thing-card"' in html and 'href="/subjects/house"' in html
    assert 'src="/pictures/home.property.svg"' in html
    assert "2 events · last 2026-05-01 · $169.99" in html
    assert 'href="/subjects/furnace"' not in html          # children are not cards

def test_vendors_not_on_home(client_with_data):
    add_subjects(client_with_data,
        Subject(id="acme", type="home.contractor", name="Acme Heating"))
    html = client_with_data.get("/").text
    assert "Acme Heating" not in html and "Vendors" not in html

def test_archived_root_not_shown(client_with_data):
    add_subjects(client_with_data,
        Subject(id="old-car", type="vehicle.vehicle", name="Old car", archived=True))
    assert "Old car" not in client_with_data.get("/").text

def test_no_events_and_unknown_type_is_a_thing_with_fallback(client_with_data):
    add_subjects(client_with_data, Subject(id="hive", type="bees.hive", name="Hive"))
    html = client_with_data.get("/").text
    assert 'src="/pictures/bees.hive.svg"' in html and "No events yet." in html

def test_facts_line_multi_currency(client_with_data):
    # seed a third furnace event costing 10.00 CAD, rebuild index
    assert "3 events · last" in html and "$169.99 · CA$10.00" in html  # match format_money's CAD output

def test_empty_home_points_to_ingest(client_logged_in):
    html = client_logged_in.get("/").text
    assert 'class="thing-card"' not in html and 'href="/ingest"' in html

def test_ready_count_line(client_logged_in):
    client_logged_in.app.state.ocr.db.create_proposal(title="a", status="ready")
    assert "1 proposal ready to file." in client_logged_in.get("/").text
```

Before writing the assertion in `test_facts_line_multi_currency`, check what `format_money` actually prints for CAD, and use that.

- [ ] **Step 2: Run them and check they fail**

Run: `uv run pytest tests/web/test_home.py -v`
Expected: the new tests FAIL; the Task 2 tests still PASS

- [ ] **Step 3: Implement `home_context` and the `GET /` route in `routes/home.py`, and rewrite `home.html`**

The facts line is: event count with "event"/"events", the date of the first row (the ledger sorts newest first), and the totals as `" · ".join(format_money(v, c) for c, v in sorted(totals.items()))`. Leave out the total part when there are no amounts.

Template layout: `_flash.html` include; the canary ready line when `ready_count` is non-zero (keep the existing `dt.pending` wording and link to `/review`); `<ul class="things">` of `<li><a class="thing-card" href=…><img src=… alt=""><span class="name">…</span><small>{{ type_label }}</small><span class="fact">{{ facts }}</span></a></li>`. Cards go in a CSS grid with `repeat(auto-fill, minmax(14rem, 1fr))`, images at 6rem.

- [ ] **Step 4: Run the web suite and check it passes**

Run: `uv run pytest tests/web -v`
Expected: PASS, including `test_home_has_nav`, `test_review_count_in_nav` and the banner tests, which all GET `/`

- [ ] **Step 5: Check it in a browser**

Run the app against a copy of `data/` and look at `/` at desktop and phone widths. Two cards should show with drawings, and no vendors.

- [ ] **Step 6: Commit**

```bash
git add src/ocrwiki/web tests/web/test_home.py
git commit -m "Make the home page show top-level subjects as cards"
```

---

### Task 4: Inside section and Home breadcrumb on subject pages

**Files:**
- Modify: `src/ocrwiki/web/routes/subjects.py` (`subject_context`)
- Modify: `src/ocrwiki/web/templates/subject.html`
- Modify: `src/ocrwiki/web/templates/_subject_tree.html` (move the `branch` macro so it can be imported without the `#subject-tree` div, e.g. into `_subject_branch.html`, and import it in both places)
- Test: `tests/web/test_subjects_ledger.py`

**Interfaces:**
- Consumes: `tree(subjects)` and `Registry.descendants(id)`.
- Produces: `subject_context(...)["inside"]: list[dict]`, the `tree()` nodes of the visible descendants.

- [ ] **Step 1: Write the failing tests**

```python
def test_inside_lists_descendants(client_with_data):
    html = client_with_data.get("/subjects/house").text
    inside = html[html.index("<h2>Inside</h2>"):html.index("<h2>Events</h2>")]
    assert 'href="/subjects/furnace"' in inside

def test_inside_absent_for_leaf(client_with_data):
    assert "<h2>Inside</h2>" not in client_with_data.get("/subjects/furnace").text

def test_inside_hides_under_archived(client_with_data):
    # add "boiler-room" (parent house, archived=True) and "pump" (parent boiler-room, not archived)
    html = client_with_data.get("/subjects/house").text
    assert "Boiler room" not in html and "Pump" not in html

def test_breadcrumb_starts_at_home(client_with_data):
    html = client_with_data.get("/subjects/furnace").text
    crumbs = html[html.index('aria-label="breadcrumb"'):html.index("<h1>")]
    assert '<a href="/">Home</a>' in crumbs and 'href="/subjects/house"' in crumbs
```

- [ ] **Step 2: Run them and check they fail**

Run: `uv run pytest tests/web/test_subjects_ledger.py -k "inside or breadcrumb" -v`
Expected: FAIL

- [ ] **Step 3: Implement it**

`inside = tree([d for d in registry.descendants(sid) if visible(d)])`, where a descendant is visible when neither it nor any ancestor below `sid` is archived. Use `registry.ancestors(d.id)` and stop at `sid`. Render `<h2>Inside</h2>` and the `branch` macro after the fields table, before the wiki article, only when `inside` is non-empty. Change the breadcrumb's first `<li>` to `<a href="/">Home</a>`.

- [ ] **Step 4: Run the full suite and check it passes**

Run: `uv run pytest -q`
Expected: all PASS. Fix any existing test that asserted the `Subjects` crumb.

- [ ] **Step 5: Commit**

```bash
git add src/ocrwiki/web tests/web/test_subjects_ledger.py
git commit -m "Show what's inside a subject and start breadcrumbs at Home"
```

---

### Task 5: Show who did the work on event rows and in the Ledger

Vendors leave the home page, so they come up where an owner cares about them: next to the work they did.

**Files:**
- Modify: `src/ocrwiki/packs/loader.py` (`PackSet`)
- Modify: `src/ocrwiki/index.py` (`EventRow` gains `fields`)
- Modify: `src/ocrwiki/web/event_edit.py` (`event_row` adds `vendors`)
- Modify: `src/ocrwiki/web/templates/_event_row.html` (Kind cell)
- Modify: `src/ocrwiki/web/routes/ledger.py`, `src/ocrwiki/web/templates/_ledger_table.html` (Summary cell)
- Test: `tests/packs/test_loader.py`, `tests/web/test_subjects_ledger.py`

**Interfaces:**
- Produces: `PackSet.vendor_refs(kind_qname: str, fields: dict[str, Any]) -> list[str]`. It returns the subject ids in the event's top-level fields whose schema has an `x-reference` to a contact type (`subject_type(target).is_contact`), in field order, without duplicates. An unknown kind returns `[]`.
- Produces: `EventRow.fields: dict[str, Any]` (default `{}`), filled from the event JSON that `ledger()` already loads.
- Produces: the `event_row(...)["vendors"]` and Ledger row `vendors` values, each a `list[tuple[str, str]]` of `(subject id, name)`. A referenced id missing from the registry is dropped.

- [ ] **Step 1: Write the failing tests**

```python
def test_vendor_refs(builtin_packs):
    assert builtin_packs.vendor_refs("home.repair", {"contractor": "acme", "cost": {}}) == ["acme"]
    assert builtin_packs.vendor_refs("vehicle.service", {"shop": "dt"}) == ["dt"]
    assert builtin_packs.vendor_refs("home.repair", {}) == []
    assert builtin_packs.vendor_refs("nope.kind", {"contractor": "acme"}) == []
```

```python
# client_with_data, plus a home.contractor "acme" (Acme Heating) and a third furnace
# event of kind home.repair with fields {"contractor": "acme"}; rebuild the index
def test_event_row_shows_vendor(client_with_vendor_event):
    html = client_with_vendor_event.get("/subjects/furnace").text
    assert 'by <a href="/subjects/acme">Acme Heating</a>' in html

def test_ledger_shows_vendor(client_with_vendor_event):
    html = client_with_vendor_event.get("/ledger").text
    assert '<a href="/subjects/acme">Acme Heating</a>' in html

def test_dangling_vendor_ref_is_dropped(client_with_vendor_event):
    # rewrite subjects.yaml without acme, rebuild the index
    assert client_with_vendor_event.get("/subjects/furnace").status_code == 200
    assert "Acme Heating" not in client_with_vendor_event.get("/ledger").text
```

Put `client_with_vendor_event` in `tests/web/conftest.py`, built on `client_with_data`.

- [ ] **Step 2: Run them and check they fail**

Run: `uv run pytest tests/packs/test_loader.py tests/web/test_subjects_ledger.py -k vendor -v`
Expected: FAIL

- [ ] **Step 3: Implement it**

`vendor_refs` looks up `event_kind(kind).fields["properties"]`. `event_row` maps the ids through `state.ctx.registry()`. The ledger route builds a `vendors` value for each row the same way, passing `r.kind` and `r.fields`. In `_event_row.html`, add `<br><small>by <a href="/subjects/{id}">{name}</a></small>` to the Kind cell (several vendors joined with ", "); this appears in Review too, which is intended. In `_ledger_table.html`, add `<small>· <a …>{name}</a></small>` after the summary. Leave the CSV export unchanged.

- [ ] **Step 4: Run the full suite and check it passes**

Run: `uv run pytest -q`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/ocrwiki tests
git commit -m "Show the vendor on event rows and in the Ledger"
```
