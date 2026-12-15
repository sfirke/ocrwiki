"""commit_hand_edit and overlapping_proposals over a real, git-backed app."""

from __future__ import annotations

import hashlib

from webutil import USERNAME

from ocrwiki.core.model import new_ulid
from ocrwiki.hand_edit import (
    DIRTY,
    STALE,
    commit_author,
    commit_hand_edit,
    overlapping_proposals,
    page_changeset,
)
from ocrwiki.proposals.changeset import Changeset, PageEdit

PATH = "wiki/house/furnace.md"


def _state(web):
    return web.app.state.ocr


def _user(state):
    return state.db.get_user_by_name(USERNAME)


def _git(root, *args):
    import subprocess

    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def _edit(root, text):
    current = (root / PATH).read_bytes()
    return page_changeset(root, PATH, text, hashlib.sha256(current).hexdigest())


def test_commit_hand_edit_one_commit_by_user(client_with_data):
    state, root = _state(client_with_data), client_with_data.root
    before = _git(root, "rev-parse", "HEAD")
    text = (root / PATH).read_text() + "\nA line I wrote.\n"
    res = commit_hand_edit(state, _user(state), _edit(root, text), "Edit page: Furnace")
    assert res.problems == [] and not res.empty and res.sha
    assert _git(root, "rev-list", "--count", f"{before}..HEAD") == "1"
    assert _git(root, "log", "-1", "--format=%an <%ae>|%s") == \
        f"{commit_author(_user(state))}|Edit page: Furnace"
    assert "A line I wrote." in (root / PATH).read_text()


def test_commit_hand_edit_stale_text(client_with_data):
    state, root = _state(client_with_data), client_with_data.root
    cs = Changeset(page_edits=[PageEdit(path=PATH, base_sha256="0" * 64,
                                        content=(root / PATH).read_text())])
    res = commit_hand_edit(state, _user(state), cs, "Edit page: Furnace")
    assert res.sha is None and res.problems == [STALE]


def test_commit_hand_edit_dirty(client_with_data):
    state, root = _state(client_with_data), client_with_data.root
    cs = _edit(root, (root / PATH).read_text() + "\nx\n")
    (root / "wiki/house.md").write_text("# House\n\nhand edit outside the app\n")
    res = commit_hand_edit(state, _user(state), cs, "Edit page: Furnace")
    assert res.sha is None and res.problems == [DIRTY]


def test_commit_hand_edit_empty(client_with_data):
    state, root = _state(client_with_data), client_with_data.root
    # the seeded page's ledger section is out of date; the first save brings it current
    assert commit_hand_edit(state, _user(state), _edit(root, (root / PATH).read_text()),
                            "Edit page: Furnace").sha
    res = commit_hand_edit(state, _user(state), _edit(root, (root / PATH).read_text()),
                           "Edit page: Furnace")
    assert res.empty and res.sha is None and res.problems == []


def test_overlapping_proposals_finds_ready_page_and_event_overlap(client_with_data):
    state = _state(client_with_data)
    eid = new_ulid()
    page = Changeset(page_edits=[PageEdit(path=PATH, base_sha256=None, content="x")])
    event = Changeset(removed_events=[eid])
    p1 = state.db.create_proposal("a", None, changeset_json=page.model_dump_json(),
                                  status="ready")
    p2 = state.db.create_proposal("b", None, changeset_json=event.model_dump_json(),
                                  status="ready")
    state.db.create_proposal("c", None, changeset_json=page.model_dump_json(),
                             status="working")
    mine = Changeset(page_edits=[PageEdit(path=PATH, base_sha256="0" * 64, content="y")],
                     event_bases={eid: "0" * 64}, removed_events=[eid])
    assert overlapping_proposals(state.db, mine) == [p1.id, p2.id]
    assert overlapping_proposals(state.db, Changeset()) == []
