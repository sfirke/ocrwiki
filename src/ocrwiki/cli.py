"""Command line entry point."""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence

from ocrwiki.appdb import AppDB
from ocrwiki.auth import AuthError, reset_password, validate_password
from ocrwiki.config import ConfigError, load_settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ocrwiki")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the web app")
    reset = sub.add_parser("reset-password", help="reset a user's password")
    reset.add_argument("username")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        return _serve()
    if args.command == "reset-password":
        return _reset_password(args.username)
    return 0


def _serve() -> int:
    import uvicorn

    from ocrwiki.web.app import create_app

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=8000,
        workers=1,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )
    return 0


def _reset_password(username: str) -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    password = getpass.getpass("New password: ")
    if getpass.getpass("Confirm password: ") != password:
        print("Passwords do not match.", file=sys.stderr)
        return 1
    try:
        validate_password(password)
    except AuthError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not settings.app_db_path.exists():
        print(f"no app database at {settings.app_db_path}", file=sys.stderr)
        return 1
    db = AppDB(settings.app_db_path)
    try:
        reset_password(db, username, password)
    except AuthError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    print("Password reset; all sessions ended.")
    return 0
