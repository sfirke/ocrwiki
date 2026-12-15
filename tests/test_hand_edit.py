"""Hand edits: changeset builders and the save path."""

from __future__ import annotations

from starlette.requests import Request

from ocrwiki.appdb import User
from ocrwiki.datarepo.git import GitError
from ocrwiki.hand_edit import DIRTY, apply_error_text, commit_author, commit_message
from ocrwiki.proposals.apply import DirtyRepo
from ocrwiki.web.flash import flash_message, flash_url


def _user(email=None):
    return User(id=1, username="sam", email=email, password_hash="x", created_at="now")


def test_commit_author_uses_email_or_local_address():
    assert commit_author(_user("s@example.com")) == "sam <s@example.com>"
    assert commit_author(_user()) == "sam <sam@ocrwiki.local>"


def test_commit_message_collapses_whitespace():
    assert commit_message("Edit page", "  Old\n car ") == "Edit page: Old car"
    assert commit_message("Edit page", " ") == "Edit page: untitled"


def test_apply_error_text():
    assert apply_error_text(DirtyRepo()) == DIRTY
    text = apply_error_text(GitError(["git", "commit"], "boom"))
    assert text.startswith("Git could not commit the change")


def test_flash_saved():
    url = flash_url("/x", "saved", "abc1234def")
    query = url.split("?", 1)[1].encode()
    request = Request({"type": "http", "query_string": query, "headers": []})
    assert flash_message(request) == "Saved as abc1234"


# ---------------------------------------------------------------- builders

import hashlib  # noqa: E402

import pytest  # noqa: E402
from proposals.repoutil import subject_page, write_repo  # noqa: E402

from ocrwiki.core.model import Subject, subject_sha256  # noqa: E402
from ocrwiki.core.registry import Registry  # noqa: E402
from ocrwiki.hand_edit import (  # noqa: E402
    EditError,
    archive_changeset,
    details_changeset,
    page_changeset,
    topic_delete_changeset,
    topic_new_changeset,
    unarchive_changeset,
)
from ocrwiki.wiki.sections import START, collapse_section  # noqa: E402


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


HOUSE = Registry([
    Subject(id="house", type="home.property", name="House"),
    Subject(id="furnace", type="home.appliance", name="Furnace", parent="house",
            aliases=["boiler"]),
    Subject(id="igniter", type="home.appliance", name="Igniter", parent="furnace"),
    Subject(id="water-heater", type="home.appliance", name="Water heater", parent="house"),
])


@pytest.fixture
def root(tmp_path):
    pages = {HOUSE.page_path(s.id): subject_page(s.name, section="- Last event: x")
             for s in HOUSE.subjects}
    pages["wiki/topics/heating.md"] = "# Heating\n"
    return write_repo(tmp_path / "data", subjects=HOUSE.subjects, pages=pages)


def test_page_changeset_restores_section_and_normalizes_newlines(root):
    path = "wiki/house/furnace.md"
    current = (root / path).read_text()
    edited = collapse_section(current).replace("## Notes", "## Notes\r\n\r\nNew line.")
    cs = page_changeset(root, path, edited, _sha(current))
    pe = cs.page_edits[0]
    assert pe.path == path and pe.base_sha256 == _sha(current)
    assert "\r" not in pe.content and "New line." in pe.content
    assert pe.content.split(START)[1] == current.split(START)[1]


def test_details_rename_keeps_id_adds_old_alias_and_retitles_page(root):
    base = subject_sha256(HOUSE.get("furnace"))
    cs = details_changeset(HOUSE, root, "furnace", "  Old   furnace ", "boiler", {}, base)
    s = cs.subject_updates[0]
    assert (s.id, s.name, s.aliases) == ("furnace", "Old furnace", ["boiler", "Furnace"])
    assert cs.subject_bases == {"furnace": base}
    pe = cs.page_edits[0]
    assert pe.path == "wiki/house/furnace.md" and pe.content.startswith("# Old furnace\n")


def test_details_without_rename_has_no_page_edit(root):
    cs = details_changeset(HOUSE, root, "furnace", "Furnace", "boiler\nheater", {}, "a" * 64)
    assert cs.page_edits == [] and cs.subject_updates[0].aliases == ["boiler", "heater"]


def test_details_blank_name_rejected(root):
    with pytest.raises(EditError) as exc:
        details_changeset(HOUSE, root, "furnace", "  ", "", {}, "a" * 64)
    assert (exc.value.field, exc.value.message) == ("name", "Enter a name")


def test_details_aliases_cleaned(root):
    cs = details_changeset(HOUSE, root, "furnace", "Furnace2",
                           "  boiler\n\nBoiler\nFurnace2\n", {}, "a" * 64)
    assert cs.subject_updates[0].aliases == ["boiler", "Furnace"]


def test_details_sets_and_clears_fields(root):
    cs = details_changeset(HOUSE, root, "furnace", "Furnace", "boiler",
                           {"make": "Acme", "model": None}, "a" * 64)
    assert cs.subject_updates[0].fields == {"make": "Acme"}


def _archived(reg, sid, with_=None):
    return Registry([s.model_copy(update={"archived": True, "archived_with": with_})
                     if s.id == sid else s for s in reg.subjects])


def test_archive_marks_subtree_with_archived_with():
    bases = {s.id: subject_sha256(s) for s in HOUSE.subjects}
    cs = archive_changeset(HOUSE, "furnace", bases)
    got = {s.id: (s.archived, s.archived_with) for s in cs.subject_updates}
    assert got == {"furnace": (True, None), "igniter": (True, "furnace")}
    assert cs.subject_bases == {sid: bases[sid] for sid in ("furnace", "igniter")}


def test_archive_leaves_already_archived_descendant_alone():
    reg = _archived(HOUSE, "water-heater")
    cs = archive_changeset(reg, "house", {})
    got = {s.id: s.archived_with for s in cs.subject_updates}
    assert got == {"house": None, "furnace": "house", "igniter": "house"}


def test_archive_twice_rejected():
    with pytest.raises(EditError):
        archive_changeset(_archived(HOUSE, "house"), "house", {})


def test_unarchive_restores_only_its_own_cascade():
    reg = _archived(HOUSE, "water-heater")
    reg = Registry([s.model_copy(update={"archived": True, "archived_with": "house"})
                    if s.id in ("furnace", "igniter") else s for s in reg.subjects])
    reg = _archived(reg, "house")
    cs = unarchive_changeset(reg, "house", {})
    got = {s.id: (s.archived, s.archived_with) for s in cs.subject_updates}
    assert got == {"house": (False, None), "furnace": (False, None), "igniter": (False, None)}


def test_unarchive_refused_under_archived_ancestor():
    reg = Registry([s.model_copy(update={"archived": True,
                                         "archived_with": None if s.id == "house" else "house"})
                    for s in HOUSE.subjects])
    with pytest.raises(EditError) as exc:
        unarchive_changeset(reg, "igniter", {})
    assert exc.value.message == "Unarchive Furnace first"


def test_topic_new(root):
    cs, path = topic_new_changeset(root, "Filter sizes", "Use 16x25.\r\n")
    assert path == "wiki/topics/filter-sizes.md"
    assert cs.page_edits[0].content == "# Filter sizes\n\nUse 16x25.\n"
    assert cs.page_edits[0].base_sha256 is None


def test_topic_title_without_letters_rejected(root):
    with pytest.raises(EditError) as exc:
        topic_new_changeset(root, "???", "x")
    assert exc.value.message == "Use letters or digits in the title"


def test_topic_existing_path_rejected(root):
    with pytest.raises(EditError) as exc:
        topic_new_changeset(root, "Heating", "x")
    assert exc.value.message == "A topic page with that name already exists"


def test_topic_delete():
    cs = topic_delete_changeset("wiki/topics/heating.md", "a" * 64)
    assert cs.removed_pages[0].path == "wiki/topics/heating.md"


def test_details_case_only_rename_adds_no_alias(root):
    cs = details_changeset(HOUSE, root, "furnace", "FURNACE", "boiler", {}, "a" * 64)
    assert cs.subject_updates[0].name == "FURNACE"
    assert cs.subject_updates[0].aliases == ["boiler"]
