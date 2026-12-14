import hashlib
from datetime import date

from ocrwiki.core.model import Event, new_ulid

SHA = "sha256:" + "a" * 64


def make_event(**kw) -> Event:
    base = dict(id=new_ulid(), date=date(2026, 1, 2), subject="car", kind="note",
                summary="x", sources=[SHA])
    base.update(kw)
    return Event(**base)


GARDEN_H = "c" * 64
GARDEN_REF = "sha256:" + GARDEN_H


def garden_ctx(root, packs):
    """A data repo on disk (no git) with one bed subject, its page, one committed event,
    a raw file and AGENTS.md, plus a built index. Returns (RepoContext, committed event)."""
    from ocrwiki.config import load_settings
    from ocrwiki.core.model import Subject, dump_event, event_path
    from ocrwiki.core.registry import Registry
    from ocrwiki.datarepo.git import GitRepo
    from ocrwiki.index import Index
    from ocrwiki.proposals.apply import RepoContext

    settings = load_settings({"SECRET_KEY": "x", "DATA_DIR": str(root)})
    bed = Subject(id="kitchen-bed", type="garden.bed", name="Kitchen bed", aliases=["herb bed"])
    reg = Registry([bed])
    (root / "subjects").mkdir(parents=True)
    (root / "subjects" / "subjects.yaml").write_text(reg.dump())
    (root / "wiki").mkdir()
    (root / "wiki" / "kitchen-bed.md").write_text(packs.render_template("garden.bed", bed))
    (root / "raw" / "notes").mkdir(parents=True)
    (root / "raw" / f"{GARDEN_H}.pdf").write_bytes(b"%PDF-1.4 test\n")
    (root / "ledger" / "events").mkdir(parents=True)
    e = make_event(subject="kitchen-bed", kind="garden.harvest", summary="Basil harvest",
                   date=date(2026, 6, 1), sources=[GARDEN_REF],
                   fields={"crop": "basil", "weight": {"value": 200, "unit": "g"}})
    (root / event_path(e.id)).write_text(dump_event(e))
    (root / "AGENTS.md").write_text("# Agent guide\n\nMatch subjects by name first.\n")
    index = Index(settings.index_db_path)
    index.rebuild(root, packs)
    return RepoContext(repo=GitRepo(root), settings=settings, packs=packs, index=index), e


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32  # not a decodable image


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
