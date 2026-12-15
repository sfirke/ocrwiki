"""Hand edits: changes the owner makes directly, without an agent run.

Each one is an ordinary ``Changeset``, built here and committed through
``proposals.apply.approve``, so it passes the same checks and is one commit
authored by the user. The commit helpers are shared with Review.
"""

from __future__ import annotations

from ocrwiki.appdb import User
from ocrwiki.datarepo.git import GitError, redact
from ocrwiki.proposals.apply import DirtyRepo, EmptyChangeset, StagedFileError

DIRTY = "The data folder has changes made outside the app; commit or discard them first"
EMPTY = ("Nothing to commit: the data folder already holds everything this proposal "
         "would write. Reject it instead.")


def commit_author(user: User) -> str:
    return f"{user.username} <{user.email or user.username + '@ocrwiki.local'}>"


def commit_message(prefix: str, title: str) -> str:
    return f"{prefix}: {' '.join(title.split()) or 'untitled'}"


def apply_error_text(exc: Exception) -> str:
    if isinstance(exc, DirtyRepo):
        return DIRTY
    if isinstance(exc, EmptyChangeset):
        return EMPTY
    if isinstance(exc, StagedFileError):
        return (f"The uploaded file can't be used ({exc}); reject this proposal and "
                "upload the document again")
    if isinstance(exc, GitError):
        return f"Git could not commit the change: {redact(str(exc))[-300:]}"
    return f"The change could not be applied: {exc}"
