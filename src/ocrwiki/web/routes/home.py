"""The home page and subject type pictures."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response

from ocrwiki.core.model import Subject
from ocrwiki.index import LedgerFilter
from ocrwiki.state import AppState
from ocrwiki.web.deps import CurrentUser, get_state, render
from ocrwiki.web.routes.files import FILE_CSP
from ocrwiki.wiki.sections import format_money

router = APIRouter()

PICTURE_NAME = re.compile(r"^([a-z0-9-]+(?:\.[a-z0-9-]+)?)\.svg$")
FALLBACK_PICTURE = Path(__file__).parent.parent / "static" / "pictures" / "folder.svg"


def picture_url(qname: str) -> str:
    return f"/pictures/{qname}.svg"


@router.get("/pictures/{name}")
def picture(name: str, request: Request, user: CurrentUser) -> Response:
    """A subject type's picture from its pack, else the folder drawing. Shown with
    <img> and served with FILE_CSP, so a pack's SVG can't run script here."""
    m = PICTURE_NAME.fullmatch(name)
    if m is None:
        return Response("Not found", status_code=404, media_type="text/plain")
    stype = get_state(request).ctx.packs.subject_type(m.group(1))
    data = stype.picture if stype is not None and stype.picture else FALLBACK_PICTURE.read_bytes()
    return Response(data, media_type="image/svg+xml",
                    headers={"Content-Security-Policy": FILE_CSP})


@dataclass(frozen=True)
class Thing:
    """One card on the home page: a top-level subject and the facts of its subtree."""
    subject: Subject
    type_label: str
    picture: str
    facts: tuple[str, ...]  # shown joined by " · ", each part kept on one line


def facts_line(state: AppState, subject_id: str) -> tuple[str, ...]:
    result = state.ctx.index.ledger(LedgerFilter(subject=subject_id, include_descendants=True))
    if not result.rows:
        return ("No events yet.",)
    n = len(result.rows)
    parts = [f"{n} event{'' if n == 1 else 's'}", f"last {result.rows[0].date}"]
    if result.totals:
        parts += [format_money(v, c) for c, v in sorted(result.totals.items())]
    return tuple(parts)


def home_context(state: AppState) -> dict[str, Any]:
    """The top-level things: not archived, no parent, and not a contact type (an
    unknown type counts as a thing). Vendors are left off the home page."""
    packs = state.ctx.packs
    things = []
    for s in state.ctx.registry().subjects:
        stype = packs.subject_type(s.type)
        if s.archived or s.parent is not None or (stype is not None and stype.is_contact):
            continue
        things.append(Thing(subject=s, type_label=stype.label if stype else s.type,
                            picture=picture_url(s.type), facts=facts_line(state, s.id)))
    things.sort(key=lambda t: t.subject.name.casefold())
    return {"things": things}


@router.get("/")
def home(request: Request, user: CurrentUser) -> Response:
    return render(request, "home.html", home_context(get_state(request)))
