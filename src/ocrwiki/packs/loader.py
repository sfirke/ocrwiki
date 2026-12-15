"""Pack loader: reads pack.yaml files, expands field types, validates events."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

from ocrwiki.core.model import Event, Subject
from ocrwiki.core.registry import Registry

BUILTIN_PACKS_DIR = Path(__file__).resolve().parent.parent / "builtin_packs"

LEDGER_START = "<!-- ledger:start -->"
LEDGER_END = "<!-- ledger:end -->"
NOTE_KIND = "note"

_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")
# at most 12 integer digits and 1-2 decimals (fits SQLite's 64-bit cents easily)
MONEY_AMOUNT_PATTERN = r"^-?[0-9]{1,12}(\.[0-9]{1,2})?\Z"
_SOURCE_PATTERN = r"^(sha256:[0-9a-f]{64}|note:[0-9A-HJKMNP-TV-Z]{26})\Z"
_X_TYPES = {"money", "date", "quantity", "reference", "file"}


class PackError(Exception):
    def __init__(self, pack: str, message: str) -> None:
        super().__init__(f"pack {pack!r}: {message}")
        self.pack = pack
        self.message = message


@dataclass(frozen=True)
class SubjectType:
    qname: str
    label: str
    fields: dict[str, Any]  # JSON Schema for the subject's `fields`, x-types expanded
    template_path: str
    template: str
    is_contact: bool = False
    picture: bytes | None = None  # validated SVG, shown as the type's picture


@dataclass(frozen=True)
class EventKind:
    qname: str
    label: str
    fields: dict[str, Any]
    amount_field: str | None = None


@dataclass
class Pack:
    name: str
    version: int
    description: str
    subject_types: dict[str, SubjectType] = field(default_factory=dict)
    contact_types: dict[str, SubjectType] = field(default_factory=dict)
    event_kinds: dict[str, EventKind] = field(default_factory=dict)
    categories: dict[str, str] = field(default_factory=dict)
    extraction_hints: str = ""
    agent_rules: str = ""
    templates: dict[str, str] = field(default_factory=dict)
    hidden: bool = False


# ---------------------------------------------------------------- expansion


def _expand(spec: Any, pack: str, where: str, own_types: set[str]) -> dict[str, Any]:
    """Expand one field spec (plain JSON Schema or an x-type) into JSON Schema."""
    if not isinstance(spec, dict):
        raise PackError(pack, f"{where}: field definition must be a mapping")
    spec = copy.deepcopy(spec)
    xt = spec.pop("x-type", None)
    if xt is None:
        if isinstance(spec.get("items"), dict):
            spec["items"] = _expand(spec["items"], pack, where + ".items", own_types)
        if isinstance(spec.get("properties"), dict):
            spec["properties"] = {
                k: _expand(v, pack, f"{where}.{k}", own_types)
                for k, v in spec["properties"].items()
            }
        return spec
    if xt not in _X_TYPES:
        raise PackError(pack, f"{where}: unknown x-type {xt!r}")
    if xt == "money":
        return {
            "type": "object",
            "properties": {
                "amount": {"type": "string", "pattern": MONEY_AMOUNT_PATTERN},
                "currency": {"type": "string", "pattern": r"^[A-Z]{3}\Z"},
            },
            "required": ["amount", "currency"],
            "additionalProperties": False,
            "x-money": True,
        }
    if xt == "date":
        return {"type": "string", "format": "date"}
    if xt == "quantity":
        units = spec.get("units")
        unit: dict[str, Any] = {"type": "string"}
        if units is not None:
            if not (isinstance(units, list) and units and all(isinstance(u, str) for u in units)):
                raise PackError(pack, f"{where}: units must be a non-empty list of strings")
            unit["enum"] = units
        return {
            "type": "object",
            "properties": {"value": {"type": "number"}, "unit": unit},
            "required": ["value", "unit"],
            "additionalProperties": False,
        }
    if xt == "reference":
        target = spec.get("subject_type")
        if not isinstance(target, str):
            raise PackError(pack, f"{where}: reference needs subject_type")
        if target not in own_types:
            raise PackError(pack, f"{where}: reference to unknown subject type {target!r}")
        return {"type": "string", "x-reference": target}
    return {"type": "string", "pattern": _SOURCE_PATTERN}  # file


def _fields_schema(raw: Any, pack: str, where: str, own_types: set[str]) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PackError(pack, f"{where}.fields must be a mapping")
    props = {k: _expand(v, pack, f"{where}.fields.{k}", own_types) for k, v in raw.items()}
    schema = {"type": "object", "properties": props, "additionalProperties": False}
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise PackError(pack, f"{where}.fields: invalid JSON Schema: {exc.message}") from exc
    return schema


# ------------------------------------------------------------------ loading


def _mapping(data: dict[str, Any], key: str, pack: str) -> dict[str, Any]:
    val = data.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise PackError(pack, f"{key} must be a mapping")
    return val


def _check_id(pack: str, ident: Any, what: str) -> None:
    if not isinstance(ident, str) or not _ID_RE.match(ident):
        raise PackError(pack, f"{what} id {ident!r} must match {_ID_RE.pattern}")


def _check_template(pack: str, where: str, text: str) -> None:
    lines = [ln.strip() for ln in text.splitlines()]
    for marker in (LEDGER_START, LEDGER_END):
        if lines.count(marker) != 1:
            raise PackError(pack, f"{where}: template must contain {marker} on its own line once")
    if lines.index(LEDGER_START) > lines.index(LEDGER_END):
        raise PackError(pack, f"{where}: ledger start marker must come before the end marker")


PICTURE_MAX_BYTES = 64 * 1024
_SVG_TAGS = {"svg", "{http://www.w3.org/2000/svg}svg"}


def _read_picture(dir: Path, pack: str, where: str, rel: Any) -> bytes:
    """The bytes of a type's ``picture:`` SVG, checked to be a small SVG inside the pack."""
    if not isinstance(rel, str):
        raise PackError(pack, f"{where}: picture must be a path")
    file = (dir / rel).resolve()
    if not file.is_relative_to(dir.resolve()):
        raise PackError(pack, f"{where}: picture path escapes the pack")
    if file.suffix != ".svg":
        raise PackError(pack, f"{where}: picture must be an .svg file")
    try:
        data = file.read_bytes()
    except OSError as exc:
        raise PackError(pack, f"{where}: cannot read picture {rel}: {exc}") from exc
    if len(data) > PICTURE_MAX_BYTES:
        raise PackError(pack, f"{where}: picture is over {PICTURE_MAX_BYTES} bytes")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise PackError(pack, f"{where}: picture is not valid SVG: {exc}") from exc
    if root.tag not in _SVG_TAGS:
        raise PackError(pack, f"{where}: picture must be an <svg> document")
    return data


def load_pack(dir: Path) -> Pack:
    dir = Path(dir)
    name = dir.name
    try:
        data = yaml.safe_load((dir / "pack.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PackError(name, f"cannot read pack.yaml: {exc}") from exc
    if not isinstance(data, dict):
        raise PackError(name, "pack.yaml must be a mapping")
    if data.get("name") != name:
        raise PackError(name, f"name {data.get('name')!r} must equal directory name {name!r}")
    _check_id(name, name, "pack")
    version = data.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool):
        raise PackError(name, "version must be an integer")
    for key in ("description", "extraction_hints", "agent_rules"):
        if not isinstance(data.get(key) or "", str):
            raise PackError(name, f"{key} must be text")

    subj_raw = _mapping(data, "subject_types", name)
    contact_raw = _mapping(data, "contact_types", name)
    kinds_raw = _mapping(data, "event_kinds", name)
    cats_raw = _mapping(data, "categories", name)

    for ident in [*subj_raw, *contact_raw]:
        _check_id(name, ident, "type")
    clash = set(subj_raw) & set(contact_raw)
    if clash:
        raise PackError(name, f"type defined as both subject and contact type: {sorted(clash)}")
    own_types = {f"{name}.{t}" for t in [*subj_raw, *contact_raw]}

    pack = Pack(
        name=name,
        version=version,
        description=data.get("description") or "",
        extraction_hints=data.get("extraction_hints") or "",
        agent_rules=data.get("agent_rules") or "",
        hidden=bool(data.get("hidden", False)),
    )

    for raw, target, is_contact in (
        (subj_raw, pack.subject_types, False),
        (contact_raw, pack.contact_types, True),
    ):
        for ident, spec in raw.items():
            where = f"type {ident}"
            if not isinstance(spec, dict):
                raise PackError(name, f"{where} must be a mapping")
            tpath = spec.get("template")
            if not isinstance(tpath, str):
                raise PackError(name, f"{where}: template path is required")
            tfile = (dir / tpath).resolve()
            if not tfile.is_relative_to(dir.resolve()):
                raise PackError(name, f"{where}: template path escapes the pack")
            try:
                text = tfile.read_text(encoding="utf-8")
            except OSError as exc:
                raise PackError(name, f"{where}: cannot read template {tpath}: {exc}") from exc
            _check_template(name, f"{where} template", text)
            target[ident] = SubjectType(
                qname=f"{name}.{ident}",
                label=str(spec.get("label", ident)),
                fields=_fields_schema(spec.get("fields"), name, where, own_types),
                template_path=tpath,
                template=text,
                is_contact=is_contact,
                picture=(_read_picture(dir, name, where, spec["picture"])
                         if "picture" in spec else None),
            )
            pack.templates[ident] = text

    for ident, spec in kinds_raw.items():
        _check_id(name, ident, "event kind")
        where = f"kind {ident}"
        if not isinstance(spec, dict):
            raise PackError(name, f"{where} must be a mapping")
        schema = _fields_schema(spec.get("fields"), name, where, own_types)
        amount = spec.get("amount_field")
        if amount is not None and not schema["properties"].get(amount, {}).get("x-money"):
            raise PackError(name, f"{where}: amount_field {amount!r} must name a money field")
        pack.event_kinds[ident] = EventKind(
            qname=f"{name}.{ident}",
            label=str(spec.get("label", ident)),
            fields=schema,
            amount_field=amount,
        )

    for ident, label in cats_raw.items():
        _check_id(name, ident, "category")
        pack.categories[ident] = str(label)
    return pack


# ------------------------------------------------------------------- PackSet


def _ref_errors(schema: dict[str, Any], value: Any, path: str, registry: Registry) -> list[str]:
    errs: list[str] = []
    target = schema.get("x-reference")
    if target is not None and isinstance(value, str):
        subj = registry.get(value)
        if subj is None:
            errs.append(f"{path}: unknown subject {value!r}")
        elif subj.type != target:
            errs.append(f"{path}: subject {value!r} is type {subj.type}, expected {target}")
    if isinstance(value, dict):
        for k, sub in (schema.get("properties") or {}).items():
            if k in value:
                errs += _ref_errors(sub, value[k], f"{path}.{k}", registry)
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            errs += _ref_errors(schema["items"], item, f"{path}[{i}]", registry)
    return errs


def _validate_fields(
    schema: dict[str, Any], values: dict[str, Any], registry: Registry | None
) -> list[str]:
    errs: list[str] = []
    props = schema.get("properties", {})
    for key in values:
        if key not in props:
            errs.append(f"fields.{key}: unknown field")
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    for err in sorted(validator.iter_errors(values), key=lambda e: list(map(str, e.absolute_path))):
        if err.validator == "additionalProperties" and not err.absolute_path:
            continue  # reported above, by name
        parts = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in err.absolute_path)
        errs.append(f"fields{parts}: {err.message}")
    if registry is not None and not errs:
        errs += _ref_errors(schema, values, "fields", registry)
    return errs


class PackSet:
    def __init__(self, packs: dict[str, Pack] | None = None) -> None:
        self.packs: dict[str, Pack] = dict(packs or {})

    @classmethod
    def from_packs(cls, packs: list[Pack]) -> PackSet:
        return cls({p.name: p for p in packs})

    @classmethod
    def load(cls, packs_dir: Path) -> tuple[PackSet, list[PackError]]:
        packs: dict[str, Pack] = {}
        errors: list[PackError] = []
        root = Path(packs_dir)
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if not (d.is_dir() and (d / "pack.yaml").is_file()):
                    continue
                try:
                    packs[d.name] = load_pack(d)
                except PackError as exc:
                    errors.append(exc)
        return cls(packs), errors

    # lookups (all packs, hidden included, so existing data still validates)

    @staticmethod
    def _types_of(packs: list[Pack]) -> dict[str, SubjectType]:
        return {
            t.qname: t
            for p in packs
            for t in (*p.subject_types.values(), *p.contact_types.values())
        }

    @staticmethod
    def _kinds_of(packs: list[Pack]) -> dict[str, EventKind]:
        return {k.qname: k for p in packs for k in p.event_kinds.values()}

    @staticmethod
    def _cats_of(packs: list[Pack]) -> dict[str, str]:
        return {f"{p.name}.{cid}": lbl for p in packs for cid, lbl in p.categories.items()}

    def subject_type(self, qname: str) -> SubjectType | None:
        return self._types_of(list(self.packs.values())).get(qname)

    def vendor_refs(self, kind_qname: str, fields: dict[str, Any]) -> list[str]:
        """Subject ids an event's top-level fields reference as a contact type (whoever
        did the work), in field order, without duplicates."""
        kind = self.event_kind(kind_qname)
        props = (kind.fields.get("properties") or {}) if kind is not None else {}
        out: list[str] = []
        for name, schema in props.items():
            target = self.subject_type(schema.get("x-reference") or "")
            value = fields.get(name)
            if target is not None and target.is_contact and isinstance(value, str) \
                    and value not in out:
                out.append(value)
        return out

    def event_kind(self, qname: str) -> EventKind | None:
        if qname == NOTE_KIND:
            return EventKind(
                qname=NOTE_KIND,
                label="Note",
                fields={"type": "object", "properties": {}, "additionalProperties": False},
            )
        return self._kinds_of(list(self.packs.values())).get(qname)

    # listings (packs that aren't hidden; the built-in note kind is not included)

    def _visible(self) -> list[Pack]:
        return [p for p in self.packs.values() if not p.hidden]

    def subject_types(self) -> dict[str, SubjectType]:
        return self._types_of(self._visible())

    def event_kinds(self) -> dict[str, EventKind]:
        return self._kinds_of(self._visible())

    def categories(self) -> dict[str, str]:
        return self._cats_of(self._visible())

    # validation

    def validate_subject(self, s: Subject, registry: Registry | None = None) -> list[str]:
        st = self.subject_type(s.type)
        if st is None:
            return [f"type: unknown subject type {s.type!r}"]
        return _validate_fields(st.fields, s.fields, registry)

    def validate_event(self, e: Event, registry: Registry) -> list[str]:
        errs: list[str] = []
        if e.subject not in registry:
            errs.append(f"subject: unknown subject {e.subject!r}")
        if e.category is not None and e.category not in self._cats_of(list(self.packs.values())):
            errs.append(f"category: unknown category {e.category!r}")
        kind = self.event_kind(e.kind)
        if kind is None:
            return [*errs, f"kind: unknown event kind {e.kind!r}"]
        return errs + _validate_fields(kind.fields, e.fields, registry)

    # templates

    def template_for(self, type_qname: str) -> str:
        st = self.subject_type(type_qname)
        if st is None:
            raise KeyError(type_qname)
        return st.template

    def render_template(self, type_qname: str, subject: Subject) -> str:
        return self.template_for(type_qname).replace("{{name}}", subject.name)

    # extraction

    def extraction_schema(self) -> dict[str, Any]:
        """Strict-compatible JSON Schema for the field-extraction call.

        Every object has ``additionalProperties: false`` and lists all of its
        properties in ``required``; optional values are ``anyOf [X, null]``.
        Pack-specific fields travel as a JSON string (``fields_json``) and are
        validated later.
        """

        def obj(props: dict[str, Any]) -> dict[str, Any]:
            return {
                "type": "object",
                "properties": props,
                "required": list(props),
                "additionalProperties": False,
            }

        def opt(s: dict[str, Any]) -> dict[str, Any]:
            return {"anyOf": [s, {"type": "null"}]}

        date = {"type": "string", "description": "ISO date YYYY-MM-DD"}
        money = obj({
            "amount": {"type": "string", "description": "decimal number, e.g. 12.50"},
            "currency": {"type": "string", "description": "ISO 4217 code, e.g. USD"},
        })
        cats = sorted(self.categories())
        category: dict[str, Any] = (
            opt({"type": "string", "enum": cats}) if cats else {"type": "null"}
        )
        kinds = [*sorted(self.event_kinds()), NOTE_KIND]
        doc_kinds = ["invoice", "receipt", "bill", "quote", "statement", "note", "other"]
        return obj({
            "document": obj({
                "kind": {"type": "string", "enum": doc_kinds},
                "date": opt(date),
                "vendor": opt({"type": "string"}),
                "total": opt(money),
                "summary": {"type": "string"},
            }),
            "items": {
                "type": "array",
                "items": obj({
                    "event_kind": {"type": "string", "enum": kinds},
                    "subject_hint": {"type": "string"},
                    "date": opt(date),
                    "summary": {"type": "string"},
                    "category": category,
                    "fields_json": {
                        "type": "string",
                        "description": "JSON object text holding the event kind's fields",
                    },
                }),
            },
        })

    # agent prompt

    def prompt_text(self) -> str:
        out: list[str] = []
        for p in self._visible():
            out.append(f"## Pack `{p.name}`" + (f": {p.description}" if p.description else ""))
            if p.subject_types or p.contact_types:
                out.append("Subject types:")
                for t in (*p.subject_types.values(), *p.contact_types.values()):
                    kind = " (contact)" if t.is_contact else ""
                    out.append(f"- `{t.qname}`{kind} {t.label}: {_field_summary(t.fields)}")
            if p.event_kinds:
                out.append("Event kinds:")
                for k in p.event_kinds.values():
                    amt = f"; amount: {k.amount_field}" if k.amount_field else ""
                    out.append(f"- `{k.qname}` {k.label}: {_field_summary(k.fields)}{amt}")
            if p.categories:
                cats = ", ".join(f"`{p.name}.{c}` ({lbl})" for c, lbl in p.categories.items())
                out.append(f"Categories: {cats}")
            if p.extraction_hints.strip():
                out.append("Extraction hints:\n" + p.extraction_hints.strip())
            if p.agent_rules.strip():
                out.append("Rules:\n" + p.agent_rules.strip())
            out.append("")
        return "\n".join(out).rstrip() + "\n"


def _field_summary(schema: dict[str, Any]) -> str:
    props = schema.get("properties", {})
    if not props:
        return "no fields"
    return ", ".join(f"{k} ({_describe(v)})" for k, v in props.items())


def _describe(spec: dict[str, Any]) -> str:
    if spec.get("x-money"):
        return "money"
    if "x-reference" in spec:
        return f"reference to {spec['x-reference']}"
    if spec.get("format") == "date":
        return "date"
    if spec.get("pattern") == _SOURCE_PATTERN:
        return "file"
    props = spec.get("properties", {})
    if set(props) == {"value", "unit"}:
        return "quantity in " + "/".join(props["unit"].get("enum", ["unit"]))
    if "enum" in spec:
        return "one of " + "/".join(str(v) for v in spec["enum"])
    if spec.get("type") == "array":
        return "list of " + _describe(spec.get("items", {}))
    return str(spec.get("type", "any"))
