import pytest

from ocrwiki.ai.provider import (
    FakeProvider,
    ProviderError,
    TextBlock,
    reply_text,
    reply_tools,
    tool_use,
)


def test_scripted_in_order_and_recorded():
    r = reply_text("hi")
    fake = FakeProvider([r, {"a": 1}, ProviderError("x")])
    assert fake.chat(model="m", system="s", messages=[], tools=[]) is r
    data, usage = fake.json(model="m", system="s", content=[TextBlock("t")], schema={})
    assert data == {"a": 1} and (usage.input_tokens, usage.output_tokens) == (1, 1)
    with pytest.raises(ProviderError):
        fake.chat(model="m", system="s", messages=[], tools=[])
    assert [c["method"] for c in fake.calls] == ["chat", "json", "chat"]
    assert fake.calls[1]["schema"] == {} and fake.calls[0]["model"] == "m"


def test_exhausted_script_asserts():
    with pytest.raises(AssertionError, match="exhausted"):
        FakeProvider([]).chat(model="m", system="s", messages=[], tools=[])


def test_type_mismatch_names_both():
    with pytest.raises(AssertionError, match=r"chat\(\).*dict.*Reply"):
        FakeProvider([{"a": 1}]).chat(model="m", system="s", messages=[], tools=[])
    with pytest.raises(AssertionError, match=r"json\(\).*Reply.*dict"):
        FakeProvider([reply_text("x")]).json(model="m", system="s", content=[], schema={})


def test_helpers():
    u = tool_use("n", {"k": 1})
    assert u.id and tool_use("n", {}).id != u.id and tool_use("n", {}, id="z").id == "z"
    r = reply_tools(u)
    assert r.stop_reason == "tool_use" and r.content == [u]
    assert r.raw_assistant == [{"type": "tool_use", "id": u.id, "name": "n", "input": {"k": 1}}]
    t = reply_text("yo")
    assert t.stop_reason == "end_turn" and t.content == [TextBlock("yo")]
