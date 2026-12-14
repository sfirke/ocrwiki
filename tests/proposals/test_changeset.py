from ocrwiki.proposals.changeset import Changeset, RawFile, UnreadableFile


def test_changeset_round_trips_names_and_unreadable():
    cs = Changeset(raw=[RawFile(hash="a" * 64, ext="png", staged_name="a.png", name="p.png")],
                   unreadable=[UnreadableFile(hash="a" * 64, reason="could not read image")])
    back = Changeset.model_validate_json(cs.model_dump_json())
    assert back.raw[0].name == "p.png" and back.unreadable[0].reason == "could not read image"
    assert Changeset.model_validate_json('{"raw": []}').unreadable == []  # old JSON loads
