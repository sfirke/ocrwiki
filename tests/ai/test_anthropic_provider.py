import json
from dataclasses import replace
from pathlib import Path

import anthropic
import httpx2
import pytest
from anthropic.types import Message

from ocrwiki.ai.anthropic_provider import AnthropicProvider
from ocrwiki.ai.provider import (
    ImageBlock,
    ModelUnavailable,
    Msg,
    ProviderError,
    ProviderRefused,
    TextBlock,
    ToolResult,
    ToolSpec,
    ToolUse,
    msgs_from_json,
    msgs_to_json,
    provider_for,
)
from ocrwiki.config import Settings

SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "string"}},
    "required": ["a"],
    "additionalProperties": False,
}


def message(content, stop_reason="end_turn", usage=None, model="claude-haiku-5-5"):
    return Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage or {"input_tokens": 11, "output_tokens": 7},
        }
    )


class StubMessages:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class StubClient:
    def __init__(self, outcome):
        self.messages = StubMessages(outcome)

    @property
    def last_kwargs(self):
        return self.messages.calls[-1]


def provider(outcome):
    client = StubClient(outcome)
    return AnthropicProvider("k", client=client), client


def api_error(cls, status, text="boom"):
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    resp = httpx2.Response(status, request=req)
    return cls(text, response=resp, body=None)


def json_call(p):
    return p.json(model="claude-haiku-5-5", system="s", content=[TextBlock("t")], schema=SCHEMA)


def chat_call(p, messages=None, tools=()):
    return p.chat(
        model="claude-sonnet-5-5",
        system="s",
        messages=messages or [Msg("user", [TextBlock("hi")])],
        tools=list(tools),
    )


def test_json_uses_output_config():
    p, client = provider(message([{"type": "text", "text": '{"a": "x"}'}]))
    data, usage = json_call(p)
    kwargs = client.last_kwargs
    assert kwargs["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}
    assert "tool_choice" not in kwargs and "thinking" not in kwargs
    assert data == {"a": "x"}
    assert usage.input_tokens == 11 and usage.output_tokens == 7


def test_json_images_sent_as_base64():
    p, client = provider(message([{"type": "text", "text": "{}"}]))
    p.json(
        model="m",
        system="s",
        content=[ImageBlock("image/png", "AAA"), TextBlock("t")],
        schema=SCHEMA,
    )
    content = client.last_kwargs["messages"][0]["content"]
    assert content[0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAA"},
    }


def test_usage_sums_cache_tokens():
    usage = {
        "input_tokens": 10,
        "output_tokens": 5,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 1000,
    }
    p, _ = provider(message([{"type": "text", "text": "{}"}], usage=usage))
    _, u = json_call(p)
    assert (u.input_tokens, u.output_tokens) == (1110, 5)


def test_json_truncated_and_bad_json():
    p, _ = provider(message([{"type": "text", "text": '{"a"'}], stop_reason="max_tokens"))
    with pytest.raises(ProviderError, match="output truncated"):
        json_call(p)
    p, _ = provider(message([{"type": "text", "text": "nope"}]))
    with pytest.raises(ProviderError, match="invalid JSON"):
        json_call(p)


def test_not_found_maps_to_model_unavailable():
    p, _ = provider(api_error(anthropic.NotFoundError, 404))
    with pytest.raises(ModelUnavailable) as e:
        json_call(p)
    assert e.value.model == "claude-haiku-5-5"
    with pytest.raises(ModelUnavailable):
        chat_call(p)


def test_refusal_raises():
    p, _ = provider(message([], stop_reason="refusal"))
    with pytest.raises(ProviderRefused):
        json_call(p)
    with pytest.raises(ProviderRefused):
        chat_call(p)


def test_auth_error():
    p, _ = provider(api_error(anthropic.AuthenticationError, 401))
    with pytest.raises(ProviderError, match="ANTHROPIC_API_KEY") as e:
        chat_call(p)
    assert not e.value.retryable


@pytest.mark.parametrize(
    "cls,status,retryable",
    [
        (anthropic.RateLimitError, 429, True),
        (anthropic.InternalServerError, 529, True),
        (anthropic.InternalServerError, 500, True),
        (anthropic.BadRequestError, 400, False),
    ],
)
def test_status_errors(cls, status, retryable):
    p, _ = provider(api_error(cls, status))
    with pytest.raises(ProviderError) as e:
        chat_call(p)
    assert e.value.retryable is retryable


def test_connection_error_is_retryable():
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    p, _ = provider(anthropic.APIConnectionError(request=req))
    with pytest.raises(ProviderError) as e:
        chat_call(p)
    assert e.value.retryable


def test_tools_sent_strict():
    p, client = provider(message([{"type": "text", "text": "ok"}]))
    spec = ToolSpec("t", "d", {"type": "object", "properties": {}, "additionalProperties": False})
    chat_call(p, tools=[spec])
    kwargs = client.last_kwargs
    assert kwargs["tools"] == [
        {"name": "t", "description": "d", "input_schema": spec.input_schema, "strict": True}
    ]
    assert "tool_choice" not in kwargs and "thinking" not in kwargs
    assert kwargs["max_tokens"] == 16000


def test_chat_reply_and_raw_round_trip():
    content = [
        {"type": "thinking", "thinking": "hmm", "signature": "sig123"},
        {"type": "text", "text": "calling"},
        {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {"x": 1}},
    ]
    p, client = provider(message(content, stop_reason="tool_use", model="claude-sonnet-5-5-x"))
    reply = chat_call(p)
    assert reply.stop_reason == "tool_use" and reply.model == "claude-sonnet-5-5-x"
    assert reply.content == [TextBlock("calling"), ToolUse("toolu_1", "t", {"x": 1})]
    assert reply.raw_assistant[0] == {
        "type": "thinking",
        "thinking": "hmm",
        "signature": "sig123",
    }
    # survives storage and is sent back unchanged
    stored = json.loads(
        json.dumps(
            msgs_to_json(
                [
                    Msg("user", [TextBlock("hi")]),
                    Msg("assistant", reply.content, reply.raw_assistant),
                    Msg(
                        "user", [ToolResult("toolu_1", "done"), ToolResult("toolu_2", "bad", True)]
                    ),
                ]
            )
        )
    )
    msgs = msgs_from_json(stored)
    assert msgs[1].raw_assistant == reply.raw_assistant
    p.chat(model="m", system="s", messages=msgs, tools=[])
    sent = client.last_kwargs["messages"]
    assert sent[1] == {"role": "assistant", "content": reply.raw_assistant}
    assert sent[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "done"},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "bad", "is_error": True},
    ]
    assert "tools" not in client.last_kwargs


def test_assistant_without_raw_is_converted():
    p, client = provider(message([{"type": "text", "text": "ok"}]))
    chat_call(
        p,
        messages=[
            Msg("user", [TextBlock("q")]),
            Msg("assistant", [TextBlock("a"), ToolUse("i", "n", {"k": 1})]),
        ],
    )
    assert client.last_kwargs["messages"][1]["content"] == [
        {"type": "text", "text": "a"},
        {"type": "tool_use", "id": "i", "name": "n", "input": {"k": 1}},
    ]


def test_provider_for():
    base = Settings(
        secret_key="s",
        anthropic_api_key=None,
        extract_model="a",
        write_model="b",
        data_dir=Path("."),
        data_remote=None,
        insecure_cookies=False,
    )
    with pytest.raises(ProviderError, match="ANTHROPIC_API_KEY is not set"):
        provider_for(base)
    assert isinstance(provider_for(replace(base, anthropic_api_key="k")), AnthropicProvider)
