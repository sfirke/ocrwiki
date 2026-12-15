"""The home page and subject type pictures."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import Response

from ocrwiki.web.deps import CurrentUser, get_state
from ocrwiki.web.routes.files import FILE_CSP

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
