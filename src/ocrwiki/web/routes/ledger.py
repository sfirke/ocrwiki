"""The Ledger table (HTMX-sortable) and its CSV export."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from ocrwiki.index import SORT_COLUMNS, LedgerFilter, LedgerResult
from ocrwiki.web.deps import CurrentUser, get_state, render
from ocrwiki.web.event_edit import vendor_links
from ocrwiki.web.htmx import wants_partial
from ocrwiki.web.routes.subjects import error_page
from ocrwiki.wiki.sections import format_money

router = APIRouter()

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n", "＝", "＋", "－", "＠")
CSV_HEADER = ["date", "subject", "kind", "category", "summary", "amount", "currency"]


class BadQuery(Exception):
    """A query parameter that is not valid (answered with a 400 page)."""


@dataclass
class Query:
    filters: LedgerFilter
    subject: str
    kind: str
    category: str
    date_from: str
    date_to: str
    sort: str
    desc: bool

    def params(self, **override: str) -> dict[str, str]:
        values = {
            "subject": self.subject, "kind": self.kind, "category": self.category,
            "from": self.date_from, "to": self.date_to, "sort": self.sort,
            "desc": "1" if self.desc else "0",
        }
        values.update(override)
        return {k: v for k, v in values.items() if v != ""}


def _date(request: Request, name: str) -> str:
    raw = request.query_params.get(name, "").strip()
    if raw:
        try:
            date.fromisoformat(raw)
        except ValueError:
            raise BadQuery(f"{name} must be an ISO date (YYYY-MM-DD)") from None
    return raw


def parse_query(request: Request) -> Query:
    state = get_state(request)
    qp = request.query_params
    sort = qp.get("sort", "date")
    if sort not in SORT_COLUMNS:
        raise BadQuery("unknown sort column")
    desc = qp.get("desc", "1")
    if desc not in ("0", "1"):
        raise BadQuery("desc must be 0 or 1")
    subject = qp.get("subject", "").strip()
    if subject and subject not in state.ctx.registry():
        raise BadQuery("unknown subject")
    kind = qp.get("kind", "").strip()
    category = qp.get("category", "").strip()
    date_from, date_to = _date(request, "from"), _date(request, "to")
    filters = LedgerFilter(
        subject=subject or None, kind=kind or None, category=category or None,
        date_from=date.fromisoformat(date_from) if date_from else None,
        date_to=date.fromisoformat(date_to) if date_to else None,
    )
    return Query(filters, subject, kind, category, date_from, date_to, sort, desc == "1")


def _query(request: Request) -> tuple[Query, LedgerResult]:
    q = parse_query(request)
    result = get_state(request).ctx.index.ledger(q.filters, q.sort, q.desc)
    return q, result


def _sort_url(q: Query, column: str) -> str:
    if column == q.sort:
        desc = "0" if q.desc else "1"
    else:
        desc = "1" if column == "date" else "0"
    return "/ledger?" + urlencode(q.params(sort=column, desc=desc))


@router.get("/ledger", response_class=HTMLResponse)
def ledger(request: Request, user: CurrentUser) -> Response:
    try:
        q, result = _query(request)
    except BadQuery as exc:
        return error_page(request, "Bad request", str(exc), 400)
    state = get_state(request)
    registry = state.ctx.registry()
    headers = [(c, c.capitalize(), _sort_url(q, c)) for c in SORT_COLUMNS]
    context = {
        "q": q,
        "rows": result.rows,
        "vendors": {r.id: vendor_links(state.ctx.packs, registry, r.kind, r.fields)
                    for r in result.rows},
        "totals": [format_money(v, cur) for cur, v in sorted(result.totals.items())],
        "money": format_money,
        "headers": headers,
        "subjects": sorted(registry.subjects, key=lambda s: s.archived),  # active first
        "csv_url": "/ledger.csv?" + urlencode(q.params()),
    }
    template = "_ledger_table.html" if wants_partial(request) else "ledger.html"
    return render(request, template, context)


def neutralise(text: str) -> str:
    """Defuse spreadsheet formula injection in a text cell (summaries are model text)."""
    return "'" + text if text.startswith(FORMULA_PREFIXES) else text


@router.get("/ledger.csv")
def ledger_csv(request: Request, user: CurrentUser) -> Response:
    try:
        _, result = _query(request)
    except BadQuery as exc:
        return error_page(request, "Bad request", str(exc), 400)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CSV_HEADER)
    for r in result.rows:
        amount = f"{Decimal(r.amount_cents) / 100:.2f}" if r.amount_cents is not None else ""
        writer.writerow([
            r.date, neutralise(r.subject_name), neutralise(r.kind),
            neutralise(r.category or ""), neutralise(r.summary), amount, r.currency or "",
        ])
    return Response(
        out.getvalue().encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="ledger.csv"'},
    )
