"""Fixtures for proposal tests: a minimal data repo on disk (no git)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from repoutil import write_repo


@pytest.fixture
def make_repo(tmp_path) -> Callable[..., Path]:
    """Factory: ``make_repo(subjects=..., events=..., pages=..., raw=..., notes=...)``."""

    def make(**kw) -> Path:
        return write_repo(tmp_path / "data", **kw)

    return make
