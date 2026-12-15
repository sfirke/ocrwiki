from datetime import date

import pytest
from pydantic import ValidationError

from ocrwiki.core.model import (
    Event,
    Subject,
    dump_event,
    event_path,
    load_event,
    new_ulid,
    slugify,
    subject_sha256,
    unique_id,
)

SHA = "sha256:" + "a" * 64


def _event(**kw):
    base = dict(id=new_ulid(), date=date(2026, 1, 2), subject="furnace", kind="note",
                summary="x", sources=[SHA])
    base.update(kw)
    return Event(**base)


def test_event_requires_a_source():
    with pytest.raises(ValidationError):
        _event(sources=[])


def test_event_rejects_bad_source_ref():
    with pytest.raises(ValidationError):
        _event(sources=["sha256:xyz"])


def test_event_accepts_note_source():
    assert _event(sources=["note:" + "0" * 26]).sources


def test_extra_fields_forbidden():
    with pytest.raises(ValidationError):
        Subject(id="a", type="x.y", name="A", bogus=1)


def test_subject_id_pattern():
    with pytest.raises(ValidationError):
        Subject(id="Bad Id", type="x.y", name="A")


def test_slugify_and_unique_id():
    assert slugify("Snow Tires!") == "snow-tires"
    assert slugify("  --Hello__World-- ") == "hello-world"
    assert slugify("!!!") == "subject"
    assert unique_id("snow-tires", {"snow-tires"}) == "snow-tires-2"
    assert unique_id("snow-tires", {"snow-tires", "snow-tires-2"}) == "snow-tires-3"
    assert unique_id("a", set()) == "a"
    assert unique_id("topics", set()) == "topics-2"


def test_topics_subject_id_is_reserved():
    with pytest.raises(ValidationError, match="reserved"):
        Subject(id="topics", type="x.y", name="Topics")


def test_new_ulid_shape():
    assert len(new_ulid()) == 26 and new_ulid() != new_ulid()


def test_event_path():
    assert event_path("X") == "ledger/events/X.json"


def test_dump_event_stable_and_round_trips():
    e = _event(fields={"b": 1, "a": 2}, tags=["t"])
    out = dump_event(e)
    assert out == dump_event(e)
    assert out.endswith("\n")
    assert '"date": "2026-01-02"' in out
    assert out.index('"a"') < out.index('"b"')
    assert load_event(out) == e


def test_event_id_must_be_a_ulid():
    with pytest.raises(ValidationError):
        _event(id="../../etc/passwd")


def test_subject_sha256_changes_with_any_field():
    a = Subject(id="car", type="vehicle.vehicle", name="Car")
    assert len(subject_sha256(a)) == 64
    assert subject_sha256(a) == subject_sha256(a.model_copy())
    assert subject_sha256(a) != subject_sha256(a.model_copy(update={"archived": True}))
