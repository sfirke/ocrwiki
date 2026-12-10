"""Command line entry point."""

from __future__ import annotations

import argparse
from collections.abc import Sequence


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
        raise SystemExit("serve is not implemented yet")
    if args.command == "reset-password":
        raise SystemExit("reset-password is not implemented yet")
    return 0
