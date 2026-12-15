import pytest

from ocrwiki.core.model import Subject
from ocrwiki.core.registry import Registry


def _tree():
    return Registry([
        Subject(id="furnace", type="home.appliance", name="Furnace", parent="hvac",
                aliases=["Heater"]),
        Subject(id="home", type="home.property", name="Home"),
        Subject(id="hvac", type="home.system", name="HVAC", parent="home"),
    ])


def test_page_path_follows_parent_chain():
    reg = _tree()
    assert reg.page_path("furnace") == "wiki/home/hvac/furnace.md"
    assert reg.page_path("home") == "wiki/home.md"
    assert [s.id for s in reg.ancestors("furnace")] == ["home", "hvac"]


def test_subjects_in_id_order_and_extendable():
    reg = _tree()
    assert [s.id for s in reg.subjects] == ["furnace", "home", "hvac"]
    new = Registry([*reg.subjects, Subject(id="a", type="x.y", name="A")])
    assert new.subjects[0].id == "a"


def test_parent_cycle_rejected():
    with pytest.raises(ValueError, match="cycle"):
        Registry([Subject(id="a", type="x.y", name="A", parent="b"),
                  Subject(id="b", type="x.y", name="B", parent="a")])


def test_duplicate_and_missing_parent_rejected():
    s = Subject(id="a", type="x.y", name="A")
    with pytest.raises(ValueError, match="duplicate"):
        Registry([s, s])
    with pytest.raises(ValueError, match="parent"):
        Registry([Subject(id="a", type="x.y", name="A", parent="zzz")])


def test_add_validates_and_leaves_registry_unchanged_on_failure():
    reg = _tree()
    with pytest.raises(ValueError):
        reg.add(Subject(id="x", type="x.y", name="X", parent="nope"))
    assert reg.get("x") is None
    reg.add(Subject(id="x", type="x.y", name="X", parent="home"))
    assert reg.get("x").name == "X"


def test_find_case_insensitive():
    reg = _tree()
    assert [s.id for s in reg.find("heater")] == ["furnace"]
    assert [s.id for s in reg.find("hvac")] == ["hvac"]
    assert reg.find("nothing") == []


def test_find_substring_ordering_and_empty():
    reg = Registry([
        Subject(id="tires-snow", type="x.y", name="Snow set"),
        Subject(id="tire", type="x.y", name="Tire"),
        Subject(id="a-car", type="x.y", name="Car", aliases=["Automobile"]),
    ])
    assert [s.id for s in reg.find("TIRE")] == ["tire", "tires-snow"]
    assert [s.id for s in reg.find("mobil")] == ["a-car"]
    assert [s.id for s in reg.find("")] == ["a-car", "tire", "tires-snow"]


def test_registry_round_trip(tmp_path):
    reg = _tree()
    text = reg.dump()
    assert text == reg.dump()
    p = tmp_path / "subjects.yaml"
    p.write_text(text)
    loaded = Registry.load(p)
    assert loaded == reg
    assert loaded.dump() == text


def test_empty_registry(tmp_path):
    p = tmp_path / "subjects.yaml"
    p.write_text("subjects: []\n")
    reg = Registry.load(p)
    assert reg.subjects == []
    assert Registry().dump() == "subjects: []\n"


def _house():
    return Registry([
        Subject(id="house", type="home.property", name="House"),
        Subject(id="water-heater", type="home.appliance", name="Water heater", parent="house"),
        Subject(id="furnace", type="home.appliance", name="Furnace", parent="house"),
        Subject(id="igniter", type="home.appliance", name="Igniter", parent="furnace"),
    ])


def test_descendants_parents_first_siblings_by_id():
    reg = _house()
    assert [s.id for s in reg.descendants("house")] == ["furnace", "igniter", "water-heater"]
    assert reg.descendants("igniter") == []


def test_dump_omits_archive_fields_at_defaults():
    assert "archived" not in _house().dump()


def test_dump_round_trips_archive_fields(tmp_path):
    reg = _house()
    reg = Registry([s.model_copy(update={"archived": True, "archived_with": "house"})
                    if s.id == "furnace" else s for s in reg.subjects])
    path = tmp_path / "subjects.yaml"
    path.write_text(reg.dump())
    loaded = Registry.load(path)
    assert loaded.get("furnace").archived is True
    assert loaded.get("furnace").archived_with == "house"
    assert loaded.get("house").archived is False
    assert path.read_text().count("archived") == 2
