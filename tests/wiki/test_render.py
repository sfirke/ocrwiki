import re

import pytest
from markupsafe import Markup

from ocrwiki.wiki.render import render_page

SAFE_TAGS = {"p", "a", "span", "ul", "li", "table", "thead", "tbody", "tr", "th", "td"}


def none_map(_):
    return None


def test_script_in_page_is_escaped():
    html = render_page("hi <script>alert(1)</script>\n\n[x](javascript:alert(1))",
                       "wiki/a.md", none_map)
    assert "<script>" not in html and "javascript:" not in html
    assert "&lt;script&gt;" in html
    assert isinstance(html, Markup)


@pytest.mark.parametrize("md", [
    "<img src=x onerror=alert(1)>",
    "text <img src=x onerror=alert(1)> text",
    "<iframe src=\"https://evil.example\"></iframe>",
    "<div onclick=\"x()\">\n\nraw block\n\n</div>",
    "<div onclick=\"x()\">raw html block</div>",
    "[x](JAVASCRIPT:alert(1))",
    "[x](  javascript:alert(1))",
    "[x](java&#115;cript:alert(1))",
    "[x](data:text/html;base64,PHNjcmlwdD4=)",
    "[x](vbscript:msgbox(1))",
    "[x](ftp://host/f)",
    "[x](//evil.example/x)",
    "![x](javascript:alert(1))",
    "<javascript:alert(1)>",
    "[r]: javascript:alert(1)\n\n[x][r]",
])
def test_dangerous_input_is_inert(md):
    html = str(render_page(md, "wiki/a.md", lambda t: "/ok"))
    # Only known-safe tags, and no attribute other than href/rel on <a>.
    assert set(re.findall(r"<([a-zA-Z0-9]+)", html)) <= SAFE_TAGS
    for attrs in re.findall(r"<a\b([^>]*)>", html):
        assert re.fullmatch(r'(\s+(href|rel)="[^"<>]*")+', attrs)
    for href in re.findall(r'href="([^"]*)"', html):
        assert href.startswith(("https:", "http:", "mailto:", "/ok"))


def test_external_link_gets_rel():
    html = render_page("[w](https://example.org/x) [m](mailto:a@b.c)", "wiki/a.md", none_map)
    assert '<a href="https://example.org/x" rel="noopener noreferrer">w</a>' in html
    assert 'href="mailto:a@b.c" rel="noopener noreferrer"' in html


def test_external_image_becomes_link_not_img():
    html = render_page("![alt](https://track.example/p.png)", "wiki/a.md", none_map)
    assert "<img" not in html
    assert '<a href="https://track.example/p.png" rel="noopener noreferrer">alt</a>' in html


def test_relative_image_goes_through_link_map():
    seen = []

    def lm(path):
        seen.append(path)
        return "/files/abc"

    html = render_page("![scan](../raw/abc.png)", "wiki/a.md", lm)
    assert seen == ["raw/abc.png"] and "<img" not in html
    assert '<a href="/files/abc">scan</a>' in html


def test_internal_links_use_link_map_and_keep_fragment():
    seen = []

    def lm(path):
        seen.append(path)
        return "/subjects/furnace"

    html = render_page("[f](home/furnace.md#parts)", "wiki/a.md", lm)
    assert seen == ["wiki/home/furnace.md"]
    assert '<a href="/subjects/furnace#parts">f</a>' in html


def test_broken_links():
    html = render_page("[gone](nope.md) and [out](../../x.md) and [abs](/x)", "wiki/a.md", none_map)
    assert html.count('<span class="broken-link">') == 3
    assert "<a " not in html
    assert '<span class="broken-link">gone</span>' in html


def test_broken_link_text_is_escaped():
    html = render_page("[<b>x</b>](nope.md)", "wiki/a.md", none_map)
    assert "<b>" not in html


def test_fragment_only_link_kept():
    assert '<a href="#sec">s</a>' in render_page("[s](#sec)", "wiki/a.md", none_map)


def test_tables_render():
    html = render_page("| a | b |\n| - | - |\n| 1 | 2 |\n", "wiki/a.md", none_map)
    assert "<table>" in html and "<td>1</td>" in html


def test_table_cell_cannot_inject():
    html = render_page("| a |\n| - |\n| <script>x</script> |\n", "wiki/a.md", none_map)
    assert "<script>" not in html


def test_ledger_section_markers_survive_as_plain_text():
    md = "a\n\n<!-- ledger:start -->\nx\n<!-- ledger:end -->\n"
    html = render_page(md, "wiki/a.md", none_map)
    assert "<!--" not in html


def test_image_inside_link_does_not_mis_nest():
    for md in ("[![i](https://ok.example/i.png)](javascript:1)", "[![i](nope.md)](nope2.md)",
               "[![i](https://ok.example/i.png)](https://ok.example/)"):
        html = str(render_page(md, "wiki/a.md", none_map))
        assert html.count("<a ") <= 1
        assert html.count("<a ") == html.count("</a>")
        assert html.count("<span") == html.count("</span>")
        assert "<img" not in html
    html = str(render_page("[![i](https://ok.example/i.png)](javascript:1)", "wiki/a.md", none_map))
    assert html == '<p><span class="broken-link">i</span></p>\n'


def test_markers_are_stripped_but_content_kept():
    html = render_page("a\n\n<!-- ledger:start -->\nINSIDE\n<!-- ledger:end -->\n", "wiki/a.md",
                       none_map)
    assert "ledger:" not in html and "INSIDE" in html


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "//evil.example/x", "https://x.org", "x"])
def test_link_map_result_is_revalidated(bad):
    html = render_page("[t](b.md)", "wiki/a.md", lambda p: bad)
    assert "<a " not in html and 'class="broken-link"' in html


def test_image_alt_uses_text_not_raw_markdown():
    html = render_page("![a *b* `c`](nope.md)", "wiki/a.md", none_map)
    assert "a b c" in html and "*" not in html
