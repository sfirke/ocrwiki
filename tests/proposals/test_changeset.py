from ocrwiki.core.model import Subject, new_ulid
from ocrwiki.proposals.changeset import (
    Changeset,
    PageRemoval,
    RawFile,
    UnreadableFile,
)


def test_changeset_round_trips_names_and_unreadable():
    cs = Changeset(raw=[RawFile(hash="a" * 64, ext="png", staged_name="a.png", name="p.png")],
                   unreadable=[UnreadableFile(hash="a" * 64, reason="could not read image")])
    back = Changeset.model_validate_json(cs.model_dump_json())
    assert back.raw[0].name == "p.png" and back.unreadable[0].reason == "could not read image"
    assert Changeset.model_validate_json('{"raw": []}').unreadable == []  # old JSON loads


def test_changeset_round_trips_hand_edit_fields():
    car = Subject(id="car", type="vehicle.vehicle", name="Car", archived=True)
    eid = new_ulid()
    cs = Changeset(subject_updates=[car], subject_bases={"car": "a" * 64},
                   event_bases={eid: "b" * 64},
                   removed_pages=[PageRemoval(path="wiki/topics/x.md", base_sha256="c" * 64)])
    assert Changeset.model_validate_json(cs.model_dump_json()) == cs
