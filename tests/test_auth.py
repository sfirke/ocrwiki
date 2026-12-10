import threading
from datetime import UTC, datetime, timedelta

import pytest

from ocrwiki import cli
from ocrwiki.appdb import AppDB
from ocrwiki.auth import (
    AuthError,
    LoginLimiter,
    delete_session,
    ensure_setup_token,
    hash_password,
    needs_rehash,
    new_session,
    redeem_setup,
    reset_password,
    session_user,
    verify_password,
    verify_unknown_user,
)


@pytest.fixture
def db(tmp_path):
    d = AppDB(tmp_path / "app.db")
    d.migrate()
    yield d
    d.close()


def make_user(db, name="sam"):
    return db.create_user(name, hash_password("correct horse battery"))


def test_setup_token_only_before_first_user(db):
    tok = ensure_setup_token(db)
    assert tok
    redeem_setup(db, tok, "sam", "correct horse battery")
    assert ensure_setup_token(db) is None
    with pytest.raises(AuthError):
        redeem_setup(db, tok, "eve", "x" * 12)


def test_setup_token_is_fresh_each_call_and_only_latest_valid(db):
    old = ensure_setup_token(db)
    new = ensure_setup_token(db)
    assert old != new
    with pytest.raises(AuthError):
        redeem_setup(db, old, "sam", "correct horse battery")
    assert redeem_setup(db, new, "sam", "correct horse battery").username == "sam"


def test_setup_token_stored_hashed(db):
    tok = ensure_setup_token(db)
    assert db.meta_get("setup_token") != tok


def test_redeem_validates_before_consuming(db):
    tok = ensure_setup_token(db)
    with pytest.raises(AuthError):
        redeem_setup(db, tok, "Bad Name!", "correct horse battery")
    with pytest.raises(AuthError):
        redeem_setup(db, tok, "sam", "short")
    user = redeem_setup(db, tok, "  SAM ", "correct horse battery")
    assert user.username == "sam"


def test_password_min_length(db):
    tok = ensure_setup_token(db)
    with pytest.raises(AuthError):
        redeem_setup(db, tok, "sam", "x" * 11)
    assert db.user_count() == 0


def test_concurrent_redeem_only_one_wins(db):
    tok = ensure_setup_token(db)
    results = []

    def go(name):
        try:
            redeem_setup(db, tok, name, "correct horse battery")
            results.append("ok")
        except AuthError:
            results.append("err")

    threads = [threading.Thread(target=go, args=(n,)) for n in ("a", "b", "c")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["err", "err", "ok"]
    assert db.user_count() == 1


def test_password_hash_verify():
    h = hash_password("correct horse battery")
    assert h.startswith("$argon2id$")
    assert verify_password(h, "correct horse battery")
    assert not verify_password(h, "wrong")
    assert not verify_password("not a hash", "x")
    assert not needs_rehash(h)


def test_session_token_stored_hashed(db):
    user = make_user(db)
    raw, csrf = new_session(db, user.id)
    rows = db._exec("SELECT * FROM sessions")
    assert len(rows) == 1
    assert raw not in tuple(rows[0]) and csrf == rows[0]["csrf_token"]
    got = session_user(db, raw)
    assert got is not None and got[0].id == user.id and got[1] == csrf
    assert session_user(db, "nope") is None


def test_expired_session_deleted_lazily(db):
    user = make_user(db)
    raw, _ = new_session(db, user.id)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    db._exec("UPDATE sessions SET expires_at=?", (past,))
    assert session_user(db, raw) is None
    assert db._exec("SELECT COUNT(*) FROM sessions")[0][0] == 0


def test_delete_session(db):
    user = make_user(db)
    raw, _ = new_session(db, user.id)
    delete_session(db, raw)
    assert session_user(db, raw) is None


def test_limiter_blocks_sixth_failure():
    now = [0.0]
    lim = LoginLimiter(clock=lambda: now[0])
    for _ in range(5):
        assert lim.check("sam", "1.1.1.1")
        lim.record_failure("sam", "1.1.1.1")
    assert not lim.check("sam", "1.1.1.1")
    assert lim.check("sam", "2.2.2.2")
    now[0] = 901
    assert lim.check("sam", "1.1.1.1")


def test_limiter_reset():
    lim = LoginLimiter()
    for _ in range(5):
        lim.record_failure("sam", "ip")
    lim.reset("sam", "ip")
    assert lim.check("sam", "ip")


def test_reset_password_ends_sessions(db):
    user = make_user(db)
    raw, _ = new_session(db, user.id)
    reset_password(db, "sam", "another long password")
    assert session_user(db, raw) is None
    assert verify_password(db.get_user_by_name("sam").password_hash, "another long password")
    with pytest.raises(AuthError):
        reset_password(db, "ghost", "another long password")
    with pytest.raises(AuthError):
        reset_password(db, "sam", "short")


def _cli_env(tmp_path, monkeypatch, answers):
    monkeypatch.setenv("SECRET_KEY", "k")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    it = iter(answers)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": next(it))


def test_cli_reset_password(tmp_path, monkeypatch, capsys):
    db = AppDB(tmp_path / ".ocrwiki" / "app.db")
    db.migrate()
    user = make_user(db)
    raw, _ = new_session(db, user.id)
    _cli_env(tmp_path, monkeypatch, ["brand new password", "brand new password"])
    assert cli.main(["reset-password", "sam"]) == 0
    assert "Password reset; all sessions ended." in capsys.readouterr().out
    assert session_user(db, raw) is None
    assert verify_password(db.get_user_by_name("sam").password_hash, "brand new password")
    db.close()


def test_cli_reset_password_failures(tmp_path, monkeypatch, capsys):
    db = AppDB(tmp_path / ".ocrwiki" / "app.db")
    db.migrate()
    make_user(db)
    db.close()
    _cli_env(tmp_path, monkeypatch, ["brand new password", "different password!"])
    assert cli.main(["reset-password", "sam"]) == 1
    _cli_env(tmp_path, monkeypatch, ["short", "short"])
    assert cli.main(["reset-password", "sam"]) == 1
    _cli_env(tmp_path, monkeypatch, ["brand new password", "brand new password"])
    assert cli.main(["reset-password", "ghost"]) == 1
    assert "Unknown user" in capsys.readouterr().err


def test_limiter_sweeps_expired_keys():
    now = [0.0]
    lim = LoginLimiter(clock=lambda: now[0])
    for i in range(150):
        lim.record_failure(f"u{i}", "ip")
    assert len(lim._failures) == 150
    now[0] = 1000
    for _ in range(100):
        lim.record_failure("same", "ip")
    assert len(lim._failures) == 1


def test_limiter_hard_cap():
    lim = LoginLimiter(clock=lambda: 1.0)
    lim.MAX_KEYS = 50
    for i in range(500):
        lim.record_failure(f"u{i}", "ip")
    assert len(lim._failures) <= 51


def test_limiter_case_insensitive_username():
    lim = LoginLimiter()
    for _ in range(5):
        lim.record_failure("Sam", "ip")
    assert not lim.check("sam", "ip")


def test_verify_unknown_user_is_false():
    assert verify_unknown_user("whatever") is False


def test_cli_reset_password_no_database(tmp_path, monkeypatch, capsys):
    _cli_env(tmp_path, monkeypatch, ["brand new password", "brand new password"])
    assert cli.main(["reset-password", "sam"]) == 1
    assert "no app database" in capsys.readouterr().err
    assert not (tmp_path / ".ocrwiki" / "app.db").exists()


def test_limiter_reserve_counts_before_verify():
    lim = LoginLimiter(max_failures=3)
    held = [lim.reserve("sam", "ip") for _ in range(3)]
    assert all(t is not None for t in held)
    assert lim.reserve("sam", "ip") is None
    assert not lim.check("sam", "ip")
    lim.release("sam", "ip", held[0])
    assert lim.reserve("sam", "ip") is not None


def test_limiter_reserve_is_atomic_under_concurrency():
    lim = LoginLimiter(max_failures=5)
    got, start = [], threading.Barrier(40)

    def attempt():
        start.wait()
        got.append(lim.reserve("sam", "ip"))

    threads = [threading.Thread(target=attempt) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(t is not None for t in got) == 5
