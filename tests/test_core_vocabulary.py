import re
from pathlib import Path

SRC = Path(__file__).parent.parent / "src" / "ocrwiki"
PATTERN = re.compile(
    r"\b(vehicle|odometer|furnace|hvac|plumbing|contractor|mechanic|tires?|vin|roof|garden)\b",
    re.IGNORECASE,
)


def _files():
    yield from SRC.rglob("*.py")
    templates = SRC / "web" / "templates"
    if templates.exists():
        yield from templates.rglob("*")


def test_core_never_mentions_pack_vocabulary():
    offenders = []
    for f in _files():
        if not f.is_file() or "builtin_packs" in f.relative_to(SRC).parts:
            continue
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if PATTERN.search(line):
                offenders.append(f"{f.relative_to(SRC)}:{n}: {line.strip()}")
    assert offenders == []


def test_guard_is_not_vacuous():
    assert PATTERN.search("a Vehicle")
    assert any(f.suffix == ".py" for f in _files())
