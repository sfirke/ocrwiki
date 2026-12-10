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
_DUMMY_HASH = _hasher.hash("ocrwiki-dummy-password")


def verify_unknown_user(password: str) -> bool:
    """Spend the same time as a real check for an unknown username; always False."""
    verify_password(_DUMMY_HASH, password)
    return False


class LoginLimiter:
    SWEEP_EVERY = 100
    MAX_KEYS = 10_000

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
        self._calls = 0

    @staticmethod
    def _key(username: str, ip: str) -> tuple[str, str]:
        return (username.strip().lower(), ip)

    def _recent(self, key: tuple[str, str]) -> list[float]:
        cutoff = self._clock() - self.window_s
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def _sweep(self) -> None:
        for key in list(self._failures):
            self._recent(key)
        excess = len(self._failures) - self.MAX_KEYS
        if excess > 0:
            oldest = sorted(self._failures, key=lambda k: self._failures[k][-1])[:excess]
            for key in oldest:
                del self._failures[key]

    def check(self, username: str, ip: str) -> bool:
        with self._lock:
            return len(self._recent(self._key(username, ip))) < self.max_failures

    def record_failure(self, username: str, ip: str) -> None:
        with self._lock:
            self._calls += 1
            if self._calls % self.SWEEP_EVERY == 0 or len(self._failures) > self.MAX_KEYS:
                self._sweep()
            key = self._key(username, ip)
            recent = self._recent(key)
            recent.append(self._clock())
            self._failures[key] = recent

    def reserve(self, username: str, ip: str) -> float | None:
        """Atomically check the limit and count this attempt as a failure up front
        (so concurrent attempts can't overshoot). Returns a handle for ``release``,
        or None when the limit is reached."""
        with self._lock:
            self._calls += 1
            if self._calls % self.SWEEP_EVERY == 0 or len(self._failures) > self.MAX_KEYS:
                self._sweep()
            key = self._key(username, ip)
            recent = self._recent(key)
            if len(recent) >= self.max_failures:
                return None
            stamp = self._clock()
            recent.append(stamp)
            self._failures[key] = recent
            return stamp

    def release(self, username: str, ip: str, stamp: float) -> None:
        """Un-count one reserved attempt (it succeeded or was never made)."""
        with self._lock:
            key = self._key(username, ip)
            recent = self._failures.get(key, [])
            if stamp in recent:
                recent.remove(stamp)
            if not recent:
                self._failures.pop(key, None)

    def reset(self, username: str, ip: str) -> None:
        with self._lock:
            self._failures.pop(self._key(username, ip), None)
