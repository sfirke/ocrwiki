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
    assert apply_error_text(GitError(["git", "commit"], "boom")).startswith("Git could not commit the change")


def test_flash_saved():
    url = flash_url("/x", "saved", "abc1234def")
    query = url.split("?", 1)[1].encode()
    request = Request({"type": "http", "query_string": query, "headers": []})
    assert flash_message(request) == "Saved as abc1234"
