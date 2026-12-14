# AI Maintenance Wiki — Design

> Copy of the Claude Doc "AI Maintenance Wiki — Design" as of 2026-12-09
> (https://claude.ai/artifact/SzT53UXb7sY5URc3nqwCix). The doc is the living
> version; update this copy when it changes.

## Vision

ocrwiki (working name) is a self-hosted app that turns invoices, bills, photos and quick notes about a home and its vehicles into a growing maintenance history: readable wiki pages backed by a structured event log, all kept in git so every AI edit can be reviewed and undone.

- **Who it's for:** one household, run by someone comfortable with Docker. It's single-tenant, so there's one deployment per household. v1 has one account; other household members join by invite later.
- **What goes in:** PDFs, phone photos of receipts, and free text ("replaced furnace filter today, $22"), one occurrence at a time (a bulk import of a backlog is deferred).
- **What comes out:** a page per subject (furnace, roof, paint colors, or for a car oil changes, tires, etc.) with its story and history, a ledger you can sort and total, and answers to questions like "where'd we buy the snow tires?"
- **Where you use it:** a minimal web UI. An MCP endpoint, so the Claude app and other agents can read and propose changes, comes after v1.
- **Inspiration:** Karpathy's LLM Wiki pattern, in which an LLM compiles raw sources into a persistent, linked markdown wiki, plus a ledger for the numbers.

Home and vehicles ship as packs on a generic core. Later, any other domain where dated events happen to things (pets, a garden, a small equipment fleet) can be added as a custom pack, written by hand or drafted by the AI, without code changes.

## Data model

All of a household's data lives in one git repo with seven parts. The ledger is the source of truth for facts and numbers; the wiki holds the narrative. Subject pages never restate ledger facts in prose: the app renders those sections from the ledger, so the two can't disagree.

| Path | Holds | Written by | In git as |
| --- | --- | --- | --- |
| `raw/` | Original files, never edited, named by content hash (`sha256.pdf`) | App, when a proposal is approved | Git LFS |
| `extracted/` | Per document: its text (from the PDF's text layer, or read by a vision model) plus a JSON file of extracted fields | Extraction worker, committed on approval | Plain git |
| `ledger/events/` | One JSON file per event, named `<ulid>.json` (see Types and packs) | Approved proposals | Plain git |
| `subjects/subjects.yaml` | Registry of subjects (the furnace, a mechanic) with stable IDs, type, aliases, parent and typed fields | Approved proposals; users | Plain git |
| `packs/` | Enabled packs: subject types, event kinds, fields, page templates, extraction hints | App on enable | Plain git |
| `wiki/` | Markdown pages: one per subject, plus overview and topic pages. Each subject page has a generated ledger section; the rest is narrative with every claim linked to its source document | App (generated sections); agent (narrative) | Plain git |
| `AGENTS.md` | Page formats, ingest steps, linking rules, and how to match documents to existing subjects | Admin, starting from a template | Plain git |

- **One file per event:** each event's diff stands alone, `git log` on its file is that event's history, and no merge driver is needed.
- **Generated page sections:** each subject page holds a block between `<!-- ledger:start -->` and `<!-- ledger:end -->` markers with its event history, totals and last service, rendered from the ledger. The app rewrites it after every approval, and the agent never edits inside the markers.
- **Two SQLite files, neither in git:**
  - `index.db` is a cache for queries and full-text search, rebuilt from the event files and the subject registry at startup and after each approval. Deleting it is always safe.
  - `app.db` holds app state that doesn't belong in the data repo: the account and its password hash, sessions, the job queue, and pending proposals. It is the one file outside git that must persist. If it's lost, approved data is intact; you lose pending proposals and run setup again.
- **Provenance:** every event and wiki claim carries a source (document hash or note ID), so any fact can be traced to its receipt.

## Repos, storage and backup

The code is public, each household's data repo is private, and one git push to a private remote with Git LFS backs up everything.

- **App repo (public):** code, Dockerfile, published image, and templates (AGENTS.md, built-in home and vehicle packs). Docker image pushed to Docker Hub or a similar registry.
- **Data repo (private, one per household):** created by the app on first run if `/data` is empty. That run does `git init`, writes `.gitattributes` with `raw/** filter=lfs diff=lfs merge=lfs -text`, adds the template folders, and makes the first commit. The app only ever commits to main; there are no branches.
- **Remote (optional but encouraged):** `DATA_REMOTE=git@github.com:sam/ocrwiki.git`. The app pushes after each approval. GitHub Free includes 10 GiB of LFS storage and 10 GiB of bandwidth a month. Set the LFS budget to $0 so overages block instead of billing.
- **Quick start:** a single `docker run` command with a bind mount, `./data:/data`, rather than a named volume, so the files stay visible and can be backed up with ordinary tools.
- **Backup visibility:** the UI shows a "Not backed up" banner until a remote is configured.
- **Avoid:** CI jobs or redeploys that re-clone the data repo, because each clone counts against the LFS bandwidth quota.
- **Deferred, Export:** a button that downloads the repo plus raw files as a zip.
- **Deferred, S3 storage:** an optional S3-compatible backend for raw files (R2, B2, Spaces, MinIO) behind a small storage interface. Since files are named by content hash, migrating is one upload pass.
- **Deferred, last in line, manual edits:** files in `/data` edited outside the app leave the working tree dirty. Before its next write, the app detects that and commits it as a "manual edit" by the admin, then rebuilds the cache.

## App architecture

The app is one container running one process. FastAPI serves the web UI, and a job runner inside the same process handles extraction and agent runs. Both go through the same tool layer, so when an MCP server is added later, agents follow the same rules as the browser.

The web UI is a thin front end over the shared tools. Every approved proposal becomes one commit on main.

- **Web:** FastAPI serves server-rendered Jinja templates with HTMX for partial updates, with no JavaScript build step. Uvicorn runs with one worker, so there is exactly one job runner.
- **Job runner:** async tasks in the same process pick up rows from a jobs table in SQLite, and HTMX polls their status. Unfinished jobs resume on startup. CPU-heavy steps (PDF text extraction, PDF rendering, image resizing) run in a thread pool so pages stay responsive.
- **Git:** git and git-lfs ship in the image and are called through subprocess. An in-process lock serializes git operations, and every write is a commit on main.
- **HTTPS:** put Caddy, or an existing reverse proxy or tunnel, in front of the container. Session cookies are Secure, so the UI needs HTTPS; the Claude app connection will need it too.
- **Where it runs:** anywhere that keeps one container running with a persistent volume: a VPS, a home server or NAS, Fly.io, Railway. Scale-to-zero platforms are a poor fit, because git and SQLite need a local disk and background jobs need the process to stay up. Images are built for amd64 and arm64.
- **Screens in v1:** Ingest (one form per occurrence: files, what happened, or both), Review (one proposal), Subjects (a subject's page plus its events), Ledger (sortable table), Settings (account, git remote, backup status, packs, token log).
- **Deferred screens:** Ask, only if the MCP server doesn't already cover it (see Roadmap).

## AI flow

The AI never writes to main directly. Each ingest becomes a proposal, a pending changeset held in `app.db`, that the owner approves, edits or rejects in the Review screen. Approving writes the whole changeset as one commit, so git history holds only approved changes.

1. **Inbox:** each file is hashed (an item can hold several). A known hash is an exact copy, so it's flagged as a duplicate and stops there. Otherwise it's held in a staging folder outside the repo, and a job is queued. Each item (one occurrence: its files and the owner's note) queues one job.
2. **Extract:** if a PDF has a text layer, its text comes from `pdftotext` with no model call. Photos, scans and PDFs without text go to a vision model. A model then turns the text into the fields the enabled packs define. Results are kept with the proposal and never recomputed unless asked.
3. **Match subjects:** the agent matches the document to existing subjects by name, aliases and fields, following the matching rules in AGENTS.md. Good prompts should get most of these right, but any subject the agent would create is marked as new rather than created quietly.
4. **Propose:** the agent reads AGENTS.md, the subject registry, the enabled packs and the relevant pages, then builds the changeset: event files, new subjects, narrative page edits, and the raw and extracted files. Every event and claim cites its source. One document can touch several subjects: an invoice covering the furnace and the water heater becomes an event for each, both citing the same file, plus edits to both pages.
5. **Check:** before a proposal is offered, code confirms that no internal link is broken, each subject has exactly one page, nothing was written inside a generated ledger section, and no cited source disappears from a page unless the text citing it was removed.
6. **Review:** new subjects come first, each its own decision: accept, rename, or match to an existing subject instead. Below them, events show as a table grouped by subject and page changes as a diff. Small fixes (a date, an amount, a word on a page) are made inline. Approve writes the changeset to main as one commit authored by the approver, rebuilds the cache and the generated page sections, and pushes to the remote. Reject discards the changeset and the staged file. Keep document only commits just the raw and extracted files.

- **Stale proposals:** approvals run one at a time under the git lock, so there is nothing to rebase. If a page a proposal edits has changed since the proposal was made, Review marks it stale and the agent redoes that page edit against the current page.
- **An item is one occurrence:** its files and the owner's note go to one agent run; the note is a source the agent can cite.
- **Bulk import (deferred):** a backlog (often hundreds of documents on day one) goes through the same steps, one proposal per document, but Review shows the batch together. New subjects proposed by several documents are merged so each is decided once, and every document's events appear in one table where you approve all of them or only the checked rows.
- **Revise by chat:** on any proposal, the reviewer can reply in plain words ("Good, but it was the front brakes that got replaced, not the rear"). The agent amends the same changeset, the checks run again, and Review shows the updated diff. Inline edits stay the quick path for a single date, amount or word.
- **Agent loop:** a tool-use loop behind a small provider interface (see Models and providers), calling the shared tool layer. Only `propose_*` and `add_event` write, and only to the pending changeset.
- **Deferred parts of the flow:**
  - **Semantic duplicate check:** the extracted date, vendor, amount and line items are compared with existing documents and events, to catch the same work on a quote, an invoice and a payment receipt, or a bill scanned twice. A likely match doesn't stop the ingest: the proposal names it and suggests discarding the upload or hiding it as a duplicate, which keeps the file as an extra source on the existing event and adds no event.
  - **Proposals over MCP:** a Claude-app session that says "log that I rotated the tires today at 61,500 mi" produces a proposal through the same path.

## Models and providers

The household brings its own Anthropic API key. In v1 the model for each of the two jobs is set by an environment variable, with a suggested default.

| Job | What it does | Env var | Suggested default |
| --- | --- | --- | --- |
| Extraction | Reads a photo or scan, or turns a PDF's text layer, into pack fields | `EXTRACT_MODEL` | Newest Haiku-class model |
| Writing | Matches subjects, proposes events and page narrative | `WRITE_MODEL` | Newest Sonnet-class model |

- **Retired models:** if a configured model is retired, its jobs fail with a message naming the env var, instead of switching models silently.
- **Cost:** each job records the model and its input and output tokens. The job log totals them per ingest and per month, so the cost of a typical document comes from real use rather than an estimate.
- **Deferred, model menus:** Settings → AI fills a menu per job from the provider's own models endpoint (for Anthropic, `GET /v1/models`), cached for a day, newest first, retired models left out, so a new model shows up without an app update.
- **Deferred, other providers:** the agent loop talks to a provider interface, never to a vendor SDK directly. v1 ships the Anthropic adapter. An OpenAI-compatible adapter (OpenRouter, DeepSeek) comes later, because tool calling and image input differ between providers and each needs its own pass through the extraction tests.

## Restructuring the wiki (deferred)

v1 builds page paths from the registry, so the hierarchy holds from day one; the tools for moving, splitting and merging pages come later. When they do, the rules for when live in AGENTS.md, and code makes every move consistent, so a weak prompt can't leave broken links.

- **Hierarchy comes from data (v1):** subject pages live at paths built from the registry's parent chain, e.g. `wiki/home/hvac/furnace.md`. Later, moving the furnace under a new "mechanical room" subject is a one-line change to `subjects.yaml`, and the app moves the files and fixes the links.
- **Free-form pages:** overview and topic pages (seasonal checklist, contractor notes) live in `wiki/topics/`. The agent may create, split, merge or rename them.
- **`move_page` tool:** the model decides what to move; code does the `git mv`, rewrites every link to the page, and records the old path in `wiki/_moves.yaml` so old links still resolve.
- **Separate proposals:** a restructure never rides along with an ingest, though an ingest might suggest one. It comes from the cleanup pass or from a request ("split the HVAC page by system") and shows up in Review as moves plus link changes.
- **Checks:** the same checks every proposal passes (AI flow, step 5).
- **Prompt vs. code:** AGENTS.md is loaded into the agent's system prompt and says when a restructure is worth proposing, for example a page covering several subjects or growing past a set length. The household can edit those rules.

## Auth

In v1, one admin signs in with a password and a session cookie. Later, other household members join by invite link, and agents get scoped API keys that can only propose changes. Password recovery happens on the server's command line, so no email setup is needed.

### Admin and users

- **First run (v1):** the container prints a one-time setup token to its logs. The `/setup` page asks for it and creates the admin account.
- **Storage (v1):** passwords are hashed with Argon2id. Logins use a server-side session in an HttpOnly, Secure, SameSite=Lax cookie, with CSRF tokens on HTMX POSTs and rate-limited login attempts.
- **Deferred, inviting users:** the admin creates an invite under Settings → Users and copies a link like `https://wiki.example/invite/<token>`. Opening it lets the person choose a username and password, and the invite is then used up. No email server is needed: send the link however you like. Unused invites can be revoked.
- **Deferred, invite tokens:** 32 random bytes (`secrets.token_urlsafe(32)`), stored only as a SHA-256 hash, single-use, expiring after 72 hours. A random UUIDv4 is also hard to guess, but a token built for the purpose makes these guarantees explicit, and a leaked database can't be used to redeem one. The same mechanism produces admin-issued password-reset links.
- **Deferred, roles:** admin (users, settings, git remote, backups, plus everything a member can do) and member (upload, review, approve, and manage their own API keys). The person who approves a proposal is the commit author.
- **Later still:** optional TOTP two-factor and a read-only viewer role.

### API keys for agents (deferred, with MCP)

- **Who creates keys:** each user creates their own under Settings → API keys and hands them to their agents. The admin can also create one from the CLI: `ocrwiki apikey create --user sam --name claude-code --scope propose`.
- **Format and storage:** `ocw_` plus a 32-byte random value. A key is shown once and stored as a SHA-256 hash with its prefix, owner, name, scope, created date and last-used date.
- **Scopes:** read (search, read pages, query the ledger) and propose (read access plus creating proposals). No key can approve: only a signed-in person does.
- **Attribution:** a key acts as its user. Commits from its proposals carry the approver as author and the key's name in an `Agent:` trailer, so the history shows who asked for each change. The admin can list and revoke anyone's keys.
- **Header:** `Authorization: Bearer ocw_…`. Claude Code and other clients that can send headers use it directly.

### Claude app connection (deferred, after MCP)

- **Header support:** static API-key headers are in beta in Claude's custom connector dialog and available to a limited set of organizations; recheck this when the work starts. Where an account doesn't have the header option, the connector needs OAuth.
- **Plan:** API-key auth ships with the MCP server. A minimal built-in OAuth 2.1 server (authorization code with PKCE and dynamic client registration) follows, whose consent screen is the owner's normal login. Tokens issued this way get the propose scope.
- **Reachability:** the server must be reachable over public HTTPS.

### Recovery and secrets

- **Password reset (v1):** `docker exec app ocrwiki reset-password <username>` prompts for a new password and ends all sessions. Anyone with shell access already controls the data, so no email flow is needed.
- **Revoking keys (with API keys):** `ocrwiki apikey revoke --all` for a suspected leak.
- **`.env` holds:** `SECRET_KEY` (session signing), `ANTHROPIC_API_KEY`, and the model choices `EXTRACT_MODEL` and `WRITE_MODEL`. Neither secret is ever sent to the browser.

## Types and packs

Domain knowledge lives in packs, not in code. The engine knows only subjects, events and sources. Packs define the kinds of subjects, their fields, and how to read their documents. The home and vehicle packs ship with the app.

### Core engine

- **Subject:** id, type, name, aliases, parent, fields (typed by the pack), extra.
- **Event:** id (ULID), date, subject, kind, summary and sources, plus pack-defined fields, tags and extra. Every event cites at least one source; an event entered by hand cites its note. Each event is stored as its own file, `ledger/events/<ulid>.json`.
- **Field types:** text, number, money, date, quantity with unit, enum, file, and reference (to a subject of a given type).
- **One built-in kind:** note. Every other kind comes from a pack.
- **Rule:** core code never mentions a pack's vocabulary. CI pushes a deliberately unusual test pack (a garden journal) through ingest to catch anything domain-specific that has crept into the core.

### What a pack defines

| Part | Example from the vehicle pack |
| --- | --- |
| `pack.yaml` | Name, version, description |
| Subject types | `vehicle.vehicle` with subtype (car, truck, motorcycle, bike, e-bike), vin, power (gas, electric, plug-in hybrid, human, e-assist) |
| Contact types | `vehicle.shop` for mechanics, dealers and tire shops |
| Event kinds and their fields | `vehicle.service` with odometer, cost, parts, shop, next_due |
| Categories | `vehicle.oil`, `vehicle.tires`, `vehicle.brakes` |
| Page template | Markdown skeleton for a vehicle page |
| Extraction hints | "Look for VIN, odometer and repair-order number; use the service date, not the invoice date" |
| Agent rules | The pack's section of AGENTS.md: when to create a subject, how to name it |

Packs are YAML, with field definitions written as JSON Schema. The loader validates every enabled pack at startup and shows errors under Settings → Packs. Packs are self-contained: no pack depends on another, so a business used for both the house and the cars is two contact records. That trade-off is accepted.

### Built-in packs

The kinds and fields draw on LubeLogger (service, repair and upgrade records, odometer-based reminders), Homebox and Grocy (per-item maintenance entries with cost and dates), and micasa (vendors, quotes, incidents with severity).

| | home | vehicle |
| --- | --- | --- |
| Subject types | property, system, appliance, structure | vehicle (car, truck, motorcycle, bike, e-bike); odometer optional for bikes |
| Contact type | `home.contractor` | `vehicle.shop` |
| Event kinds | service, repair, upgrade, install, inspection, incident, quote, bill | service, repair, upgrade, inspection, incident, quote, fuel or charge, reading, bill |
| Categories | HVAC, plumbing, water heater, electrical, roof and gutters, exterior and paint, windows and doors, appliances, foundation and basement, solar and battery, safety, pest, yard, septic or sewer, chimney | oil, tires and rotation, brakes, battery (12 V and traction), fluids, filters, wipers, alignment, inspection and emissions, registration and tax, recall, body and glass, charging, drivetrain (chain, belt, motor) |

### Custom packs (deferred)

- **Where they live:** `packs/<name>/` in the data repo. In v1, built-in packs ship in the image and are copied into `packs/` when enabled, so a data repo always contains the definitions its data depends on.
- **Hand-written:** copy the template pack and edit the YAML.
- **AI-drafted:** "I want to track my beehives" becomes a proposal. The agent drafts subject types, kinds, fields, a page template and extraction hints. Review shows the YAML diff and a sample page; approving enables the pack. The same works for adding one type or field to an existing pack.
- **Changing a pack:** new optional fields can be added freely. Renaming or removing a field is a migration proposal, written by the agent, that also rewrites the affected events.
- **Disabling (v1):** a pack whose subjects have events can be hidden but not removed.

## Roadmap

v1 is the ingest-to-review loop in the browser for one account. Everything deferred builds on that loop.

- **Step 0, extraction spike:** before any UI, run the extraction and subject-matching prompts in a script over 30–50 real documents. Record field accuracy, subject-match accuracy and cost per document.
- **v1 (core loop):** data repo bootstrap with LFS; one admin account (setup token, sessions, CLI password reset); pack loader with the built-in home and vehicle packs; Ingest by occurrence (files, notes, or both); text-layer-first extraction with vision fallback; exact-hash duplicate check; subject matching with new subjects as separate decisions; proposals as pending changesets with pre-review checks; Review with inline edits and revise by chat; generated ledger sections on subject pages; Subjects; Ledger; git push to the remote with the "Not backed up" banner; models set by env var; token log.
- **Deferred, roughly in order:**
  1. **Bulk import and batch review:** the backlog flow described under the AI flow.
  2. **Household members:** invite links and admin/member roles.
  3. **Duplicates:** the semantic duplicate check.
  4. **MCP server:** the shared tool layer exposed over MCP with scoped API keys, so Claude Code and other agents can read and propose. This may make the Ask screen unnecessary, since Claude Code or the Claude app could answer "where'd we buy the snow tires?" with the read tools.
  5. **Ask screen:** built only if MCP doesn't already cover it.
  6. **Claude app OAuth:** minimal OAuth 2.1 for accounts without connector header support.
  7. **Models and providers:** model menus filled from the provider's models endpoint; an OpenAI-compatible adapter.
  8. **Custom packs:** hand-written and AI-drafted packs, and pack migrations.
  9. **Upkeep:** wiki restructuring (`move_page`, splits, merges, subject moves); due dates from `next_due` and per-category intervals; a periodic cleanup pass for contradictions, orphan pages and missing costs.
  10. **Storage and access:** Export button; S3-compatible raw storage; a stateless mode for scale-to-zero hosts (`app.db` replicated to S3 with Litestream, LFS files fetched on demand); email-in and a phone share target; TOTP; a read-only viewer role.
  11. **Manual edits:** detect files changed outside the app and commit them as manual edits.
