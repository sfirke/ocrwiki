"""The Ingest screen: upload documents or write a note; each becomes a proposal."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import Response
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException

from ocrwiki.ingest import MAX_UPLOAD_BYTES, IngestOutcome, accept_files, accept_note
from ocrwiki.web.deps import CurrentUser, get_state, render

MAX_FILES_PER_UPLOAD = 200
MAX_TOTAL_BYTES = 512 * 1024 * 1024  # per upload request, all files together
CHUNK_BYTES = 1024 * 1024
ACCEPT = ".pdf,.jpg,.jpeg,.png,.heic,.webp,image/*"


async def _read_capped(upload: UploadFile, limit: int) -> bytes:
    """At most ``limit + 1`` bytes of an upload, read in chunks: enough to tell that
    a file is too large without holding all of it."""
    parts: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = await upload.read(min(CHUNK_BYTES, limit + 1 - total))
        if not chunk:
            break
        parts.append(chunk)
        total += len(chunk)
    return b"".join(parts)


def _page_context(request: Request) -> dict:
    """What the forms need: the accepted types and subject names for the "For" field."""
    names = sorted({s.name for s in get_state(request).ctx.registry().subjects}, key=str.lower)
    return {"accept": ACCEPT, "subject_names": names}


def _results(request: Request, outcomes: list[IngestOutcome], error: str | None = None,
             status_code: int = 200) -> Response:
    """The results partial (HTMX) or page. An HTMX request always gets a 200, since
    htmx does not swap error responses and the message would never show."""
    is_htmx = bool(request.headers.get("HX-Request"))
    if is_htmx:
        status_code = 200
    db = get_state(request).db
    rows = []
    for o in outcomes:
        p = db.get_proposal(o.proposal_id) if o.proposal_id is not None else None
        rows.append({"o": o, "batch_id": p.batch_id if p else None})
    context = {"rows": rows, "error": error}
    if not is_htmx:
        context |= _page_context(request)
    name = "ingest_results.html" if is_htmx else "ingest.html"
    return render(request, name, context, status_code)


class _UploadRoute(APIRoute):
    """Shows Starlette's own form-parsing 400s (e.g. more than 1000 parts, raised
    while the CSRF check reads the form) as an upload error, not a bare JSON body."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except StarletteHTTPException as exc:
                if exc.status_code != 400 or request.method != "POST":
                    raise
                error = (f"The upload could not be read ({exc.detail}); upload at most "
                         f"{MAX_FILES_PER_UPLOAD} files at a time")
                return await asyncio.to_thread(_results, request, [], error, 400)

        return handle


router = APIRouter(route_class=_UploadRoute)


@router.get("/ingest")
def ingest_page(request: Request, user: CurrentUser) -> Response:
    return render(request, "ingest.html",
                  {"rows": None, "error": None, **_page_context(request)})


@router.post("/ingest/files")
async def ingest_files(
    request: Request,
    user: CurrentUser,
    files: Annotated[list[UploadFile], File()] = [],  # noqa: B006 (FastAPI copies it)
    batch_label: Annotated[str, Form()] = "",
    about: Annotated[str, Form()] = "",
) -> Response:
    files = [f for f in files if f.filename or f.size]
    if not files:
        return _results(request, [], "Choose at least one file to upload", 400)
    if len(files) > MAX_FILES_PER_UPLOAD:
        return _results(request, [], f"Upload at most {MAX_FILES_PER_UPLOAD} files at a time",
                        400)
    if sum(f.size or 0 for f in files) > MAX_TOTAL_BYTES:
        return _results(request, [], "Upload at most 512 MB at a time; split the files "
                                     "into smaller uploads", 400)
    data = [(f.filename or "upload", await _read_capped(f, MAX_UPLOAD_BYTES)) for f in files]
    label = batch_label.strip()[:200] or None

    def finish() -> Response:  # hashing, staging, sqlite: off the event loop
        return _results(request, accept_files(get_state(request), data, label, about))

    return await asyncio.to_thread(finish)


@router.post("/ingest/note")
def ingest_note(
    request: Request, user: CurrentUser, text: Annotated[str, Form()] = "",
    about: Annotated[str, Form()] = "",
) -> Response:
    outcome = accept_note(get_state(request), text, about)
    return _results(request, [outcome])
