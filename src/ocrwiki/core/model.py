"""Core data model: subjects and ledger events."""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field
from ulid import ULID

SourceRef = Annotated[
    str, Field(pattern=r"^(sha256:[0-9a-f]{64}|note:[0-9A-HJKMNP-TV-Z]{26})$")
]


class Subject(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9-]+$")
    type: str
    name: str
    aliases: list[str] = []
    parent: str | None = None
    fields: dict[str, Any] = {}
    extra: dict[str, Any] = {}


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")
    date: date
    subject: str
    kind: str
    summary: str
    sources: list[SourceRef] = Field(min_length=1)
    category: str | None = None
    fields: dict[str, Any] = {}
    tags: list[str] = []
    extra: dict[str, Any] = {}


def new_ulid() -> str:
    return str(ULID())


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "subject"


def unique_id(base: str, taken: set[str]) -> str:
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def event_path(event_id: str) -> str:
    return f"ledger/events/{event_id}.json"


def dump_event(e: Event) -> str:
    return json.dumps(e.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


def load_event(text: str) -> Event:
    return Event.model_validate_json(text)
