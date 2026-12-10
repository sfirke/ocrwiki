"""Provider-neutral model interface, message types and a scripted fake."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from ocrwiki.config import Settings


@dataclass(frozen=True)
class TextBlock:
    text: str


@dataclass(frozen=True)
class ImageBlock:
    media_type: str
    data_b64: str


@dataclass(frozen=True)
class ToolUse:
    id: str
    name: str
    input: dict


@dataclass(frozen=True)
class ToolResult:
    tool_use_id: str
    content: str
    is_error: bool = False


Block = TextBlock | ImageBlock | ToolUse | ToolResult


@dataclass
class Msg:
    """One conversation turn.

    User turns hold TextBlock/ImageBlock/ToolResult. Assistant turns hold the
    neutral view (TextBlock/ToolUse) and, when they came from a model, the
    provider's own content in `raw_assistant` (plain dicts), which is what gets
    replayed to the API so thinking blocks survive.
    """

    role: Literal["user", "assistant"]
    content: list[Block]
    raw_assistant: list[dict] | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict


@dataclass(frozen=True)
class Usage:
    """Token counts. Cache read/creation tokens are summed into input_tokens so
    cost accounting is never understated."""

    input_tokens: int
    output_tokens: int


@dataclass
class Reply:
    content: list[TextBlock | ToolUse]
    stop_reason: str
    usage: Usage
    model: str
    raw_assistant: Any = None


class ModelUnavailable(Exception):
    def __init__(self, model: str):
        super().__init__(f"Model {model!r} is not available (retired or unknown)")
        self.model = model


class ProviderRefused(Exception):
    pass


class ProviderError(Exception):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class Provider(Protocol):
    def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[Msg],
        tools: list[ToolSpec],
        max_tokens: int = 16000,
    ) -> Reply: ...

    def json(
        self,
        *,
        model: str,
        system: str,
        content: list[TextBlock | ImageBlock],
        schema: dict,
        max_tokens: int = 16000,
    ) -> tuple[dict, Usage]: ...


# --- JSON round-tripping (for app.db agent_messages) ---------------------------


def _block_to_json(b: Block) -> dict:
    if isinstance(b, TextBlock):
        return {"type": "text", "text": b.text}
    if isinstance(b, ImageBlock):
        return {"type": "image", "media_type": b.media_type, "data_b64": b.data_b64}
    if isinstance(b, ToolUse):
        return {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
    return {
        "type": "tool_result",
        "tool_use_id": b.tool_use_id,
        "content": b.content,
        "is_error": b.is_error,
    }


def _block_from_json(d: dict) -> Block:
    t = d["type"]
    if t == "text":
        return TextBlock(d["text"])
    if t == "image":
        return ImageBlock(d["media_type"], d["data_b64"])
    if t == "tool_use":
        return ToolUse(d["id"], d["name"], d["input"])
    if t == "tool_result":
        return ToolResult(d["tool_use_id"], d["content"], d.get("is_error", False))
    raise ValueError(f"unknown block type {t!r}")


def msgs_to_json(msgs: list[Msg]) -> list[dict]:
    return [
        {
            "role": m.role,
            "content": [_block_to_json(b) for b in m.content],
            "raw_assistant": m.raw_assistant,
        }
        for m in msgs
    ]


def msgs_from_json(data: list[dict]) -> list[Msg]:
    return [
        Msg(d["role"], [_block_from_json(b) for b in d["content"]], d.get("raw_assistant"))
        for d in data
    ]


# --- Test helpers ----------------------------------------------------------------

_ids = itertools.count(1)


def tool_use(name: str, input: dict, id: str | None = None) -> ToolUse:
    return ToolUse(id or f"toolu_fake_{next(_ids)}", name, input)


def reply_text(text: str) -> Reply:
    return Reply(
        [TextBlock(text)], "end_turn", Usage(1, 1), "fake-model", [{"type": "text", "text": text}]
    )


def reply_tools(*uses: ToolUse) -> Reply:
    return Reply(
        list(uses),
        "tool_use",
        Usage(1, 1),
        "fake-model",
        [{"type": "tool_use", "id": u.id, "name": u.name, "input": u.input} for u in uses],
    )


# --- Fake provider ---------------------------------------------------------------


class FakeProvider:
    """Returns scripted items in order: Reply for chat, dict for json, Exception raised."""

    def __init__(self, script: list[Reply | dict | Exception]):
        self.script = list(script)
        self.calls: list[dict] = []

    def _next(self, method: str, kwargs: dict) -> Reply | dict:
        self.calls.append({"method": method, **kwargs})
        if not self.script:
            raise AssertionError(
                f"FakeProvider script exhausted (call {len(self.calls)}: {method})"
            )
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        want = Reply if method == "chat" else dict
        if not isinstance(item, want):
            raise AssertionError(
                f"FakeProvider: {method}() called but the next scripted item is "
                f"{type(item).__name__}, expected {want.__name__}"
            )
        return item

    def chat(self, **kwargs: Any) -> Reply:
        return self._next("chat", kwargs)  # type: ignore[return-value]

    def json(self, **kwargs: Any) -> tuple[dict, Usage]:
        return self._next("json", kwargs), Usage(1, 1)  # type: ignore[return-value]


def provider_for(settings: Settings) -> Provider:
    if not settings.anthropic_api_key:
        raise ProviderError("ANTHROPIC_API_KEY is not set")
    from ocrwiki.ai.anthropic_provider import AnthropicProvider

    return AnthropicProvider(settings.anthropic_api_key)
