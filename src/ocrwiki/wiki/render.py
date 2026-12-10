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
from ocrwiki.wiki.sections import END, START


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
    if mapped is None or not mapped.startswith("/") or mapped.startswith("//"):
        return None
    return mapped + split_fragment(href)[1]


def _alt_text(tok: Token) -> str:
    text = "".join(
        c.content for c in (tok.children or []) if c.type in ("text", "code_inline")
    )
    return text or "image"


def _text_token(content: str) -> Token:
    tok = Token("text", "", 0)
    tok.content = content
    return tok


def _link_tokens(href: str, text: str) -> list[Token]:
    opener = Token("link_open", "a", 1)
    opener.attrs = {"href": href}
    return [opener, _text_token(text), Token("link_close", "a", -1)]


def _rewrite_children(
    children: list[Token], page_path: str, link_map: Callable[[str], str | None]
) -> list[Token]:
    out: list[Token] = []
    stack: list[str] = []  # open wrapper per link: "a" or "span"
    for ch in children:
        if ch.type == "image":
            if stack:  # never nest a link (or image) inside a link
                out.append(_text_token(_alt_text(ch)))
                continue
            # Images are rendered as links, processed like any other link.
            run = _link_tokens(str(ch.attrGet("src") or ""), _alt_text(ch))
            out.extend(_rewrite_children(run, page_path, link_map))
        elif ch.type == "link_open":
            final = _rewrite_link(str(ch.attrGet("href") or ""), page_path, link_map)
            if final is None:
                stack.append("span")
                out.append(_html('<span class="broken-link">'))
                continue
            stack.append("a")
            ch.attrs = {"href": final}
            if has_scheme(final):
                ch.attrSet("rel", "noopener noreferrer")
            out.append(ch)
        elif ch.type == "link_close":
            if stack and stack.pop() == "span":
                out.append(_html("</span>"))
            else:
                out.append(ch)
        else:
            out.append(ch)
    return out


def render_page(
    markdown: str, page_path: str, link_map: Callable[[str], str | None]
) -> Markup:
    # The generated-section markers are bookkeeping, not content.
    markdown = "\n".join(
        ln for ln in markdown.split("\n") if ln.strip() not in (START, END)
    )
    md = make_parser()
    tokens = md.parse(markdown)
    for tok in tokens:
        if tok.type == "inline" and tok.children:
            tok.children = _rewrite_children(tok.children, page_path, link_map)
    return Markup(md.renderer.render(tokens, md.options, {}))
