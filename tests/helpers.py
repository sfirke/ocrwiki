from datetime import date

from ocrwiki.core.model import Event, new_ulid

SHA = "sha256:" + "a" * 64


def make_event(**kw) -> Event:
    base = dict(id=new_ulid(), date=date(2026, 1, 2), subject="car", kind="note",
                summary="x", sources=[SHA])
    base.update(kw)
    return Event(**base)
