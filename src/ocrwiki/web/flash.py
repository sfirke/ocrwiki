"""One-line notices after a redirect ("Approved as abc1234"), carried in the query
string as ``?approved=<sha>`` or ``?kept=<sha>``.

Only a commit sha travels, never free text, so a crafted link can't show an
arbitrary message. Templates show it with ``{% include "_flash.html" %}``.
"""

from __future__ import annotations

import re
from urllib.parse import urlencode

from fastapi import Request

from ocrwiki.web.deps import templates

_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_KINDS = {"approved": "Approved as", "kept": "Kept as"}


def flash_url(path: str, kind: str, sha: str) -> str:
    """``path`` with the notice for ``kind`` ("approved" or "kept") and ``sha``."""
    if kind not in _KINDS:
        raise ValueError(kind)
    return f"{path}?{urlencode({kind: sha[:7]})}"


def flash_message(request: Request) -> str | None:
    for kind, label in _KINDS.items():
        sha = request.query_params.get(kind, "")
        if _SHA.match(sha):
            return f"{label} {sha[:7]}"
    return None


templates.env.globals["flash_message"] = flash_message
