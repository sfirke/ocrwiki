# Edit by Hand Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the owner edit page text, subject details and committed events, archive and unarchive subjects, and create and delete topic pages straight from the browser. Each save is one checked commit, with no AI run.

**Architecture:** Every hand edit builds an ordinary `Changeset` in memory and commits it through the existing `proposals.apply.approve`, so it passes the same checks and makes one commit as the user. The changeset gains subject updates, page removals and base hashes, so no edit (hand or agent) silently overwrites a newer one. Pure changeset builders live in `ocrwiki/hand_edit.py`; the routes live in a new `web/routes/edit.py`.

**Tech Stack:** Python 3, FastAPI, Jinja2 + htmx, pydantic, PyYAML, pytest with `FakeProvider`.

**Spec:** `docs/superpowers/specs/2026-12-14-direct-edits-design.md`

## Global Constraints

- No backward compatibility: there are no installs. No migrations, no compat paths for stored proposals or existing data repos.
- No app.db schema change. Hand edits never create a proposal row.
- Every hand edit goes through `approve(ctx, cs, author, message)`. Nothing writes to the data repo any other way.
- Commit message first lines, exactly: `Edit page: <title>`, `Edit subject: <name>`, `Edit event: <summary>`, `Remove event: <summary>`, `Archive: <name>`, `Unarchive: <name>`, `New topic: <title>`, `Delete topic: <title>`. Whitespace is collapsed with the shared `commit_message` helper.
- Stale text shown on a hand-edit form, exactly: "This changed after you opened it. Your edit is below; copy what you need, then reload to edit the current version."
- The user's input is never thrown away on any error: re-render the form with what they posted.
- Subject ids never change. No re-parenting, no type change, and no deleting of subjects or subject pages.
- `raw/` is never deleted or modified.
- Forms carry `csrf_token`; every route takes `CurrentUser`.
- Styling follows `docs/style.md`: plain controls, no new visual language. The word "Archive", never "Delete", for subjects.
- Commit messages describe the change in plain words, with no tool attribution of any kind.
- Run tests with `uv run pytest`; lint with `uv run ruff check`.

## Review Focus

1. **The data folder has uncommitted changes:** a hand save shows the `DIRTY` text, writes nothing and keeps the user's text. Test in Task 7.
2. **The same page saved from two tabs:** the second save shows the stale text with its own text intact, and only one commit lands. Test in Task 7.
3. **Ledger markers deleted, duplicated or typed between in the page textarea:** the `section_edited` message is shown and nothing is written. Test in Task 7.
4. **A rename to a blank name, or aliases with blank lines, duplicates or the new name itself:** a blank name gives "Enter a name"; blank lines, duplicates and the subject's own name are dropped from aliases. Test in Task 6.
5. **A topic title with no letters or digits ("???"), or one whose page already exists:** "Use letters or digits in the title" or "A topic page with that name already exists", nothing written, title and body kept. Test in Task 6 (builder) and Task 10 (route).

---

### Task 1: Archived subjects in the model and registry

**Files:**
- Modify: `src/ocrwiki/core/model.py`
- Modify: `src/ocrwiki/core/registry.py`
- Test: `tests/core/test_model.py`, `tests/core/test_registry.py`

**Interfaces:**
- Produces:
  - `Subject.archived: bool = False`, `Subject.archived_with: str | None = None`
  - `subject_sha256(s: Subject) -> str`: sha256 hex of `s.model_dump_json()`
  - `Registry.descendants(id: str) -> list[Subject]`: every descendant, parents before children, siblings by id
  - `Registry.dump()` omits `archived` when False and `archived_with` when None

- [ ] **Step 1: Write the failing tests**

```python
def test_dump_omits_archive_fields_at_defaults():
    reg = Registry([Subject(id="car", type="vehicle.vehicle", name="Car")])
    assert "archived" not in reg.dump()

def test_dump_round_trips_archive_fields():
    s = Subject(id="car", type="vehicle.vehicle", name="Car", archived=True, archived_with="x")
    reg = Registry([Subject(id="x", type="home.property", name="X"),
                    s.model_copy(update={"parent": "x"})])
    assert Registry(yaml_subjects(reg.dump())).get("car").archived_with == "x"
    # yaml_subjects: load via Registry.load from a tmp file

def test_descendants_parents_first():
    # house > furnace > igniter, house > water-heater
    assert [s.id for s in reg.descendants("house")] == ["furnace", "igniter", "water-heater"]
    assert reg.descendants("igniter") == []

def test_subject_sha256_changes_with_any_field():
    a = Subject(id="car", type="vehicle.vehicle", name="Car")
    assert subject_sha256(a) != subject_sha256(a.model_copy(update={"archived": True}))
    assert len(subject_sha256(a)) == 64
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `uv run pytest tests/core -q`
Expected: FAIL (unknown field `archived`, no `descendants`, no `subject_sha256`).

- [ ] **Step 3: Implement**

`dump` builds each entry with `model_dump(mode="json")` and pops the two keys at their defaults. `descendants` walks children depth-first: a parent before its children, and siblings by id.

- [ ] **Step 4: Run `uv run pytest tests/core -q` and confirm it passes**

- [ ] **Step 5: Commit** with "Add archived flags to subjects"

---

### Task 2: Changeset fields, the planned registry and page removal

**Files:**
- Modify: `src/ocrwiki/proposals/changeset.py`
- Modify: `src/ocrwiki/proposals/checks.py` (`planned_registry`, `_lenient_registry`, `_plan`)
- Modify: `src/ocrwiki/proposals/apply.py` (`_approve_plan`)
- Test: `tests/proposals/test_changeset.py`, `tests/proposals/test_checks.py`, `tests/proposals/test_apply.py`

**Interfaces:**
- Consumes: Task 1's `Subject` fields.
- Produces:
  - `class PageRemoval(BaseModel): path: str; base_sha256: str` (pattern `_HASH`)
  - On `Changeset`: `subject_updates: list[Subject] = []`, `subject_bases: dict[str, str] = {}`, `event_bases: dict[str, str] = {}`, `removed_pages: list[PageRemoval] = []`
  - `planned_registry(registry, cs)`: the committed registry with each `subject_updates` entry replacing the subject of the same id, then new subjects added as today. An update whose id is not committed is skipped here, and Task 3 reports it.
  - `_plan` drops every `removed_pages` path from the planned tree. `_approve_plan` appends each such path to `plan.deletes` (through `_check_path(..., ("wiki/",))`).

- [ ] **Step 1: Write the failing tests**

```python
def test_changeset_round_trips_new_fields():
    cs = Changeset(subject_updates=[CAR.model_copy(update={"archived": True})],
                   subject_bases={"car": "a"*64}, event_bases={EID: "b"*64},
                   removed_pages=[PageRemoval(path="wiki/topics/x.md", base_sha256="c"*64)])
    assert Changeset.model_validate_json(cs.model_dump_json()) == cs

def test_planned_tree_applies_subject_update(make_repo, builtin_packs, registry):
    # renamed car shows in subjects.yaml of the planned tree; other subjects unchanged

def test_planned_tree_drops_removed_page(make_repo, ...):
    assert "wiki/topics/x.md" not in planned_tree(root, cs, reg, packs)

def test_approve_deletes_removed_topic_page(ctx):   # in test_apply.py, git-backed
    # commit a topic page, approve removed_pages=[it with its sha]; file gone, one commit
```

- [ ] **Step 2: Run them and confirm they fail**

Run: `uv run pytest tests/proposals -q`
Expected: FAIL.

- [ ] **Step 3: Implement as the Interfaces block says**

`_lenient_registry` applies updates the same way before adding new subjects. When the registry is built with an update, ancestors and page paths are unchanged, because the parent can't change (Task 3 enforces this).

- [ ] **Step 4: Run `uv run pytest tests/proposals -q` and confirm it passes**

- [ ] **Step 5: Commit** with "Let a changeset update subjects and remove pages"

---

### Task 3: Checks for updates, bases, removals and archived parents

**Files:**
- Modify: `src/ocrwiki/proposals/checks.py` (`run_checks`)
- Test: `tests/proposals/test_checks.py`

**Interfaces:**
- Consumes: Task 2 fields; `subject_sha256`; `PackSet.validate_subject`.
- Produces: the check behaviour below, using codes `invalid_subject`, `stale`, `page_count`, `broken_link` and the new `archived_parent`. Messages name the file and say what to fix, like the existing ones.

| Condition | Code |
| --- | --- |
| update id not in committed registry | `invalid_subject` |
| update changes `id`, `type` or `parent` vs committed | `invalid_subject` |
| update changes `fields` and `validate_subject` fails | `invalid_subject` |
| update changes only other keys and old fields are invalid | no error |
| two updates with one id, or update id equals a new subject's id | `invalid_subject` |
| `event_bases[id]`: event file missing or its sha256 differs | `stale` (path = event path) |
| `subject_bases[id]`: committed subject missing or `subject_sha256` differs | `stale` (path = `subjects/subjects.yaml`) |
| removed page missing on disk, or its sha256 differs from `base_sha256` | `stale` |
| removed page not a valid page path under `wiki/topics/`, or also in `page_edits` | `page_count` |
| any page in the planned tree links to a removed page | `broken_link` on the linking page: `"<linking> links to <removed>, which this change deletes"` |
| an unarchived subject in the planned registry has an archived parent | `archived_parent` (path = `subjects/subjects.yaml`) |

- [ ] **Step 1: Write one failing test per row above,** named `test_<code>_<condition>`. Each asserts the code, and the path where the table gives one. Add `test_archive_only_update_skips_field_validation`: a committed subject has a field the pack rejects; an update that only sets `archived` gives no errors.

- [ ] **Step 2: Run `uv run pytest tests/proposals/test_checks.py -q` and confirm the new tests fail**

- [ ] **Step 3: Implement in `run_checks`**

The base checks hash the bytes on disk, as the existing page `stale` check does. For `broken_link` over removals, scan every `.md` in the planned tree with `extract_links` and `resolve`.

- [ ] **Step 4: Run `uv run pytest tests/proposals -q` and confirm everything passes**

- [ ] **Step 5: Commit** with "Check subject updates, base hashes, page removals and archived parents"

---

### Task 4: The agent: event bases, archived subjects and rules

**Files:**
- Modify: `src/ocrwiki/tools.py` (`_subject_dict`, `propose_event_update`, `propose_event_removal`)
- Modify: `src/ocrwiki/builtin_packs/AGENTS.md`
- Test: `tests/test_tools.py`

**Interfaces:**
- Consumes: `Changeset.event_bases`.
- Produces:
  - `_subject_dict` includes `"archived": s.archived`.
  - When `propose_event_update` or `propose_event_removal` first takes a committed event, it sets `tctx.cs.event_bases[id]` to the sha256 of the committed event file's bytes. It never overwrites an existing entry.

- [ ] **Step 1: Write the failing tests**

```python
def test_event_update_records_base(tctx_with_committed_event):
    propose_event_update(tctx, EID, '{"summary": "x"}')
    assert tctx.cs.event_bases[EID] == sha256(event file bytes)

def test_event_removal_records_base(...)
def test_second_update_keeps_first_base(...)
def test_list_subjects_marks_archived(...)
def test_agent_update_after_hand_edit_is_stale(...):
    # take event into cs, then rewrite its file on disk; run_checks -> code "stale"
```

- [ ] **Step 2: Run `uv run pytest tests/test_tools.py -q` and confirm the new tests fail**

- [ ] **Step 3: Implement, and add the two rules to `AGENTS.md`**

Add each rule as its own bullet, with the spec's exact wording (spec § Agent rules): the uncited-prose rule under "Citations", and the archived-subject rule under "Matching subjects".

- [ ] **Step 4: Run `uv run pytest tests/test_tools.py tests/ai -q` and confirm it passes**

- [ ] **Step 5: Commit** with "Record event bases in agent changes and tell the agent about archived subjects"

---

### Task 5: Section collapse and restore, and the shared helpers

**Files:**
- Modify: `src/ocrwiki/wiki/sections.py`
- Create: `src/ocrwiki/hand_edit.py` (helpers only in this task)
- Modify: `src/ocrwiki/web/routes/review.py` (import the moved helpers)
- Modify: `src/ocrwiki/web/flash.py`
- Test: `tests/wiki/test_sections.py`, `tests/test_hand_edit.py`

**Interfaces:**
- Produces:
  - `collapse_section(text: str) -> str`: if `text` has exactly one valid marker pair, returns it with nothing but `"\n"` between the markers; otherwise returns `text` unchanged.
  - `restore_section(edited: str, current: str) -> str`: if both have a valid pair and `edited`'s inside is whitespace only, puts `current`'s inside back between `edited`'s markers. Otherwise it returns `edited` unchanged, so `section_edited` reports the problem.
  - In `hand_edit.py`, moved from `review.py` and renamed public: `commit_author(user: User) -> str`, `commit_message(prefix: str, title: str) -> str`, and `apply_error_text(exc: Exception) -> str`. The constants `DIRTY` and `EMPTY` move with them. `review.py` imports these and keeps its behaviour.
  - `flash.py`: a new kind `"saved"` with the label `"Saved as"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_collapse_then_restore_is_identity():
    page = subject_page("Car", "Hi", section="- Last event: x")
    assert restore_section(collapse_section(page), page) == page

def test_restore_leaves_typed_section_for_the_check():
    edited = collapse_section(page).replace(f"{START}\n", f"{START}\nmine\n")
    assert restore_section(edited, page) == edited

def test_collapse_without_markers_is_noop():
    assert collapse_section("# Topic\n") == "# Topic\n"

def test_flash_saved():  # flash_url("/x", "saved", "abc1234def") -> message "Saved as abc1234"
```

- [ ] **Step 2: Run `uv run pytest tests/wiki tests/test_hand_edit.py -q` and confirm they fail**

- [ ] **Step 3: Implement, and move the helpers**

- [ ] **Step 4: Run `uv run pytest -q` and confirm the whole suite passes** (Review still works).

- [ ] **Step 5: Commit** with "Add section collapse/restore and share commit helpers"

---

### Task 6: Changeset builders and the save function

**Files:**
- Modify: `src/ocrwiki/hand_edit.py`
- Create: `src/ocrwiki/web/event_edit.py` (moved from `review.py`)
- Modify: `src/ocrwiki/web/routes/review.py` (import from `event_edit`)
- Test: `tests/test_hand_edit.py`

**Interfaces:**
- Consumes: Tasks 1–3 and 5.
- Produces (all in `hand_edit.py` unless noted):
  - `class EditError(Exception)`: `field: str | None`, `message: str`.
  - `page_changeset(root: Path, path: str, edited: str, base_sha256: str) -> Changeset`: normalizes CRLF and CR to LF, applies `restore_section` against the current disk text, and returns one `PageEdit`.
  - `details_changeset(registry: Registry, root: Path, sid: str, name: str, aliases_text: str, fields: dict[str, Any], base: str) -> Changeset`. The name has whitespace collapsed and is cut to `MAX_NAME_CHARS`; blank raises `EditError("name", "Enter a name")`. Aliases are one per line, stripped, de-duplicated case-insensitively, with blanks and the new name dropped. On a rename, the old name is appended unless it is already present. If the page's first line is exactly `# <old name>`, a title `PageEdit` (with the page's base) is added.
  - `archive_changeset(registry: Registry, sid: str, bases: dict[str, str]) -> Changeset`: sets the subject to `archived=True`. Every descendant not yet archived gets `archived=True, archived_with=sid`. `subject_bases` gets each changed subject's entry from `bases` where one is given. Archiving an already-archived subject raises `EditError(None, "Already archived")`.
  - `unarchive_changeset(registry: Registry, sid: str, bases: dict[str, str]) -> Changeset`: the subject and every descendant with `archived_with == sid` get `archived=False, archived_with=None`. If an ancestor is archived, it raises `EditError(None, f"Unarchive {ancestor.name} first")`, naming the nearest archived ancestor.
  - `event_changeset(state: AppState, e: Event, form: dict[str, str], base: str) -> Changeset`: raises `EditError` per field with the same messages as Review.
  - `event_removal_changeset(eid: str, base: str) -> Changeset`
  - `topic_new_changeset(root: Path, title: str, body: str) -> tuple[Changeset, str]` returns the changeset and the page path. A title with no letters or digits raises `EditError("title", "Use letters or digits in the title")`. An existing path raises `EditError("title", "A topic page with that name already exists")`. The content is `f"# {title}\n\n{body}"`, with CRLF normalized.
  - `topic_delete_changeset(path: str, base: str) -> Changeset`
  - `@dataclass HandEditResult: sha: str | None; problems: list[str]; empty: bool`
  - `commit_hand_edit(state: AppState, user: User, cs: Changeset, message: str) -> HandEditResult`. It calls `approve`, then `record_push` when there is a push result. `ChecksFailed` becomes `problems` with each message as text, except that any `stale` error is replaced by the one stale text from Global Constraints, shown once. `EmptyChangeset` gives `empty=True`. Any other `ApplyError` or `GitError` gives `problems=[apply_error_text(exc)]`.
  - `overlapping_proposals(db: AppDB, cs: Changeset) -> list[int]`: ids of `ready` proposals whose changeset edits a page path that `cs` edits or removes, or updates or removes an event id that `cs` updates or removes.
  - `web/event_edit.py`: `edit_event_values` (was `_edit_event`), `event_row`, `MAX_SUMMARY_CHARS`, `DEFAULT_CURRENCY` and `_AMOUNT`. They are moved, not copied. `event_row` gains `base: str | None = None` in its returned dict.

- [ ] **Step 1: Write the failing tests** (builders run on `write_repo` trees; `commit_hand_edit` uses the `app`-style git-backed state from `tests/proposals/test_apply.py`'s `ctx` fixture):

```python
def test_page_changeset_restores_section_and_normalizes_newlines()
def test_details_rename_keeps_id_adds_old_alias_and_retitles_page()
def test_details_blank_name_rejected()             # Review Focus 4
def test_details_aliases_cleaned()                 # "  boiler\n\nBoiler\nFurnace2\n" with name "Furnace2" -> ["boiler", "Furnace"(old)]
def test_archive_marks_subtree_with_archived_with()
def test_archive_leaves_already_archived_descendant_alone()
def test_unarchive_restores_only_its_own_cascade()  # water heater archived alone stays archived
def test_unarchive_refused_under_archived_ancestor()
def test_topic_title_without_letters_rejected()    # Review Focus 5
def test_topic_existing_path_rejected()            # Review Focus 5
def test_commit_hand_edit_one_commit_by_user()     # git log: 1 new commit, author = commit_author(user), first line "Edit page: Car"
def test_commit_hand_edit_stale_text()
def test_commit_hand_edit_empty()
def test_overlapping_proposals_finds_ready_page_and_event_overlap()
```

- [ ] **Step 2: Run `uv run pytest tests/test_hand_edit.py -q` and confirm they fail**

- [ ] **Step 3: Implement as the Interfaces block says**

- [ ] **Step 4: Run `uv run pytest -q` and confirm everything passes**

- [ ] **Step 5: Commit** with "Build hand-edit changesets and commit them through approve"

---

### Task 7: Edit page text (subject and topic pages)

**Files:**
- Create: `src/ocrwiki/web/routes/edit.py`; register its router in `src/ocrwiki/web/app.py`
- Create: `src/ocrwiki/web/templates/page_edit.html`
- Modify: `subject.html`, `topic.html` (an "Edit page" link next to the history)
- Move: the `client_with_data` fixture and its constants from `tests/web/test_subjects_ledger.py` into `tests/web/conftest.py`
- Test: `tests/web/test_edit_routes.py`

**Interfaces:**
- Consumes: `page_changeset`, `commit_hand_edit`, `overlapping_proposals`, `collapse_section`, `flash_url(..., "saved", sha)` and `deps.flash`.
- Produces: routes `GET`/`POST /subjects/{sid}/edit` and `GET`/`POST /edit/topic/{path:path}`. The topic path is validated with the same `TOPIC_SEGMENT` rules as `topic_page` (import them, do not copy them).

The form shows the textarea with `collapse_section(current)`, a hidden `base_sha256`, and on subject pages the help line "The ledger section between the markers is filled in automatically; leave the two marker lines where they are." On success it redirects to the page with `flash_url(page, "saved", sha)`, and queues one `deps.flash` per overlapping proposal: "Proposal {id} also changes this; it will need a re-run." On `empty` it redirects with the flash "No changes". On problems it re-renders with status 409 for stale and 400 otherwise, with the posted text in the textarea. A subject without a page gets a 404 from the edit route, and no link.

- [ ] **Step 1: Write the failing tests**

```python
def test_edit_subject_page_commits_and_keeps_section(client_with_data)
def test_edit_topic_page_commits(client_with_data)
def test_edit_with_dirty_repo_shows_dirty_and_keeps_text(client_with_data)   # Review Focus 1
def test_second_tab_gets_stale_and_keeps_text(client_with_data)               # Review Focus 2
def test_broken_markers_rejected(client_with_data)                            # Review Focus 3: deleted, duplicated, typed-inside
def test_edit_needs_csrf(client_with_data)
def test_topic_edit_path_traversal_404(client_with_data)
def test_overlap_notice_names_ready_proposal(client_with_data, ...)
```

- [ ] **Step 2: Run `uv run pytest tests/web/test_edit_routes.py -q` and confirm they fail**

- [ ] **Step 3: Implement the routes and templates**

- [ ] **Step 4: Run `uv run pytest tests/web -q` and confirm everything passes**

- [ ] **Step 5: Commit** with "Edit subject and topic pages by hand"

---

### Task 8: Subject details and events on the subject page

**Files:**
- Modify: `src/ocrwiki/web/routes/edit.py`
- Create: `src/ocrwiki/web/templates/subject_details.html`
- Modify: `_event_row.html` (form actions from a `row_base` variable, plus an optional hidden `base` field), `_events_table.html` and the Review context (pass `row_base=/review/{pid}`), and `subject.html` (editable event rows with their sources still shown, and a "Remove" with `hx-confirm="Remove this event? Its source document stays filed."`)
- Test: `tests/web/test_edit_routes.py`

**Interfaces:**
- Consumes: `details_changeset`, `event_changeset`, `event_removal_changeset`, `event_row`, `subject_sha256`.
- Produces: `GET`/`POST /subjects/{sid}/details`, `POST /subjects/{sid}/event/{eid}` and `POST /subjects/{sid}/event/{eid}/remove`. An event not on that subject is a 404.

In the details form, pack fields are rendered from the type's schema: scalar `string`, `number` and `integer` get inputs, and anything else gets a JSON textarea. Invalid JSON gives `EditError(field, "Enter valid JSON")`. A blank input removes the field. The event routes answer htmx with the row fragment (errors inline, and the stale text above the row) and plain posts with a redirect plus a flash.

- [ ] **Step 1: Write the failing tests**

```python
def test_rename_subject_commits_alias_and_title(client_with_data)
def test_details_blank_name_400_keeps_input(client_with_data)
def test_edit_event_amount_from_subject_page(client_with_data)       # ledger total changes
def test_remove_event_from_subject_page_keeps_raw(client_with_data)
def test_event_edit_stale(client_with_data)                          # rewrite the event file, then post with the old base
def test_event_of_other_subject_404(client_with_data)
def test_review_event_edit_still_works(...)                          # row_base regression: existing Review tests pass
```

- [ ] **Step 2: Run them and confirm they fail**

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run `uv run pytest tests/web -q` and confirm everything passes**

- [ ] **Step 5: Commit** with "Edit subject details and events from the subject page"

---

### Task 9: Archive and unarchive, and what archiving hides

**Files:**
- Modify: `src/ocrwiki/web/routes/edit.py`; create `archive_confirm.html`
- Modify: `src/ocrwiki/web/routes/subjects.py` and `subjects.html` / `_subject_tree.html`: archived subjects are hidden unless `?archived=1`; a link reads "Show archived (N)"; search includes them; each is marked "archived".
- Modify: `subject.html`: an "Archived" line under the title, with an Unarchive button or an Archive button.
- Modify: `src/ocrwiki/web/routes/ledger.py`: the subject filter lists active subjects, then archived ones marked "(archived)". Events and totals are unchanged.
- Modify: `src/ocrwiki/web/routes/review.py` `_event_groups`: group name gets " (archived)" when the subject is archived.
- Test: `tests/web/test_edit_routes.py`, `tests/web/test_subjects_ledger.py`

**Interfaces:**
- Consumes: `archive_changeset`, `unarchive_changeset`, `Registry.descendants` and `subject_sha256`.
- Produces: `GET /subjects/{sid}/archive` (the confirm page, listing descendants that are not yet archived, with a hidden `base-<id>` for the subject and each of them) and `POST /subjects/{sid}/archive`. Also `POST /subjects/{sid}/unarchive`, which carries hidden `base-<id>` fields for the subject and each descendant with `archived_with == sid`.

- [ ] **Step 1: Write the failing tests**

```python
def test_archive_subtree_one_commit(client_with_data)        # house + furnace archived; furnace archived_with == "house"
def test_archived_hidden_from_list_shown_with_toggle_and_search(client_with_data)
def test_archived_subject_page_banner_and_events(client_with_data)
def test_ledger_keeps_archived_events_and_totals(client_with_data)
def test_unarchive_child_under_archived_parent_refused(client_with_data)
def test_unarchive_keeps_separately_archived_child(client_with_data)
def test_review_marks_archived_subject(...)
```

- [ ] **Step 2: Run them and confirm they fail**

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run `uv run pytest -q` and confirm everything passes**

- [ ] **Step 5: Commit** with "Archive and unarchive subjects"

---

### Task 10: New and deleted topic pages

**Files:**
- Modify: `src/ocrwiki/web/routes/edit.py`; create `topic_new.html` and `topic_delete_confirm.html`
- Modify: `subjects.html` (a "New topic page" link) and `topic.html` (a "Delete" link)
- Test: `tests/web/test_edit_routes.py`

**Interfaces:**
- Consumes: `topic_new_changeset` and `topic_delete_changeset`.
- Produces: `GET`/`POST /new/topic`, which redirects to `/topics/<slug>` on success. `GET /delete/topic/{path:path}` is the confirm page with a hidden base. `POST /delete/topic/{path:path}` redirects to `/subjects` with the saved flash.

- [ ] **Step 1: Write the failing tests**

```python
def test_new_topic_commits_page(client_with_data)
def test_new_topic_bad_title_keeps_input(client_with_data)       # Review Focus 5 ("???" and an existing "Heating")
def test_new_topic_titled_new_does_not_shadow_route(client_with_data)  # title "New" -> /topics/new renders the page
def test_delete_unlinked_topic(client_with_data)
def test_delete_linked_topic_refused_names_linker(client_with_data)    # FURNACE_PAGE links heating.md
```

- [ ] **Step 2: Run them and confirm they fail**

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run `uv run pytest -q` and `uv run ruff check` and confirm both pass**

- [ ] **Step 5: Commit** with "Create and delete topic pages by hand"
