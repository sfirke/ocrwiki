import shutil

import pytest
from gitutil import AUTHOR, run_git

from ocrwiki.datarepo.git import parse_author

pytestmark = pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs not installed")


def test_reset_hard_clean_removes_staged_new_file(repo):
    (repo.path / "new.txt").write_text("x")
    run_git(repo.path, "add", "new.txt")
    repo.reset_hard_clean()
    assert not (repo.path / "new.txt").exists()
    assert not repo.is_dirty()


@pytest.mark.parametrize("trailers", [{"bad key": "v"}, {"K": "a\nb"}, {"1K": "v"}])
def test_invalid_trailers_rejected(repo, trailers):
    (repo.path / "a.txt").write_text("hi")
    with pytest.raises(ValueError):
        repo.commit_all("x", AUTHOR, trailers)


def test_author_with_newline_rejected():
    with pytest.raises(ValueError):
        parse_author("a\nb <a@b.c>")


def test_push_error_redacts_credentials(repo):
    run_git(repo.path, "remote", "add", "origin", "http://user:s3cret@127.0.0.1:9/x.git")
    result = repo.push()
    assert not result.ok
    assert "s3cret" not in result.error
