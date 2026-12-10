"""Safe markdown rendering for model-written wiki pages.

Raw HTML is disabled at the parser, and every link/image is re-checked here:
only relative (repo) targets, http(s) and mailto survive. Images are never
embedded; they render as plain links so a page cannot make the browser fetch
an arbitrary URL on load.
"""

from __future__ import annotations

from collections.abc import Callable

from markdown_it.token import Token
from markupsafe import Markup

from ocrwiki.wiki.links import EXTERNAL_SCHEMES, has_scheme, make_parser, resolve, split_fragment


def _html(content: str) -> Token:
    tok = Token("html_inline", "", 0)
    tok.content = content
    return tok


def _rewrite_link(href: str, page_path: str, link_map: Callable[[str], str | None]) -> str | None:
    """Final href for a link target, or None if it must not be a link."""
    href = href.strip()
    if has_scheme(href):
        return href if href.lower().startswith(EXTERNAL_SCHEMES) else None
    if href.startswith("#"):
        return href
    resolved = resolve(page_path, href)
    if resolved is None:
        return None
    mapped = link_map(resolved)
    if mapped is None:
        return None
    return mapped + split_fragment(href)[1]


def _image_to_link(tok: Token) -> list[Token]:
    opener = Token("link_open", "a", 1)
    opener.attrs = {"href": str(tok.attrGet("src") or "")}
    text = Token("text", "", 0)
    text.content = tok.content or "image"
    return [opener, text, Token("link_close", "a", -1)]


def _rewrite_children(
    children: list[Token], page_path: str, link_map: Callable[[str], str | None]
) -> list[Token]:
    expanded: list[Token] = []
    for ch in children:
        expanded.extend(_image_to_link(ch) if ch.type == "image" else [ch])
    out: list[Token] = []
    broken = False
    for ch in expanded:
        if ch.type == "link_open":
            final = _rewrite_link(str(ch.attrGet("href") or ""), page_path, link_map)
            if final is None:
                broken = True
                out.append(_html('<span class="broken-link">'))
                continue
            ch.attrs = {"href": final}
            if has_scheme(final):
                ch.attrSet("rel", "noopener noreferrer")
        elif ch.type == "link_close" and broken:
            broken = False
            out.append(_html("</span>"))
            continue
        out.append(ch)
    return out


def render_page(
    markdown: str, page_path: str, link_map: Callable[[str], str | None]
) -> Markup:
    md = make_parser()
    tokens = md.parse(markdown)
    for tok in tokens:
        if tok.type == "inline" and tok.children:
            tok.children = _rewrite_children(tok.children, page_path, link_map)
    return Markup(md.renderer.render(tokens, md.options, {}))
