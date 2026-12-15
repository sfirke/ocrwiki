"""Generated ledger section of a wiki page: split, render, replace."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from ocrwiki.core.model import Event, Subject
from ocrwiki.packs.loader import PackSet

START = "<!-- ledger:start -->"
END = "<!-- ledger:end -->"


class SectionError(Exception):
    """The ledger markers are missing, duplicated or out of order."""


def split_page(text: str) -> tuple[str, str, str]:
    if text.count(START) != 1 or text.count(END) != 1:
        raise SectionError("page must contain exactly one ledger start and one end marker")
    s = text.index(START)
    e = text.index(END)
    if e < s:
        raise SectionError("ledger end marker comes before the start marker")
    return text[:s], text[s + len(START):e], text[e + len(END):]


def replace_section(page_text: str, new_inside: str) -> str:
    before, _, after = split_page(page_text)
    return f"{before}{START}\n{new_inside}\n{END}{after}"


def collapse_section(text: str) -> str:
    """The page with nothing between its ledger markers, for a hand-edit textarea;
    unchanged if the page has no valid marker pair."""
    try:
        before, _, after = split_page(text)
    except SectionError:
        return text
    return f"{before}{START}\n{END}{after}"


def restore_section(edited: str, current: str) -> str:
    """Put ``current``'s generated section back between ``edited``'s markers.

    Only when both have a valid pair and ``edited``'s section is blank; otherwise
    ``edited`` is returned unchanged, so the ``section_edited`` check reports it.
    """
    try:
        before, inside, after = split_page(edited)
        current_inside = split_page(current)[1]
    except SectionError:
        return edited
    if inside.strip():
        return edited
    return f"{before}{START}{current_inside}{END}{after}"


def section_unchanged(old_page: str, new_page: str) -> bool:
    return split_page(old_page)[1] == split_page(new_page)[1]


def format_money(cents: int, currency: str) -> str:
    """The one money formatter: ``$1,240.00`` for USD, else ``1,240.00 EUR``. CSV export
    writes bare numbers instead, for spreadsheets."""
    sign = "-" if cents < 0 else ""
    q, r = divmod(abs(cents), 100)
    number = f"{q:,}.{r:02d}"
    return f"{sign}${number}" if currency == "USD" else f"{sign}{number} {currency}"


def _event_cents(event: Event, amount_field: str | None) -> tuple[int, str] | None:
    if not amount_field:
        return None
    value: Any = event.fields.get(amount_field)
    if not isinstance(value, dict) or not value.get("currency"):
        return None
    try:
        amount = Decimal(str(value["amount"]))
    except (KeyError, InvalidOperation):
        return None
    if not amount.is_finite():
        return None
    try:
        cents = int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except InvalidOperation:  # more digits than the default decimal context holds
        return None
    return cents, str(value["currency"])


def _line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _text(text: str) -> str:
    """Single-line markdown-safe text. ``<`` is entity-escaped so generated
    markdown can never contain a ledger marker (or any raw HTML)."""
    return _line(text).replace("\\", "\\\\").replace("<", "&lt;")


def _cell(text: str) -> str:
    return _text(text).replace("|", "\\|")


def _source_cell(refs: list[str], page_path: str, raw_names: Mapping[str, str]) -> str:
    base = posixpath.dirname(page_path)
    out = []
    for ref in refs:
        name = raw_names.get(ref)
        if name is None:
            out.append(_cell(ref))
            continue
        rel = posixpath.relpath(posixpath.join("raw", name), base or ".")
        text = "note" if ref.startswith("note:") else "source"
        out.append(f"[{text}]({quote(rel)})")
    return ", ".join(out)


def render_ledger_section(
    subject: Subject,
    events: list[Event],
    page_path: str,
    packs: PackSet,
    raw_names: Mapping[str, str],
) -> str:
    if not events:
        return "_No events yet._"
    ordered = sorted(events, key=lambda e: (e.date, e.id), reverse=True)
    lines = [f"Last event: {ordered[0].date.isoformat()} — {_text(ordered[0].summary)}"]

    last_by_label: dict[str, str] = {}
    totals: dict[str, int] = {}
    rows = []
    for e in ordered:
        kind = packs.event_kind(e.kind)
        label = kind.label if kind else e.kind
        last_by_label.setdefault(label, e.date.isoformat())  # ordered is newest first
        got = _event_cents(e, kind.amount_field if kind else None)
        amount = ""
        if got:
            amount = _cell(format_money(*got))
            totals[got[1]] = totals.get(got[1], 0) + got[0]
        rows.append(
            f"| {e.date.isoformat()} | {_cell(label)} | {_cell(e.summary)} | {amount} | "
            f"{_source_cell(e.sources, page_path, raw_names)} |"
        )
    for label in sorted(last_by_label):
        lines.append(f"Last {_text(label)}: {last_by_label[label]}")
    for currency in sorted(totals):
        lines.append(f"Total: {_text(format_money(totals[currency], currency))}")
    # A list, so each fact renders on its own line.
    head = "\n".join(f"- {x}" for x in lines)
    header = "| Date | Kind | Summary | Amount | Source |"
    table = [header, "| --- | --- | --- | --- | --- |", *rows]
    return head + "\n\n" + "\n".join(table)
