"""Build a minimal data repo on disk (no git) for proposal tests."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from ocrwiki.core.model import Event, Subject, dump_event, event_path
from ocrwiki.core.registry import Registry
from ocrwiki.wiki.sections import END, START

H = "a" * 64
RAW_REF = "sha256:" + H


def subject_page(name: str, narrative: str = "", section: str = "_No events yet._") -> str:
    """A subject page shaped like a pack template, with a ledger section."""
    return f"# {name}\n\n## Overview\n\n{narrative}\n\n## Notes\n\n{START}\n{section}\n{END}\n"


def write_repo(
    root: Path,
    subjects: Iterable[Subject] = (),
    events: Iterable[Event] = (),
    pages: Mapping[str, str] | None = None,
    raw: Iterable[str] = (),
    notes: Mapping[str, str] | None = None,
) -> Path:
    """Write subjects/subjects.yaml, ledger/events/*.json, pages and raw files under root.

    ``pages`` maps repo paths to text; when None, every subject gets a page at its
    registry path. ``raw`` lists raw file names (``<hash>.<ext>``); ``notes`` maps
    note ids to text.
    """
    root.mkdir(parents=True, exist_ok=True)
    reg = Registry(subjects)
    (root / "subjects").mkdir(exist_ok=True)
    (root / "subjects" / "subjects.yaml").write_text(reg.dump(), encoding="utf-8")
    (root / "ledger" / "events").mkdir(parents=True, exist_ok=True)
    for e in events:
        (root / event_path(e.id)).write_text(dump_event(e), encoding="utf-8")
    if pages is None:
        pages = {reg.page_path(s.id): subject_page(s.name) for s in reg.subjects}
    (root / "wiki").mkdir(exist_ok=True)
    for path, text in pages.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    (root / "raw" / "notes").mkdir(parents=True, exist_ok=True)
    for name in raw:
        (root / "raw" / name).write_bytes(b"%PDF-1.4 test\n")
    for nid, text in (notes or {}).items():
        (root / "raw" / "notes" / f"{nid}.md").write_text(text, encoding="utf-8")
    return root
