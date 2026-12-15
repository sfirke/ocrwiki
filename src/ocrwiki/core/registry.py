"""Subject registry: the id -> Subject map and its YAML file."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import yaml

from ocrwiki.core.model import Subject


class Registry:
    def __init__(self, subjects: Iterable[Subject] = ()) -> None:
        self._by_id: dict[str, Subject] = {}
        for s in subjects:
            if s.id in self._by_id:
                raise ValueError(f"duplicate subject id: {s.id}")
            self._by_id[s.id] = s
        for s in self._by_id.values():
            if s.parent is not None and s.parent not in self._by_id:
                raise ValueError(f"subject {s.id!r} has unknown parent {s.parent!r}")
        for s in self._by_id.values():
            seen = {s.id}
            cur = s
            while cur.parent is not None:
                if cur.parent in seen:
                    raise ValueError(f"parent cycle involving subject {s.id!r}")
                seen.add(cur.parent)
                cur = self._by_id[cur.parent]

    @property
    def subjects(self) -> list[Subject]:
        return [self._by_id[k] for k in sorted(self._by_id)]

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Registry) and self.subjects == other.subjects

    def __len__(self) -> int:
        return len(self._by_id)

    def __contains__(self, id: object) -> bool:
        return id in self._by_id

    @classmethod
    def load(cls, path: Path) -> Registry:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls(Subject.model_validate(s) for s in data.get("subjects") or [])

    def dump(self) -> str:
        data = {"subjects": [_dump_subject(s) for s in self.subjects]}
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)

    def get(self, id: str) -> Subject | None:
        return self._by_id.get(id)

    def add(self, subject: Subject) -> None:
        # Validate on a copy so a failed add leaves this registry unchanged.
        Registry([*self._by_id.values(), subject])
        self._by_id[subject.id] = subject

    def ancestors(self, id: str) -> list[Subject]:
        chain: list[Subject] = []
        cur = self._by_id[id]
        while cur.parent is not None:
            cur = self._by_id[cur.parent]
            chain.append(cur)
        return chain[::-1]

    def descendants(self, id: str) -> list[Subject]:
        """Every descendant of ``id``: a parent before its children, siblings by id."""
        children: dict[str, list[Subject]] = {}
        for s in self.subjects:  # id order
            if s.parent is not None:
                children.setdefault(s.parent, []).append(s)
        out: list[Subject] = []

        def walk(pid: str) -> None:
            for child in children.get(pid, []):
                out.append(child)
                walk(child.id)

        walk(id)
        return out

    def page_path(self, id: str) -> str:
        parts = [a.id for a in self.ancestors(id)] + [id]
        return "wiki/" + "/".join(parts) + ".md"

    def find(self, query: str) -> list[Subject]:
        q = query.strip().lower()
        exact: list[Subject] = []
        partial: list[Subject] = []
        for s in self.subjects:
            names = [s.id.lower(), s.name.lower(), *(a.lower() for a in s.aliases)]
            if q in names:
                exact.append(s)
            elif any(q in n for n in names):
                partial.append(s)
        return exact + partial


def _dump_subject(s: Subject) -> dict:
    """A subject as YAML data; the archive fields only when set."""
    data = s.model_dump(mode="json")
    if not data["archived"]:
        del data["archived"]
    if data["archived_with"] is None:
        del data["archived_with"]
    return data
