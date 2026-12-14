# Edit by hand: change the wiki without the AI

Date: 2026-12-14
Status: draft

## Intent

Every change to the data repo goes through an AI proposal today. That is right for
a new document, but heavy for a small change: fixing an amount, adding one
sentence to a page, or putting away a car that was sold. The owner should be
able to make small changes directly in the browser, without spending tokens or
waiting for an agent run.

Direct edits must not weaken what makes the data trustworthy. The ledger section
stays generated, links still resolve, and git history still records who changed
what. A hand edit goes through the same checks and the same one-commit apply path
as an approved proposal. The difference is that the person making the edit is
also the one approving it, so there is no review queue in between.

## How it works today

- Subject pages (`/subjects/{id}`) and topic pages (`/topics/{path}`) are
  read-only. The only hand edits are inside a pending proposal in Review: event
  date, summary, amount and category (`_edit_event`), removing a proposed
  event, and rewriting the text of a page that the proposal already edits
  (`POST /review/{pid}/page`).
- `proposals.apply.approve(ctx, cs, author, message)` takes any `Changeset`,
  runs `decide` (subject decisions plus `run_checks`), writes the planned tree,
  commits once on main as `author`, rebuilds the index and pushes. Under
  `git_lock` it refuses a dirty working tree (`DirtyRepo`).
- A `Changeset` can add events, update committed events (same id), remove
  committed events (`removed_events`), add new subjects and edit or create
  pages. It **cannot** change a committed subject, and it **cannot** delete a
  page.
- `run_checks` already guards what a hand edit needs guarding: the generated
  section between `<!-- ledger:start -->` and `<!-- ledger:end -->`
  (`section_edited`), dead links (`broken_link`), a citation removed from text
  that is still there (`source_dropped`), an edit to a page that changed since
  it was read (`stale`), and pack validation of events (`invalid_event`).
- `PackSet.validate_subject` validates a subject's pack fields, and
  `Registry` validates ids, parents and cycles.
- Every subject must have its page (`page_count`), so deleting a subject's page
  really means deleting the subject.

## Goals

1. **Edit page text** of a subject page or a topic page from the page itself,
   with the generated ledger section kept out of the way.
2. **Edit a subject's details:** name, aliases and pack fields.
3. **Fix or remove a committed event** from the subject page: date, summary,
   amount and category, the same controls Review already has.
4. **Archive a subject** that no longer matters (sold, replaced, demolished),
   and unarchive it. Its page, events and history are kept; it stops showing
   up in the everyday views.
5. **Create and delete topic pages.**
6. Each save is **one commit**, authored by the user, through `approve`. Nothing
   is written unless the checks pass.

## Non-goals

- **Restructuring is deferred.** Changing a subject's parent, moving or
  renaming page paths, and merging or splitting subjects all need the
  `move_page` machinery (path moves, link rewriting, `wiki/_moves.yaml`) that
  is roadmap item 9 ("Upkeep"). This design does not build it, but nothing here
  gets in its way.
- **No permanent delete of subjects.** Archiving is the only way to put a
  subject away. Git history makes even archiving reversible.
- **No hand-entered events.** A new occurrence still goes through Ingest,
  where a note with no file is the light path. (A form for adding an event needs a kind picker, pack fields and a
  note to cite, so it is a design of its own.)
- **No review queue for hand edits** (approach B below). It can come with
  household member roles (roadmap item 2).
- **No editing of raw files, notes, extracted text, packs or the data repo's
  `AGENTS.md`** in the app.
- **No WYSIWYG editor or live preview.** A plain textarea of markdown, like the
  one Review already has.
- **No committing of edits made outside the app** (roadmap item 11). This is a
  separate feature.

## Anti-goals

- A hand edit must never be able to change the generated ledger section, leave
  a dead link, or produce a commit that the checks would reject for a proposal.
- A hand edit must never silently overwrite a change made after the form was
  opened.
- Archiving must never lose data: no event, page, raw file or history goes
  away.

## Approaches

- **A. Save straight from the page (chosen).** The edit forms live on the pages
  themselves. Saving builds a `Changeset` in memory and calls `approve` with it,
  which commits immediately. Check failures re-render the form with the
  messages and the user's text intact. This is the least friction for a
  one-person household, and it reuses the whole apply path.
- **B. Hand edits become proposals.** The same forms, but saving stores the
  changeset as a proposal for the Review queue. One path for every change,
  and the right model once members exist who should not commit unreviewed.
  Today it is an extra approval click on every typo fix. A's save step is a
  single function (`commit_hand_edit`, below); pointing it at the queue later
  is a small change.
- **C. Edit files in `/data` and have the app commit them** (roadmap item 11).
  It suits big restructures in a real editor, but it runs no checks, it is
  only for people with shell access, and it does nothing for the browser.
  Kept as its own roadmap item.

The owner picked A.

## Design

### Data model

**`Subject.archived: bool = False` and `Subject.archived_with: str | None =
None`.** These are new top-level fields, not pack fields, because they apply to every subject
type. `archived_with` is set only on a subject that was archived because an
ancestor was (it holds that ancestor's id), so unarchiving the ancestor brings
back exactly the subjects it took with it (see Archive). `Registry.dump` leaves
both out at their defaults, so existing `subjects/subjects.yaml` files do not
change.

**Base hashes, so no change is silently overwritten.** A page edit already
carries `base_sha256`. Hand edits, and agent edits of committed events, get
the same protection for everything else they change:

- `Changeset.event_bases: dict[str, str] = {}`: event id → sha256 of the
  committed `ledger/events/<id>.json` as it was read. Set for every committed
  event the changeset updates or removes.
- `Changeset.subject_bases: dict[str, str] = {}`: subject id → sha256 of the
  committed subject's canonical JSON (`model_dump_json()`), set for every
  `subject_updates` entry. The hash is per subject, not of
  `subjects/subjects.yaml`, so adding an unrelated subject does not make
  the edit stale.
- `removed_pages` entries carry a base too (below).

A missing base means "not checked". That keeps proposals stored before this
change working as they do today.

**`Changeset.subject_updates: list[Subject] = []`.** Replacements for committed
subjects, matched by id. Each entry is the full subject as it should be after
the change. `planned_registry` and `_lenient_registry` apply them to the
committed registry before adding new subjects. The generated ledger section
does not show the subject's name or fields, so an update needs no section
regeneration. The page title is handled under "Subject details".

**`Changeset.removed_pages: list[PageRemoval] = []`**, where `PageRemoval` has
`path: str` and `base_sha256: str`. These are pages to delete. In this design only
paths under `wiki/topics/` are allowed. Subject pages can't be removed, because
subjects are archived instead. `_plan` drops them from the tree, and
`_approve_plan` adds them to `plan.deletes`.

All new fields default to empty, so stored proposals still load. The agent
never sets `subject_updates` or `removed_pages` (its tools do not expose
them). It does set `event_bases`: `propose_event_update` and
`propose_event_removal` record the committed event file's hash when they first
take a committed event into the changeset. As a result, an agent run that read an event
before a hand edit cannot overwrite that edit on approval. The proposal fails
its checks as `stale` instead, and the reviewer re-runs it.

### New and changed checks

In `run_checks`, each reported with a code and a message as today:

- `invalid_subject` (existing code), for each `subject_updates` entry:
  - the id must be in the committed registry;
  - `id`, `type` and `parent` must equal the committed subject's (no type
    changes and no re-parenting in this design);
  - `PackSet.validate_subject` must pass, **but only when the entry changes
    `fields`**. Archiving or renaming a subject whose old fields no longer
    fit the current pack schema must still work. (Event edits keep running
    `validate_event` in full, as Review's inline edits do today.)
  - no two entries share an id, and no entry's id is also a new subject's.
- `stale` (existing code), extended to every base: an `event_bases` entry
  whose event file is missing or has a different hash, a `subject_bases` entry
  whose committed subject is missing or hashes differently, and a
  `removed_pages` entry whose page is missing or hashes differently. These run
  inside `run_checks`, which `approve` calls under `git_lock`, so nothing can
  land between the check and the write.
- `page_count` (existing code), for `removed_pages`: the path must be a valid
  page path under `wiki/topics/`, and it must not also appear in `page_edits`.
- `broken_link`, extended: when the changeset removes pages, every page in the
  planned tree that links to a removed page is reported, not only the pages
  the changeset edits. The message names the linking page so the user can fix
  it first (for example, "wiki/furnace.md links to wiki/topics/old-filters.md,
  which this change deletes").
- `archived_parent` (new code): an unarchived subject, whether committed,
  updated or new, may not have an archived parent. This keeps the archive
  rule below true however a changeset is built, including by the agent
  proposing a new subject under an archived one.

Archiving is not a check. It is an ordinary `subject_updates` entry with
`archived` set.

### Saving: `commit_hand_edit`

One function in a new module `ocrwiki/hand_edit.py`, used by every route below:

```
commit_hand_edit(state, user, cs: Changeset, message: str) -> HandEditResult
```

- It calls `approve(state.ctx, cs, author, message)` with the same author
  format as Review's `_author(user)` (move that helper somewhere both can
  import).
- It returns either success, carrying the commit sha and the push result, or
  the failure: the `CheckError`s for `ChecksFailed`, or the human message for
  `DirtyRepo`, `EmptyChangeset` and the other `ApplyError`s. Review's
  `_apply_error` already maps these to text, so reuse it.
- On success it calls `record_push` like Review does, so the "Not backed up"
  banner keeps working.
- **Commit messages**, one line: `Edit page: <title>`, `Edit subject: <name>`,
  `Edit event: <summary>`, `Remove event: <summary>`, `Archive: <name>`,
  `Unarchive: <name>`, `New topic: <title>`, `Delete topic: <title>`.
  `_message` collapses whitespace, as Review does. `approve` adds a
  `Source:` trailer for every source of every event in the changeset, so an
  "Edit event" commit lists the edited event's sources. That is fine and
  correct, and needs no change to `approve`. Other hand edits have no trailers.
- `EmptyChangeset` (saving with nothing changed) is not an error to the user.
  The form just goes back to the page with "No changes".

**Check messages are written for the agent** ("redo the edit against the
current page"). Show them as they are, but replace a `stale` message on a
hand-edit form with "This changed after you opened it. Your edit is below;
copy what you need, then reload to edit the current version." The user's
input is never thrown away on any error.

Every hand-edit form carries the base hashes of what it shows as hidden
fields: the page's `base_sha256`, the event file's hash, the subject's hash, or
the topic page's hash for a delete. The route builds the changeset from them.
It never re-reads the base at save time, because that would defeat the
check.

**Open proposals that touch the same thing.** With bases on both sides, a
proposal that conflicts with a hand edit fails as `stale` when it is approved,
rather than overwriting it. To make that less of a surprise, after a
successful hand edit the flash message names any `ready` proposal that edits
the same page or updates or removes the same event, and links to it ("Proposal 42 also changes this page; it will need a re-run").
`working` proposals are left out: their stored changeset doesn't hold the
agent's edits until the run ends, and the event bases already cover them.

### Page text

Routes: `GET /subjects/{id}/edit` and `POST /subjects/{id}/edit`;
`GET /edit/topic/{path:path}` and `POST /edit/topic/{path:path}`.

Topic routes use a verb prefix (`/edit/topic/`, `/delete/topic/`, `/new/topic`)
because `GET /topics/{path:path}` matches any path. A suffix like
`/topics/x/edit` would collide with a nested topic named `edit`, and
`/topics/new` with a topic titled "New". Subject ids contain no `/`, so
`/subjects/{id}/...` routes are safe.

- The form shows the page's markdown in a textarea. On a subject page, the
  generated section is **collapsed**: the textarea holds the two marker lines
  with nothing between them, and a line of help text above it says the ledger
  section is filled in automatically and must stay where it is. On save, the
  server puts the current generated contents back between the markers before
  building the `PageEdit`, so `section_edited` passes unless the markers were
  deleted, duplicated or reordered. In that case the user sees the check's
  message.
- A hidden field carries the page's `base_sha256` as of when the form was
  rendered. The `PageEdit` uses it, so `stale` catches an approval that landed
  in between.
- Changeset: one `PageEdit`. `approve` regenerates the ledger section of the
  subject anyway (the page is "affected"), so the stored section is always
  current.
- **Citations:** hand-written prose needs no citation. The commit's author and
  message are its record. `source_dropped` still applies: deleting a citation
  link while keeping the sentence it supports is refused, and rewording the
  sentence is fine. The agent gets a rule for this (see Agent rules).
- An "Edit page" link sits next to the page history on the subject and topic
  pages. A subject with no page yet gets no edit link, because the
  `page_count` check already insists every committed subject has one.

### Subject details

Routes: `GET /subjects/{id}/details` and `POST /subjects/{id}/details`. These
could also be one form on the edit page. That's the builder's call.

- Fields: name, aliases (one per line), and the subject type's pack fields
  rendered from its schema: text and number inputs for scalars, and a
  textarea of JSON for anything nested. Leaving a field blank removes it.
- **Renaming:** the id never changes (the AGENTS.md rule). When the name
  changes, the old name is added to `aliases` unless it is already there, and
  if the page's first line is exactly `# <old name>` it becomes `# <new name>`
  in a `PageEdit` in the same changeset (the same rule
  `Changeset.rename_new_subject` uses for new pages).
- Changeset: one `subject_updates` entry with its `subject_bases` hash (from
  the form's hidden field), plus the optional title `PageEdit`.

### Events

On the subject page's Events table, each row gets an edit control with the
same fields and validation as Review (`_edit_event`: date, summary, amount,
category) and a Remove button with a confirm step.

- Routes: `POST /subjects/{id}/event/{eid}` and
  `POST /subjects/{id}/event/{eid}/remove`. The event must belong to the
  subject in the URL.
- Move `_edit_event`, its constants and the `event_row` rendering it needs
  out of `routes/review.py` into a module both routes share. Do not copy them.
- Changeset: an updated `Event` in `events` (same id), or the id in
  `removed_events`, with the event file's hash in `event_bases` (from the
  form's hidden field). Its sources are unchanged, so it still passes
  `invalid_event`.
- Removing an event never removes its raw file or note. `raw/` is never
  deleted.

### Archive

Routes: `POST /subjects/{id}/archive` and `POST /subjects/{id}/unarchive`.

- **Archiving a subject archives its whole subtree** in one commit. The
  subject gets `archived: true`. Every descendant that is not yet archived gets
  `archived: true, archived_with: <that subject's id>`. Descendants already
  archived are left as they are. A sold car's parts leave with the car. The
  confirm step lists the descendants that will be archived with it.
- **Unarchiving** a subject sets `archived: false` on it, and also unarchives
  every descendant whose `archived_with` is its id. Those descendants get
  `archived: false, archived_with: None`. A descendant archived on its own
  stays archived. Unarchiving is refused, with a message naming the archived
  ancestor, while any ancestor is archived; unarchive that one first.
- A descendant can be archived on its own while its parent stays active (the
  old water heater inside a house you still own). Its `archived_with` stays
  None. If the house is archived later and then unarchived, the water heater
  stays archived.
- With `archived_parent`, the rule "an archived subject's descendants are all
  archived" always holds.
- Each changed subject is a `subject_updates` entry with its
  `subject_bases` hash.
- Archive and unarchive are offered on the subject page, next to the edit
  links.

What archiving changes:

| Where | Active subject | Archived subject |
| --- | --- | --- |
| Subjects list, no search | listed | hidden; a "Show archived (N)" link lists them, marked "archived" |
| Subjects search (`?q=`) | listed | listed, marked "archived" |
| Subject page | as today | an "Archived" line under the title, plus Unarchive; page, events and history unchanged |
| Ledger page and CSV | included | included (it is history; totals stay true); the subject filter lists archived subjects after active ones |
| Links from other pages | resolve | still resolve |
| Agent `list_subjects` / `search` | as today | included with `"archived": true` |

**The agent and archived subjects.** A document can still be about an archived
subject: the bill of sale for the car, a final refund. So the agent can still
match archived subjects, under a rule (see Agent rules). In Review, an event whose subject is archived shows "archived" next to
the subject name, so the reviewer notices. This is a notice, not a check
error.

### Topic pages

- **New:** `GET /new/topic` and `POST /new/topic`, linked from the Subjects
  screen. It takes a title and a body. The path is
  `wiki/topics/<slugify(title)>.md`, and if that is taken the form says so
  (it does not number the slug, because a person picked the title). The body
  starts with `# <title>`. Changeset: one `PageEdit` with `base_sha256=None`.
- **Delete:** a Delete button on the topic page, behind a confirm step, which
  posts to `POST /delete/topic/{path:path}` with the page's hash. Changeset:
  `removed_pages=[PageRemoval(path, base_sha256)]`. If other pages link to it, the extended
  `broken_link` check refuses the delete and lists them. The user edits those
  pages first. Git history keeps the deleted page.

### Agent rules

The agent's rules come from two places. One is `INSTRUCTIONS` in `ai/agent.py`, which is part
of the app and reaches every install. The other is the data repo's `AGENTS.md`, which is copied
from `builtin_packs/AGENTS.md` only when a repo is first created, and which
belongs to the household after that. Add the two new rules to `INSTRUCTIONS`,
so existing installs get them. Also add them to `builtin_packs/AGENTS.md`, so a new
repo's guide is complete. Never edit an existing data repo's `AGENTS.md`.

- "Prose with no citation was written by the owner. Keep it unless a source
  contradicts it, and never add a citation to it that the source doesn't
  support."
- "A subject with `archived: true` was put away (sold, replaced, gone). Prefer
  an active subject. Attach to an archived subject only when the source is
  clearly about it (a sale, a disposal, a late bill), and never propose a new
  subject under an archived one."

### Errors, concurrency and safety

- Every route takes the CSRF token like the rest of the app, and requires a
  logged-in user (`CurrentUser`).
- `approve` already serializes on `git_lock`, refuses a dirty tree, and rolls
  back on any failure. Hand edits add no new locking.
- Paths come from the registry (`page_path`) or the `/topics/` path rules
  `topic_page` already uses. A posted page path is never trusted.
- Forms follow the htmx pattern Review uses: an htmx request gets the fragment
  back, and a plain form post redirects back to the page.

### Style

The forms follow `docs/style.md`: the textarea uses the narrative serif, and
the event row controls use the fact monospace. Buttons are plain text links or
buttons, with no new visual language. "Archive" is worded as putting the
subject away, not deleting it.

## What's left to the builder

- Whether the subject details form sits on its own page or with the page text
  editor.
- The exact layout of the edit controls on the Events table (inline row edit
  as in Review, or a per-row edit page).
- How nested pack fields are edited beyond a JSON textarea, if any type needs
  more.
- Where the shared helpers (`_author`, `_edit_event`, `_apply_error`, event row
  rendering) move to.
- Test layout. At minimum: changeset round-trip with the new fields; each new
  or extended check; `Registry.dump` leaves `archived: false` out; archive and
  unarchive of a subtree, including a separately archived descendant staying
  archived; `validate_subject` skipped when fields don't change; a stale page
  edit keeps the user's text; a stale event, subject or topic-delete is
  refused; an agent proposal that updates an event after a hand edit of it
  fails as `stale`; deleting a
  topic page that is linked is refused; a hand edit is one commit authored by
  the user; the open-proposal notice.
