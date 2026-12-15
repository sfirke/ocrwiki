"""index.db: a rebuildable SQLite query cache over the data repo."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ocrwiki.core.model import Event, Subject, load_event
from ocrwiki.core.registry import Registry
from ocrwiki.packs.loader import PackSet

log = logging.getLogger(__name__)

SORT_COLUMNS = {
    "date": "e.date",
    "subject": "e.subject",
    "kind": "e.kind",
    "category": "e.category",
    "amount": "e.amount_cents",
}

_SCHEMA = [
    "CREATE TABLE subjects(id TEXT PRIMARY KEY, type TEXT, name TEXT, parent TEXT, json TEXT)",
    """CREATE TABLE events(
        id TEXT PRIMARY KEY, date TEXT, subject TEXT, kind TEXT, category TEXT,
        summary TEXT, amount_cents INTEGER NULL, currency TEXT NULL, json TEXT,
        kind_label TEXT)""",
    "CREATE INDEX events_subject ON events(subject)",
    "CREATE VIRTUAL TABLE fts USING fts5(kind UNINDEXED, ref UNINDEXED, title, body)",
]


@dataclass
class LedgerFilter:
    subject: str | None = None
    include_descendants: bool = True
    kind: str | None = None
    category: str | None = None
    date_from: date | None = None
    date_to: date | None = None


@dataclass
class EventRow:
    id: str
    date: str
    subject: str
    subject_name: str
    kind: str
    kind_label: str
    category: str | None
    summary: str
    amount_cents: int | None
    currency: str | None
    sources: list[str] = field(default_factory=list)
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass
class LedgerResult:
    rows: list[EventRow]
    totals: dict[str, int]


@dataclass
class Hit:
    kind: str
    ref: str
    title: str
    snippet: str


_MAX_CENTS = 2**63  # SQLite INTEGER is signed 64-bit


class _AmountTooLarge(Exception):
    pass


def _cents(value: Any) -> tuple[int, str] | None:
    """(cents, currency) of a money value; None if it has none. Raises
    ``_AmountTooLarge`` for an amount SQLite cannot store."""
    if not isinstance(value, dict):
        return None
    try:
        amount = Decimal(str(value["amount"]))
        cents = int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (KeyError, InvalidOperation, ValueError):
        return None
    if abs(cents) >= _MAX_CENTS:
        raise _AmountTooLarge(str(value["amount"]))
    currency = value.get("currency")
    if not currency:
        return None
    return cents, str(currency)


def _first_heading(text: str, fallback: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip() or fallback
    return fallback


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:80]
    return ""


class Index:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.last_rebuild_errors: list[str] = []

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=30, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn

    def rebuild(self, repo_root: Path, packs: PackSet) -> None:
        root = Path(repo_root)
        reg_path = root / "subjects" / "subjects.yaml"
        registry = Registry.load(reg_path) if reg_path.exists() else Registry()
        errors: list[str] = []

        event_rows: list[tuple[Any, ...]] = []
        seen: set[str] = set()
        fts_rows: list[tuple[str, str, str, str]] = []
        events_dir = root / "ledger" / "events"
        for f in sorted(events_dir.glob("*.json")) if events_dir.is_dir() else []:
            rel = f.relative_to(root).as_posix()
            try:
                e = load_event(f.read_text(encoding="utf-8"))
            except Exception as exc:  # unparseable or invalid: skip, never crash
                log.warning("skipping event file %s: %s", rel, exc)
                errors.append(rel)
                continue
            if e.id in seen:  # a copied file: the first one (by file name) wins
                log.warning("skipping event file %s: duplicate event id %s", rel, e.id)
                errors.append(rel)
                continue
            seen.add(e.id)
            amount = cur = None
            kind = packs.event_kind(e.kind)
            if kind is not None and kind.amount_field:
                try:
                    got = _cents(e.fields.get(kind.amount_field))
                except _AmountTooLarge as exc:
                    log.warning("ignoring the amount of event file %s: %s is too large",
                                rel, exc)
                    errors.append(rel)
                    got = None
                if got:
                    amount, cur = got
            event_rows.append((
                e.id, e.date.isoformat(), e.subject, e.kind, e.category, e.summary,
                amount, cur, e.model_dump_json(), kind.label if kind else e.kind,
            ))
            fts_rows.append(("event", e.id, e.summary, " ".join([e.summary, *e.tags])))

        wiki = root / "wiki"
        for f in sorted(wiki.rglob("*.md")) if wiki.is_dir() else []:
            text = f.read_text(encoding="utf-8", errors="replace")
            rel = f.relative_to(root).as_posix()
            fts_rows.append(("page", rel, _first_heading(text, f.stem), text))
        extracted = root / "extracted"
        for f in sorted(extracted.glob("*.txt")) if extracted.is_dir() else []:
            text = f.read_text(encoding="utf-8", errors="replace")
            fts_rows.append(("doc", f"sha256:{f.stem}", _first_line(text), text))

        subject_rows = [(s.id, s.type, s.name, s.parent, s.model_dump_json())
                        for s in registry.subjects]
        self._replace(subject_rows, event_rows, fts_rows)
        self.last_rebuild_errors = errors

    def create_empty(self) -> None:
        """An index with no rows (the fallback when the repo cannot be indexed)."""
        self._replace([], [], [])

    def _replace(self, subject_rows: list[tuple[Any, ...]], event_rows: list[tuple[Any, ...]],
                 fts_rows: list[tuple[str, str, str, str]]) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table in ("fts", "events", "subjects"):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
                for stmt in _SCHEMA:
                    conn.execute(stmt)
                conn.executemany("INSERT INTO subjects VALUES (?,?,?,?,?)", subject_rows)
                conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)", event_rows)
                conn.executemany("INSERT INTO fts VALUES (?,?,?,?)", fts_rows)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def subjects(self) -> list[Subject]:
        with self._connect() as conn:
            rows = conn.execute("SELECT json FROM subjects ORDER BY id").fetchall()
        return [Subject.model_validate_json(r["json"]) for r in rows]

    def events_for(self, subject_id: str) -> list[Event]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT json FROM events WHERE subject=? ORDER BY date DESC, id",
                (subject_id,),
            ).fetchall()
        return [load_event(r["json"]) for r in rows]

    def ledger(
        self, filters: LedgerFilter, sort: str = "date", desc: bool = True
    ) -> LedgerResult:
        if sort not in SORT_COLUMNS:
            raise ValueError(f"cannot sort by {sort!r}")
        col = SORT_COLUMNS[sort]
        direction = "DESC" if desc else "ASC"
        where: list[str] = []
        params: list[Any] = []
        with self._connect() as conn:
            if filters.subject is not None:
                ids = [filters.subject]
                if filters.include_descendants:
                    ids = self._with_descendants(conn, filters.subject)
                where.append(f"e.subject IN ({','.join('?' * len(ids))})")
                params += ids
            if filters.kind:
                where.append("e.kind = ?")
                params.append(filters.kind)
            if filters.category:
                where.append("e.category = ?")
                params.append(filters.category)
            if filters.date_from:
                where.append("e.date >= ?")
                params.append(filters.date_from.isoformat())
            if filters.date_to:
                where.append("e.date <= ?")
                params.append(filters.date_to.isoformat())
            clause = f"WHERE {' AND '.join(where)}" if where else ""
            order = f"{col} IS NULL, {col} {direction}, e.date DESC, e.id"
            rows = conn.execute(
                "SELECT e.*, s.name AS subject_name FROM events e "
                f"LEFT JOIN subjects s ON s.id = e.subject {clause} ORDER BY {order}",
                params,
            ).fetchall()

        out: list[EventRow] = []
        totals: dict[str, int] = {}
        for r in rows:
            event = load_event(r["json"])
            out.append(EventRow(
                id=r["id"], date=r["date"], subject=r["subject"],
                subject_name=r["subject_name"] or r["subject"], kind=r["kind"],
                kind_label=r["kind_label"] or r["kind"], category=r["category"],
                summary=r["summary"], amount_cents=r["amount_cents"],
                currency=r["currency"], sources=list(event.sources),
                fields=event.fields,
            ))
            if r["amount_cents"] is not None and r["currency"]:
                totals[r["currency"]] = totals.get(r["currency"], 0) + r["amount_cents"]
        return LedgerResult(rows=out, totals=totals)

    @staticmethod
    def _with_descendants(conn: sqlite3.Connection, subject: str) -> list[str]:
        rows = conn.execute(
            "WITH RECURSIVE d(id) AS (SELECT ? UNION "
            "SELECT s.id FROM subjects s JOIN d ON s.parent = d.id) SELECT id FROM d",
            (subject,),
        ).fetchall()
        return [r["id"] for r in rows]

    def search(self, q: str, limit: int = 20) -> list[Hit]:
        tokens = q.split()
        if not tokens:
            return []
        match = " ".join('"' + t.replace('"', '""') + '"' for t in tokens)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT kind, ref, title, snippet(fts, 3, '[', ']', '...', 12) AS snip "
                "FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT ?",
                (match, limit),
            ).fetchall()
        return [Hit(r["kind"], r["ref"], r["title"], r["snip"]) for r in rows]
