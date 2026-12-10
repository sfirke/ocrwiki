"""SQLite application database: users, sessions, jobs, proposals and token usage."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    email TEXT,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE sessions (
    id_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX sessions_user ON sessions(user_id);
CREATE TABLE batches (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    label TEXT
);
CREATE TABLE proposals (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER REFERENCES batches(id),
    status TEXT NOT NULL CHECK (status IN
        ('working','ready','failed','approved','rejected','kept')),
    title TEXT NOT NULL,
    source_ref TEXT,
    changeset JSON,
    check_errors JSON,
    chat JSON NOT NULL DEFAULT '[]',
    agent_messages JSON NOT NULL DEFAULT '[]',
    commit_sha TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX proposals_source ON proposals(source_ref, status);
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    payload JSON NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','running','done','failed')),
    error TEXT,
    proposal_id INTEGER REFERENCES proposals(id),
    batch_id INTEGER REFERENCES batches(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX jobs_status ON jobs(status, id);
CREATE TABLE token_usage (
    id INTEGER PRIMARY KEY,
    job_id INTEGER,
    proposal_id INTEGER,
    purpose TEXT NOT NULL CHECK (purpose IN ('extract','write')),
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class User:
    id: int
    username: str
    email: str | None
    password_hash: str
    created_at: str


@dataclass(frozen=True)
class Session:
    id_hash: str
    user_id: int
    csrf_token: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    payload: Any
    status: str
    error: str | None
    proposal_id: int | None
    batch_id: int | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class Proposal:
    id: int
    batch_id: int | None
    status: str
    title: str
    source_ref: str | None
    changeset_json: str | None
    check_errors: Any
    chat: list
    agent_messages: list
    commit_sha: str | None
    error: str | None
    created_at: str
    updated_at: str


def _load(text: str | None) -> Any:
    return None if text is None else json.loads(text)


def _job(row: sqlite3.Row) -> Job:
    d = dict(row)
    d["payload"] = _load(d["payload"])
    return Job(**d)


def _proposal(row: sqlite3.Row) -> Proposal:
    d = dict(row)
    d["changeset_json"] = d.pop("changeset")
    for key in ("check_errors", "chat", "agent_messages"):
        d[key] = _load(d[key])
    return Proposal(**d)


# update_proposal field name -> (column, is_json_encoded)
_PROPOSAL_FIELDS: dict[str, tuple[str, bool]] = {
    "batch_id": ("batch_id", False),
    "status": ("status", False),
    "title": ("title", False),
    "source_ref": ("source_ref", False),
    "changeset_json": ("changeset", False),
    "check_errors": ("check_errors", True),
    "chat": ("chat", True),
    "agent_messages": ("agent_messages", True),
    "commit_sha": ("commit_sha", False),
    "error": ("error", False),
}


class AppDB:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- internals ---------------------------------------------------------
    def _exec(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self._exec(sql, params)
        return rows[0] if rows else None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run a block atomically (BEGIN IMMEDIATE) while holding the connection lock."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            try:
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def migrate(self) -> None:
        with self.transaction():
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= SCHEMA_VERSION:
                return
            for stmt in _SCHEMA.split(";"):
                if stmt.strip():
                    self._conn.execute(stmt)
            self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # -- users ------------------------------------------------------------
    def create_user(self, username: str, password_hash: str, email: str | None = None) -> User:
        rows = self._exec(
            "INSERT INTO users (username, email, password_hash, created_at)"
            " VALUES (?,?,?,?) RETURNING *",
            (username, email, password_hash, utcnow()),
        )
        return User(**dict(rows[0]))

    def get_user_by_name(self, username: str) -> User | None:
        row = self._one("SELECT * FROM users WHERE username=?", (username,))
        return User(**dict(row)) if row else None

    def get_user(self, user_id: int) -> User | None:
        row = self._one("SELECT * FROM users WHERE id=?", (user_id,))
        return User(**dict(row)) if row else None

    def user_count(self) -> int:
        return self._exec("SELECT COUNT(*) FROM users")[0][0]

    def set_password(self, user_id: int, password_hash: str) -> None:
        self._exec("UPDATE users SET password_hash=? WHERE id=?", (password_hash, user_id))

    # -- sessions ---------------------------------------------------------
    def create_session(
        self, id_hash: str, user_id: int, csrf_token: str, expires_at: str
    ) -> Session:
        rows = self._exec(
            "INSERT INTO sessions (id_hash, user_id, csrf_token, created_at, expires_at)"
            " VALUES (?,?,?,?,?) RETURNING *",
            (id_hash, user_id, csrf_token, utcnow(), expires_at),
        )
        return Session(**dict(rows[0]))

    def get_session(self, id_hash: str) -> Session | None:
        row = self._one("SELECT * FROM sessions WHERE id_hash=?", (id_hash,))
        return Session(**dict(row)) if row else None

    def delete_session_by_hash(self, id_hash: str) -> None:
        self._exec("DELETE FROM sessions WHERE id_hash=?", (id_hash,))

    def delete_sessions_for(self, user_id: int) -> None:
        self._exec("DELETE FROM sessions WHERE user_id=?", (user_id,))

    # -- meta -------------------------------------------------------------
    def meta_get(self, key: str) -> str | None:
        row = self._one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else None

    def meta_set(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO meta (key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def meta_delete(self, key: str) -> None:
        self._exec("DELETE FROM meta WHERE key=?", (key,))

    # -- token usage ------------------------------------------------------
    def record_usage(
        self,
        *,
        job_id: int | None,
        proposal_id: int | None,
        purpose: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        self._exec(
            "INSERT INTO token_usage (job_id, proposal_id, purpose, model, input_tokens,"
            " output_tokens, created_at) VALUES (?,?,?,?,?,?,?)",
            (job_id, proposal_id, purpose, model, input_tokens, output_tokens, utcnow()),
        )

    def usage_by_month(self) -> list[tuple[str, str, int, int]]:
        rows = self._exec(
            "SELECT strftime('%Y-%m', created_at) AS month, model,"
            " SUM(input_tokens) AS i, SUM(output_tokens) AS o"
            " FROM token_usage GROUP BY month, model ORDER BY month, model"
        )
        return [(r["month"], r["model"], r["i"], r["o"]) for r in rows]

    def usage_for_proposal(self, proposal_id: int) -> tuple[int, int]:
        row = self._exec(
            "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0)"
            " FROM token_usage WHERE proposal_id=?",
            (proposal_id,),
        )[0]
        return (row[0], row[1])

    # -- batches ----------------------------------------------------------
    def create_batch(self, label: str | None = None) -> int:
        return self._exec(
            "INSERT INTO batches (created_at, label) VALUES (?,?) RETURNING id",
            (utcnow(), label),
        )[0][0]

    # -- jobs -------------------------------------------------------------
    def enqueue_job(
        self,
        kind: str,
        payload: Any,
        proposal_id: int | None = None,
        batch_id: int | None = None,
    ) -> Job:
        now = utcnow()
        rows = self._exec(
            "INSERT INTO jobs (kind, payload, status, proposal_id, batch_id, created_at,"
            " updated_at) VALUES (?,?,'queued',?,?,?,?) RETURNING *",
            (kind, json.dumps(payload), proposal_id, batch_id, now, now),
        )
        return _job(rows[0])

    def claim_next_job(self) -> Job | None:
        rows = self._exec(
            "UPDATE jobs SET status='running', updated_at=? WHERE id ="
            " (SELECT id FROM jobs WHERE status='queued' ORDER BY id LIMIT 1) RETURNING *",
            (utcnow(),),
        )
        return _job(rows[0]) if rows else None

    def get_job(self, job_id: int) -> Job | None:
        row = self._one("SELECT * FROM jobs WHERE id=?", (job_id,))
        return _job(row) if row else None

    def list_jobs(self, status: str | None = None) -> list[Job]:
        if status is None:
            rows = self._exec("SELECT * FROM jobs ORDER BY id")
        else:
            rows = self._exec("SELECT * FROM jobs WHERE status=? ORDER BY id", (status,))
        return [_job(r) for r in rows]

    def finish_job(self, job_id: int) -> None:
        self._exec("UPDATE jobs SET status='done', updated_at=? WHERE id=?", (utcnow(), job_id))

    def fail_job(self, job_id: int, error: str) -> None:
        self._exec(
            "UPDATE jobs SET status='failed', error=?, updated_at=? WHERE id=?",
            (error, utcnow(), job_id),
        )

    def requeue_running(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET status='queued', updated_at=? WHERE status='running'",
                (utcnow(),),
            )
            return cur.rowcount

    # -- proposals --------------------------------------------------------
    def create_proposal(
        self,
        title: str,
        source_ref: str | None = None,
        *,
        batch_id: int | None = None,
        status: str = "working",
        changeset_json: str | None = None,
    ) -> Proposal:
        now = utcnow()
        rows = self._exec(
            "INSERT INTO proposals (batch_id, status, title, source_ref, changeset,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?) RETURNING *",
            (batch_id, status, title, source_ref, changeset_json, now, now),
        )
        return _proposal(rows[0])

    def get_proposal(self, proposal_id: int) -> Proposal | None:
        row = self._one("SELECT * FROM proposals WHERE id=?", (proposal_id,))
        return _proposal(row) if row else None

    def update_proposal(self, proposal_id: int, **fields: Any) -> Proposal | None:
        unknown = set(fields) - set(_PROPOSAL_FIELDS)
        if unknown:
            raise ValueError(f"unknown proposal fields: {sorted(unknown)}")
        sets, params = [], []
        for name, value in fields.items():
            column, is_json = _PROPOSAL_FIELDS[name]
            sets.append(f"{column}=?")
            if name in ("chat", "agent_messages") and value is None:
                value = []
            params.append(json.dumps(value) if is_json and value is not None else value)
        sets.append("updated_at=?")
        params += [utcnow(), proposal_id]
        rows = self._exec(
            f"UPDATE proposals SET {', '.join(sets)} WHERE id=? RETURNING *", tuple(params)
        )
        return _proposal(rows[0]) if rows else None

    def find_open_proposal(self, source_ref: str) -> Proposal | None:
        """The oldest open (working, ready or failed) proposal for a source ref."""
        row = self._one(
            "SELECT * FROM proposals WHERE source_ref=? AND status IN"
            " ('working','ready','failed') ORDER BY id LIMIT 1",
            (source_ref,),
        )
        return _proposal(row) if row else None

    def count_proposals(self, status: str) -> int:
        return self._one("SELECT COUNT(*) FROM proposals WHERE status=?", (status,))[0]

    def list_proposals(
        self, status: str | None = None, batch_id: int | None = None
    ) -> list[Proposal]:
        clauses, params = [], []
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        if batch_id is not None:
            clauses.append("batch_id=?")
            params.append(batch_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._exec(f"SELECT * FROM proposals{where} ORDER BY id", tuple(params))
        return [_proposal(r) for r in rows]
