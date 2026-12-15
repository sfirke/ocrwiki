"""Template data for one editable event row (Review and the subject page)."""

from __future__ import annotations

from typing import Any

from ocrwiki.core.model import Event
from ocrwiki.core.registry import Registry
from ocrwiki.hand_edit import DEFAULT_CURRENCY
from ocrwiki.packs.loader import PackSet
from ocrwiki.state import AppState


def vendor_links(packs: PackSet, registry: Registry, kind: str,
                 fields: dict[str, Any]) -> list[tuple[str, str]]:
    """(id, name) of the contacts that did an event's work; ids no longer in the
    registry are dropped."""
    return [(s.id, s.name) for s in
            (registry.get(i) for i in packs.vendor_refs(kind, fields)) if s]


def event_row(state: AppState, e: Event, form: dict[str, str] | None = None,
              errors: dict[str, str] | None = None, *, change: str | None = None,
              base: str | None = None, registry: Registry | None = None) -> dict[str, Any]:
    """``change`` labels how the event changes the ledger (Review); ``base`` is the
    committed event file's hash a hand edit is made against (subject page); pass
    ``registry`` when building many rows, so subjects.yaml is read once."""
    kind = state.ctx.packs.event_kind(e.kind)
    amount_field = kind.amount_field if kind is not None else None
    money = e.fields.get(amount_field) if amount_field else None
    money = money if isinstance(money, dict) else {}
    values = {"date": e.date.isoformat(), "summary": e.summary,
              "amount": str(money.get("amount") or ""), "category": e.category or ""}
    values.update(form or {})
    return {
        "vendors": vendor_links(state.ctx.packs, registry or state.ctx.registry(),
                                e.kind, e.fields),
        "id": e.id,
        "change": change,
        "kind": kind.label if kind is not None else e.kind,
        "amount_field": amount_field,
        "currency": money.get("currency") or DEFAULT_CURRENCY,
        "vals": values,
        "errors": errors or {},
        "base": base,
    }
