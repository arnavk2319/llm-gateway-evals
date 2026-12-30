from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

MAX_NESTING = 100


def _unsendable(body: Any) -> str | None:
    """Why `body` cannot be forwarded to a provider as UTF-8 JSON, or None. Iterative, so depth cannot overflow it."""
    stack: list[tuple[Any, int]] = [(body, 0)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, float) and not math.isfinite(value):
            return "numbers must be finite"
        if isinstance(value, str):
            try:
                value.encode()
            except UnicodeEncodeError:
                return "text must be valid Unicode (unpaired surrogate)"
        elif isinstance(value, (dict, list)):
            if depth >= MAX_NESTING:
                return f"nesting is deeper than {MAX_NESTING} levels"
            children = [*value.keys(), *value.values()] if isinstance(value, dict) else value
            stack.extend((child, depth + 1) for child in children)
    return None


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[Any] | None = None


class ChatRequest(BaseModel):
    """OpenAI-compatible chat completion request. Unknown fields pass through."""

    model_config = ConfigDict(extra="allow")

    model: str = "auto"
    messages: list[ChatMessage]
    stream: bool = False
    max_tokens: int | None = None
    temperature: float | None = None
    tools: list[Any] | None = None
    tool_choice: Any | None = None
    response_format: dict[str, Any] | None = None
    stream_options: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _sendable(cls, data: Any) -> Any:
        if reason := _unsendable(data):
            raise ValueError(reason)
        return data
