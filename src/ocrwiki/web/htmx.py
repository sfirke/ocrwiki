"""Small HTMX helpers shared by the routes."""

from __future__ import annotations

from fastapi import Request


def wants_partial(request: Request) -> bool:
    """True for an HTMX swap request (not for a history-restore, which needs the page)."""
    return bool(request.headers.get("HX-Request")) and not request.headers.get(
        "HX-History-Restore-Request"
    )
