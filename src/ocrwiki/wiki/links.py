"""Link extraction and resolution for wiki pages."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from urllib.parse import unquote

from markdown_it import MarkdownIt
from markdown_it.token import Token

_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
EXTERNAL_SCHEMES = ("http:", "https:", "mailto:")


@dataclass(frozen=True)
class Link:
    target: str
    text: str
    line: int
    kind: str = "link"  # "link" or "image"


def make_parser() -> MarkdownIt:
    """Shared parser: commonmark, raw HTML off, tables on.

    ``validateLink`` is opened up on purpose so that every link, whatever its
    scheme, becomes a link token; the renderer then applies the allow-list
    (see ``render.py``) and the dangerous ones never reach the output.
    """
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    md.validateLink = lambda url: True  # type: ignore[method-assign]
    return md


def has_scheme(target: str) -> bool:
    return bool(_SCHEME.match(target.strip()))


def split_fragment(target: str) -> tuple[str, str]:
    """Return (target without fragment, fragment including '#' or '')."""
    path, hash_, frag = target.partition("#")
    return path, hash_ + frag


def _inline_text(children: list[Token], start: int, closer: str) -> str:
    parts = []
    for tok in children[start:]:
        if tok.type == closer:
            break
        if tok.type in ("text", "code_inline"):
            parts.append(tok.content)
    return "".join(parts)


def extract_links(markdown: str) -> list[Link]:
    """Internal link and image targets, in document order.

    Targets with any URL scheme (http, https, mailto, ...) and bare
    ``#fragment`` links are not repo links and are skipped.
    """
    out: list[Link] = []
    for tok in make_parser().parse(markdown):
        if tok.type != "inline" or not tok.children:
            continue
        line = (tok.map[0] + 1) if tok.map else 0
        for i, ch in enumerate(tok.children):
            if ch.type == "link_open":
                target = str(ch.attrGet("href") or "")
                text = _inline_text(tok.children, i + 1, "link_close")
                kind = "link"
            elif ch.type == "image":
                target = str(ch.attrGet("src") or "")
                text = ch.content
                kind = "image"
            else:
                continue
            if not target or target.startswith("#") or has_scheme(target):
                continue
            out.append(Link(target=target, text=text, line=line, kind=kind))
    return out


def resolve(page_path: str, target: str) -> str | None:
    """Resolve ``target`` against the page's directory to a repo-relative path.

    The ``#fragment`` and ``?query`` are dropped and ``%20``-style escapes are
    decoded. Returns None when the target is not a repo-relative link: it is
    empty (e.g. only a fragment), absolute (``/x``), or climbs above the
    repo root (more ``..`` than the page is deep).
    """
    path = target.split("#", 1)[0].split("?", 1)[0]
    path = unquote(path)
    if not path or path.startswith("/"):
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(page_path), path))
    if joined in (".", "..") or joined.startswith("../"):
        return None
    return joined
