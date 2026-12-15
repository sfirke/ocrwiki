# Home page: your things first

Date: 2026-12-14
Status: approved

## Intent

After logging in you should see the things you keep records on: today, the
Hutchins Avenue house and the Odyssey. Each one has a big picture you click to
reach it and everything under it. Vendors (contractors, shops) don't appear on
the home page. An owner cares about a vendor only in the context of work done on
the asset, so vendors are reached from that work: the events that reference them.

## How it works today

- `/` (`home.html`) is a menu: Ingest, Review (with the ready count), Subjects and Ledger.
- `/subjects` is a single tree of all subjects. Contacts have no parent, so
  they show up as top-level entries alongside the house and the car.
- Packs already mark contact types (`SubjectType.is_contact`: `home.contractor`,
  `vehicle.shop`).
- A subject page doesn't list its children. You only see the heat pump under
  the house on `/subjects`.
- Subjects have no picture.

## Goals

- `/` shows one card per **top-level thing**: a subject that is not
  archived, has no parent, and whose type is not a contact type. No type names
  are hard-coded, so a new pack's root types appear without code changes.
- Each card shows a type picture, the name, and a facts line covering the whole
  subtree: number of events, date of the latest event, and total spent.
- Clicking a card opens its subject page, which now has an **Inside** section
  listing its non-archived descendants as a tree.
- The home page has no vendor list. Contacts are reached from the events that
  reference them, and through `/subjects`.

## Non-goals

- Uploaded photos. They come later, and they would replace the picture on the
  same cards.
- A separate dashboard for each thing. The subject page with Inside is the hub.
- Changing `/subjects`. It stays as the full list with filtering and archived
  items, for searching rather than browsing.

## Anti-goals

- Cards spreading. `docs/style.md`'s "rules, not cards" is meant to stop that,
  not to ban cards outright. The top-level things are a real exception: a few
  large, clickable entries are what a card is for. So they are cards, and these
  are the only cards on the page. Inside stays a plain ruled list.
  The cards still follow the rest of the style: paper and ink, a hairline
  border, corners of 2px at most, no shadows or gradients, the picture as an
  ink line drawing, facts in the monospace.
- Vendors on the home page, or given weight alongside the things.

## Approaches

- **A (chosen): `/` becomes the subject view.** Cards for the things, nothing
  else. The menu goes away, since Ingest, Review and Ledger are already in the
  nav. The ready-proposals count stays as one canary line at the top when it is
  above zero.
- B: merge it all into `/subjects` and redirect `/` there. Rejected because the
  filter box and the full tree crowd the pictures.
- C: a hub page for each thing, separate from its subject page. Rejected because
  it means two pages per thing to keep in step, and Inside gives most of the
  benefit.

## Design

- **Pictures come from packs** (my call, following "domain knowledge lives in
  packs"). Any subject or contact type in `pack.yaml` may set an optional
  `picture: pictures/<name>.svg`. The loader reads it and checks that it is a
  plain SVG, then `PackSet` serves it. The built-in packs ship `home.property`
  (a house) and `vehicle.vehicle` (a car). A type without a picture gets an
  engine fallback: a folder drawing. Pictures are served from
  `/pictures/<type>.svg` and shown with `<img>`, never inlined, so a pack
  SVG (later possibly AI-drafted) can't run script; strokes use the ink color.
- **Facts line:** for each top-level thing, `index.ledger(LedgerFilter(subject=id,
  include_descendants=True))` gives the event count, latest date and totals, with
  amounts formatted the way the Ledger formats them. A thing with no events shows
  "No events yet."
- **Home route:** `home()` in `web/app.py` moves into `routes/subjects.py` (or a
  small `routes/home.py`), builds `things` and renders a new
  `home.html`. If there are no things, it shows one sentence pointing to Ingest.
- **Inside section:** `subject_context` adds `children = tree(non-archived
  descendants)`, reusing the `_subject_tree.html` `branch` macro. It sits under
  the fields table, before the page body, and is left out when empty.
- **Breadcrumb:** the first crumb on subject pages becomes **Home → `/`**. The
  nav keeps Subjects for the full list.
- **Tests:** home lists things and no contacts or archived subjects; the facts line rolls up child events; the fallback picture
  appears for a type with no `picture`; the subject page shows Inside with
  descendants and hides archived ones; the pack loader accepts a valid `picture`
  and rejects a missing or non-SVG file.

## Left to the builder

- The exact SVG drawings, the card sizes and the layout at phone width.
- Whether the vehicle picture varies by `subtype` (bike vs. car). It's fine to
  skip that for now.
