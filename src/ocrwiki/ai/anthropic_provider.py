"""Anthropic Messages API adapter."""

from __future__ import annotations

import json as jsonlib
from typing import Any

import anthropic

from ocrwiki.ai.provider import (
    ImageBlock,
    ModelUnavailable,
    Msg,
    ProviderError,
    ProviderRefused,
    Reply,
    TextBlock,
    ToolResult,
    ToolSpec,
    ToolUse,
    Usage,
)

TIMEOUT_SECONDS = 300.0
MAX_RETRIES = 3


def _block_param(b: Any) -> dict:
    if isinstance(b, TextBlock):
        return {"type": "text", "text": b.text}
    if isinstance(b, ImageBlock):
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": b.media_type, "data": b.data_b64},
        }
    if isinstance(b, ToolUse):
        return {"type": "tool_use", "id": b.id, "name": b.name, "input": b.input}
    if isinstance(b, ToolResult):
        param: dict = {"type": "tool_result", "tool_use_id": b.tool_use_id, "content": b.content}
        if b.is_error:
            param["is_error"] = True
        return param
    raise TypeError(f"unsupported block {type(b).__name__}")


def _message_params(messages: list[Msg]) -> list[dict]:
    out = []
    for m in messages:
        if m.role == "assistant" and m.raw_assistant is not None:
            content = m.raw_assistant  # replayed unchanged (thinking signatures)
        else:
            content = [_block_param(b) for b in m.content]
        out.append({"role": m.role, "content": content})
    return out


def _usage(u: Any) -> Usage:
    inp = (
        (u.input_tokens or 0)
        + (getattr(u, "cache_read_input_tokens", None) or 0)
        + (getattr(u, "cache_creation_input_tokens", None) or 0)
    )
    return Usage(inp, u.output_tokens or 0)


class AnthropicProvider:
    def __init__(self, api_key: str, client: Any = None):
        self.client = client or anthropic.Anthropic(
            api_key=api_key, max_retries=MAX_RETRIES, timeout=TIMEOUT_SECONDS
        )

    def _create(self, model: str, **kwargs: Any) -> Any:
        try:
            resp = self.client.messages.create(model=model, **kwargs)
        except anthropic.NotFoundError as e:
            raise ModelUnavailable(model) from e
        except anthropic.AuthenticationError as e:
            raise ProviderError("Anthropic API key was rejected; check ANTHROPIC_API_KEY") from e
        except anthropic.RateLimitError as e:
            raise ProviderError(f"Anthropic rate limit: {e.message}", retryable=True) from e
        except anthropic.APIStatusError as e:
            raise ProviderError(
                f"Anthropic API error {e.status_code}: {e.message}",
                retryable=e.status_code >= 500,  # includes 529 overloaded
            ) from e
        except anthropic.APIConnectionError as e:  # includes timeouts
            raise ProviderError(f"Could not reach the Anthropic API: {e}", retryable=True) from e
        if resp.stop_reason == "refusal":
            raise ProviderRefused(f"The model ({model}) refused this request")
        return resp

    def chat(
        self,
        *,
        model: str,
        system: str,
        messages: list[Msg],
        tools: list[ToolSpec],
        max_tokens: int = 16000,
    ) -> Reply:
        kwargs: dict[str, Any] = {
            "system": system,
            "messages": _message_params(messages),
            "max_tokens": max_tokens,
        }
        if tools:
            kwargs["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.input_schema,
                    "strict": True,
                }
                for t in tools
            ]
        resp = self._create(model, **kwargs)
        content: list[TextBlock | ToolUse] = []
        for b in resp.content:
            if b.type == "text":
                content.append(TextBlock(b.text))
            elif b.type == "tool_use":
                content.append(ToolUse(b.id, b.name, dict(b.input)))
        raw = [b.model_dump(exclude_none=True) for b in resp.content]
        return Reply(content, resp.stop_reason, _usage(resp.usage), resp.model, raw)

    def json(
        self,
        *,
        model: str,
        system: str,
        content: list[TextBlock | ImageBlock],
        schema: dict,
        max_tokens: int = 16000,
    ) -> tuple[dict, Usage]:
        resp = self._create(
            model,
            system=system,
            messages=[{"role": "user", "content": [_block_param(b) for b in content]}],
            max_tokens=max_tokens,
            output_config={"format": {"type": "json_schema", "schema": schema}},
        )
        if resp.stop_reason == "max_tokens":
            raise ProviderError("output truncated")
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            raise ProviderError("model returned no text block")
        try:
            data = jsonlib.loads(text)
        except ValueError as e:
            raise ProviderError(f"model returned invalid JSON: {e}") from e
        return data, _usage(resp.usage)
