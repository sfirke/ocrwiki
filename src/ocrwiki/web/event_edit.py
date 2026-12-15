"""Template data for one editable event row (Review and the subject page)."""

from __future__ import annotations

from typing import Any

from ocrwiki.core.model import Event
from ocrwiki.hand_edit import DEFAULT_CURRENCY
from ocrwiki.state import AppState


def event_row(state: AppState, e: Event, form: dict[str, str] | None = None,
              errors: dict[str, str] | None = None, *, change: str | None = None,
              base: str | None = None) -> dict[str, Any]:
    """``change`` labels how the event changes the ledger (Review); ``base`` is the
    committed event file's hash a hand edit is made against (subject page)."""
    kind = state.ctx.packs.event_kind(e.kind)
    amount_field = kind.amount_field if kind is not None else None
    money = e.fields.get(amount_field) if amount_field else None
    money = money if isinstance(money, dict) else {}
    values = {"date": e.date.isoformat(), "summary": e.summary,
              "amount": str(money.get("amount") or ""), "category": e.category or ""}
    values.update(form or {})
    return {
        "id": e.id,
        "change": change,
        "kind": kind.label if kind is not None else e.kind,
        "amount_field": amount_field,
        "currency": money.get("currency") or DEFAULT_CURRENCY,
        "vals": values,
        "errors": errors or {},
        "base": base,
    }
