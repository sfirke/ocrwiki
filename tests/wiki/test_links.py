import pytest

from ocrwiki.wiki.links import Link, extract_links, resolve


def test_resolve():
    assert resolve("wiki/home/hvac/furnace.md", "../hvac.md") == "wiki/home/hvac.md"


def test_resolve_strips_fragment_query_and_decodes():
    assert resolve("wiki/a.md", "b%20c.md#sec?x") == "wiki/b c.md"
    assert resolve("wiki/a.md", "b.md?x=1#y") == "wiki/b.md"
    assert resolve("wiki/a/b.md", "./c/../d.md") == "wiki/a/d.md"


@pytest.mark.parametrize("target", [
    "../../x.md", "../../../etc/passwd", "../..", "%2e%2e/%2e%2e/x.md",
    "/abs.md", "", "#frag",
])
def test_resolve_returns_none_for_non_repo_targets(target):
    assert resolve("wiki/a.md", target) is None


def test_resolve_may_reach_root_exactly():
    assert resolve("wiki/a.md", "../README.md") == "README.md"


def test_extract_links():
    md = (
        "# T\n\n"
        "See [furnace](furnace.md) and [web](https://x.org) and [m](mailto:a@b.c).\n\n"
        "Also [other](../b.md#top) and [anchor](#here)\n\n"
        "![pic](../raw/a.png)\n"
    )
    assert extract_links(md) == [
        Link("furnace.md", "furnace", 3),
        Link("../b.md#top", "other", 5),
        Link("../raw/a.png", "pic", 7, "image"),
    ]


def test_extract_links_ignores_other_schemes_and_code():
    md = "[x](javascript:alert(1)) [y](ftp://h/f) `[z](z.md)`\n\n```\n[w](w.md)\n```\n"
    assert extract_links(md) == []


def test_extract_links_text_with_formatting():
    assert extract_links("[**bold** `code`](a.md)")[0].text == "bold code"
