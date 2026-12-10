"""Password hashing, sessions, first-run setup token and login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from ocrwiki.appdb import AppDB, User

MIN_PASSWORD_LENGTH = 12
SESSION_DAYS = 30
_USERNAME_RE = re.compile(r"^[a-z0-9_.-]{1,32}$")
_hasher = PasswordHasher()


class AuthError(Exception):
    """Raised for invalid credentials, tokens or input."""


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except (VerificationError, InvalidHashError):
        return True


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")


def normalize_username(username: str) -> str:
    name = username.strip().lower()
    if not _USERNAME_RE.fullmatch(name):
        raise AuthError("Username must be 1-32 characters: a-z, 0-9, underscore, dot, hyphen")
    return name


# -- sessions -------------------------------------------------------------
def new_session(db: AppDB, user_id: int) -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    expires = (datetime.now(UTC) + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
    db.create_session(_sha256(raw), user_id, csrf, expires)
    return raw, csrf


def session_user(db: AppDB, raw_token: str) -> tuple[User, str] | None:
    id_hash = _sha256(raw_token)
    session = db.get_session(id_hash)
    if session is None:
        return None
    if datetime.fromisoformat(session.expires_at) <= datetime.now(UTC):
        db.delete_session_by_hash(id_hash)
        return None
    user = db.get_user(session.user_id)
    if user is None:
        return None
    return user, session.csrf_token


def delete_session(db: AppDB, raw_token: str) -> None:
    db.delete_session_by_hash(_sha256(raw_token))


# -- first-run setup ------------------------------------------------------
def ensure_setup_token(db: AppDB) -> str | None:
    """Return a fresh setup token while no user exists (older tokens stop working)."""
    with db.transaction():
        if db.user_count() > 0:
            db.meta_delete("setup_token")
            return None
        token = secrets.token_urlsafe(32)
        db.meta_set("setup_token", _sha256(token))
        return token


def redeem_setup(db: AppDB, token: str, username: str, password: str) -> User:
    name = normalize_username(username)
    validate_password(password)
    password_hash = hash_password(password)
    with db.transaction():
        stored = db.meta_get("setup_token")
        if (
            stored is None
            or db.user_count() > 0
            or not hmac.compare_digest(stored, _sha256(token))
        ):
            raise AuthError("Invalid or already used setup token")
        user = db.create_user(name, password_hash)
        db.meta_delete("setup_token")
        return user


def reset_password(db: AppDB, username: str, new_password: str) -> None:
    validate_password(new_password)
    user = db.get_user_by_name(username.strip().lower())
    if user is None:
        raise AuthError(f"Unknown user: {username}")
    with db.transaction():
        db.set_password(user.id, hash_password(new_password))
        db.delete_sessions_for(user.id)


# -- rate limiting --------------------------------------------------------
class LoginLimiter:
    def __init__(
        self,
        max_failures: int = 5,
        window_s: float = 900,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_s = window_s
        self._clock = clock
        self._failures: dict[tuple[str, str], list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: tuple[str, str]) -> list[float]:
        cutoff = self._clock() - self.window_s
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def check(self, username: str, ip: str) -> bool:
        with self._lock:
            return len(self._recent((username, ip))) < self.max_failures

    def record_failure(self, username: str, ip: str) -> None:
        with self._lock:
            key = (username, ip)
            recent = self._recent(key)
            recent.append(self._clock())
            self._failures[key] = recent

    def reset(self, username: str, ip: str) -> None:
        with self._lock:
            self._failures.pop((username, ip), None)
