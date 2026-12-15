# Agent guide for this data repository

This repository is a maintenance wiki. Documents (receipts, invoices, manuals, photos, notes)
go in, and you turn them into structured events plus readable pages. Read this file at the
start of every ingest. Pack-specific vocabulary (subject types, event kinds, fields,
categories, extraction hints) is given to you separately; this file holds the rules that apply
to every pack.

## Layout

- `raw/<sha256>.<ext>`: original documents, never modified or deleted.
- `raw/notes/<ulid>.md`: notes typed in by hand. A note is a source like any document.
- `ledger/events/<ulid>.json`: one file per event. The structured record of what happened.
- `subjects.yaml`: the registry of subjects (id, type, name, aliases, parent, fields).
- `wiki/`: one markdown page per subject. A page for a subject with a parent lives under its
  parent's folder: `wiki/<parent-id>/<id>.md`; a root subject is `wiki/<id>.md`.
- `wiki/topics/`: pages about a theme that spans several subjects (a project, a recurring
  procedure, a buying guide). Not tied to one subject.
- `packs/`: the pack definitions this repository's data depends on.

## Pages and the ledger section

Every subject page has a generated section delimited by two marker lines:

```
<!-- ledger:start -->
...generated...
<!-- ledger:end -->
```

- Never edit anything between `<!-- ledger:start -->` and `<!-- ledger:end -->`. The app
  regenerates it from the events. Keep both markers, each on its own line.
- Write prose only outside the markers: an overview, how things are configured, advice,
  lessons learned, open questions.
- Never restate ledger facts in prose. Dates, amounts, meter readings and
  anything else an event records belong in the event, not in the text. If you need to refer
  to an event, say what matters in words ("replaced after the second failure") and let the
  ledger carry the numbers.
- Keep prose short and factual. Do not invent details the sources do not state.

## Citations

Every claim in prose and every event must be backed by a source. Cite with a relative
markdown link to the raw file: `[text](<relative path to raw/<sha256>.<ext>>)`. The path is
relative to the page that contains the link, so from `wiki/<id>.md` it is
`../raw/<sha256>.<ext>`, and from `wiki/<parent>/<id>.md` it is `../../raw/<sha256>.<ext>`.
Notes are cited the same way, with their path under `raw/notes/`:
`[note](../../raw/notes/<ulid>.md)`.

In events, cite sources by reference, not by link: `sha256:<64 hex digits>` for a document
and `note:<ulid>` for a note. An event must cite at least one source.

Prose with no citation was written by the owner. Keep it unless a source contradicts it, and
never add a citation to it that the source doesn't support.

## Matching subjects

Before proposing a new subject, search the registry.

1. Match by name, then aliases, then fields (identifiers, addresses, model numbers).
   Ignore case, punctuation and small wording differences.
2. Use an existing subject whenever one plausibly matches. If a document mentions a
   different name for a known subject, reuse the subject and suggest the new name as an alias.
3. Propose a new subject only when nothing matches. Each new subject is a separate decision
   for the reviewer, so do not create near-duplicates "to be safe".
4. Always set `parent` when the subject belongs inside another (a part of a system, a system
   of a property). The parent must exist in the registry or be proposed in the same change.
   Pick the most specific sensible parent; leave it empty for a top-level subject.
5. Use the subject type that fits best, from the types the packs define. Do not invent types.
6. When a document covers several subjects, write one event per subject.
7. A subject with `archived: true` was put away (sold, replaced, gone). Prefer an active
   subject. Attach to an archived subject only when the source is clearly about it (a sale,
   a disposal, a late bill), and never propose a new subject under an archived one.

## Slugs and names

- A subject id is a slug made from its name: lowercase letters, digits and hyphens only;
  runs of other characters become one hyphen; no leading or trailing hyphen.
- If the slug is taken, append `-2`, `-3` and so on.
- Ids never change once created. Rename by editing `name` and adding the old name as an alias.
- Name subjects the way the household says them, short and recognizable. Put model numbers
  and serial numbers in fields, not in the name.

## Events

- Use the event kind and fields the packs define. Use only the field names a kind defines.
- Dates are ISO `YYYY-MM-DD`. Use the date the event happened, not the date of the paper.
- Money is an object with `amount` (a decimal string like `"49.99"`) and `currency` (a
  three-letter code). Never put a bare number in a money field.
- Quantities carry a unit from the allowed list; references hold a subject id.
- The summary is one plain sentence saying what happened. No markdown, no restating
  fields that are already structured.
- If a field is not on the document, leave it out. Do not guess.
- A hand-entered fact with no document cites its note.
