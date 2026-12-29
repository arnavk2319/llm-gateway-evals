from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator


def _utf8_safe(text: str) -> bool:
    """A str may hold lone surrogates (e.g. "\\ud800") that are valid in JSON but cannot be encoded to UTF-8.
    Echoed back into the response, they crash JSONResponse rendering; reject them at the edge instead."""
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str
    content: str | list[Any] | None = None

    @field_validator("content")
    @classmethod
    def _content_is_utf8(cls, v: Any) -> Any:
        if isinstance(v, str) and not _utf8_safe(v):
            raise ValueError("content is not valid UTF-8")
        if isinstance(v, list):
            for part in v:
                if isinstance(part, dict) and isinstance(part.get("text"), str) and not _utf8_safe(part["text"]):
                    raise ValueError("content is not valid UTF-8")
        return v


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
