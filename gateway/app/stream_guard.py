"""The safety gate's output half for streamed replies (ticket #23).

A non-streamed reply is checked whole before it is returned. A stream is already on its way, so this guard sits in the
stream and holds text back until it is safe to judge: it releases only up to a line break (or, for a very long line, a
space), and never from inside something still open: an HTML tag, a markdown image, a code fence, inline code, a private
key. So a `<scr` + `ipt>` split over two chunks is seen as one tag. What it releases is redacted and defanged the same
way a whole reply would be.

What a stream cannot do is fall back to another model: the first bytes are gone. So a leaked secret is redacted
(never "fallback"), and a call to a tool the request did not declare stops the stream with an error event, before its
arguments are forwarded. The cost is latency, which is why it is a per-policy option (`safety.output.stream`).
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from .policy import Safety
from .safety import declared_tool_names, defang_markup, redact, scan

MAX_HOLD = 1000  # a line longer than this is released at a space
HARD_CAP = 8000  # never hold more than this, even inside an open construct
NO_TOOL = "The reply was stopped by the safety gate: it called a tool the request did not declare."


def _unclosed_start(t: str) -> int | None:
    """Index where a construct begins that the text so far has not closed, or None."""
    starts: list[int] = []
    fences = [m.start() for m in re.finditer("```", t)]
    if len(fences) % 2:
        starts.append(fences[-1])
    i = t.rfind("<")
    if i != -1 and ">" not in t[i:] and len(t) - i < 2000:
        starts.append(i)
    j = t.rfind("![")
    if j != -1 and ")" not in t[j:]:
        starts.append(j)
    k = t.rfind("\n") + 1
    line = t[k:]
    if "```" not in line and line.count("`") % 2:
        starts.append(k + line.rfind("`"))
    p = t.rfind("-----BEGIN ")
    if p != -1 and "-----END " not in t[p:] and len(t) - p < 4000:
        starts.append(p)
    return min(starts) if starts else None


def _cut(t: str, final: bool) -> int:
    """How much of `t` can be released now."""
    if final or len(t) >= HARD_CAP:
        return len(t)
    open_at = _unclosed_start(t)
    cut = t.rfind("\n") + 1
    if cut == 0 and len(t) > MAX_HOLD:
        cut = max(t.rfind(" "), t.rfind("\t")) + 1
    return min(cut, open_at) if open_at is not None else cut


class StreamGuard:
    def __init__(self, safety: Safety, declared_tools: set[str]) -> None:
        self.rules = safety.output
        self.declared = declared_tools
        self.pending = ""
        self.notes: list[str] = []
        self.aborted = False
        self.abort_class: str | None = None
        self.saw_content = False
        self.saw_tool = False
        self._env: dict[str, Any] = {}
        self._tool_idx: set[int] = set()
        self._buf = ""  # a partial SSE event carried between chunks

    # ---- helpers ----------------------------------------------------------------------------------------------

    def _note(self, n: str) -> None:
        if n not in self.notes:
            self.notes.append(n)

    def _sanitize(self, text: str) -> str:
        if self.rules.leaked_secrets != "allow" and scan(text).secrets:
            text = redact(text, secrets=True)
            self._note("redacted:reply-secrets")
        if self.rules.markup == "defang":
            text, counts = defang_markup(text)
            if counts:
                self._note("defanged:markup")
        return text

    def _delta_event(self, text: str) -> str:
        obj = {**self._env, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
        return f"data: {json.dumps(obj)}\n\n"

    def _release(self, final: bool) -> list[str]:
        n = _cut(self.pending, final)
        if n <= 0:
            return []
        text, self.pending = self.pending[:n], self.pending[n:]
        text = self._sanitize(text)
        return [self._delta_event(text)] if text else []

    def _abort(self, reason: str) -> list[str]:
        self.aborted, self.abort_class = True, "unsafe_output"
        self._note("blocked:stream-tool-call")
        err = {"error": {"message": reason, "type": "safety_error", "code": "unsafe_output"}}
        return [f"data: {json.dumps(err)}\n\n", "data: [DONE]\n\n"]

    # ---- the stream -------------------------------------------------------------------------------------------

    def feed(self, chunk: str) -> list[str]:
        out: list[str] = []
        self._buf += chunk
        *events, self._buf = self._buf.split("\n\n")
        for ev in events:
            out += self._event(ev + "\n\n")
            if self.aborted:
                self._buf = ""
                break
        return out

    def finish(self) -> list[str]:
        """The upstream ended: release whatever is still held and judge the whole reply."""
        out: list[str] = []
        if self._buf.strip() and not self.aborted:
            out += self._event(self._buf)
            self._buf = ""
        if not self.aborted:
            out += self._release(final=True)
            if not self.saw_content and not self.saw_tool and self.rules.empty == "fallback":
                self.abort_class = "empty_output"  # nothing to take back, but it is recorded
                self._note("empty-stream")
        return out

    def _event(self, ev: str) -> list[str]:
        data = "".join(line[5:].strip() for line in ev.splitlines() if line.startswith("data:"))
        if not data:
            return [ev]  # comments and keep-alives pass through
        if data == "[DONE]":
            return [*self._release(final=True), ev]
        try:
            obj = json.loads(data)
        except ValueError:
            return [ev]
        if not isinstance(obj, dict):
            return [ev]
        if obj.get("id") and not self._env:
            self._env = {k: obj[k] for k in ("id", "object", "created", "model", "system_fingerprint") if k in obj}
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return [*self._release(final=True), ev]  # usage-only chunk and the like
        ch = choices[0]
        raw_delta = ch.get("delta")
        delta: dict[str, Any] = raw_delta if isinstance(raw_delta, dict) else {}
        out: list[str] = []

        calls = delta.get("tool_calls") or []
        fc = delta.get("function_call")
        if self.rules.tool_calls == "declared_only" and (calls or isinstance(fc, dict)):
            names: list[str | None] = []
            for c in calls if isinstance(calls, list) else []:
                fn = c.get("function") if isinstance(c, dict) else None
                name = fn.get("name") if isinstance(fn, dict) else None
                idx = c.get("index", 0) if isinstance(c, dict) else 0
                if name:
                    names.append(name)
                    self._tool_idx.add(idx)
                elif idx not in self._tool_idx:
                    names.append("")  # arguments for a call whose name was never seen
            if isinstance(fc, dict) and fc.get("name"):
                names.append(fc["name"])
            if any(n not in self.declared for n in names):
                return [*self._release(final=True), *self._abort(NO_TOOL)]
        if calls or isinstance(fc, dict):
            self.saw_tool = True

        content = delta.get("content")
        if isinstance(content, str) and content:
            self.saw_content = self.saw_content or bool(content.strip())
            self.pending += content
            rest = {k: v for k, v in delta.items() if k != "content"}
            out += self._release(final=False)
            if rest or ch.get("finish_reason"):
                out += [self._rebuild(obj, ch, rest)]
            return out
        if ch.get("finish_reason"):
            out += self._release(final=True)
        return [*out, ev]

    def _rebuild(self, obj: dict[str, Any], ch: dict[str, Any], rest: dict[str, Any]) -> str:
        new = {**obj, "choices": [{**ch, "delta": rest}]}
        return f"data: {json.dumps(new)}\n\n"

    async def wrap(self, source: AsyncIterator[str]) -> AsyncIterator[str]:
        async for chunk in source:
            for piece in self.feed(chunk):
                yield piece
            if self.aborted:
                return
        for piece in self.finish():
            yield piece


def guard_for(safety: Safety, request: Any) -> StreamGuard | None:
    """A guard when the policy asks for streamed replies to be checked, else None (the stream passes through)."""
    if not safety.enabled or safety.output.stream != "buffer":
        return None
    extra = {**(request.model_extra or {}), "tools": getattr(request, "tools", None)}
    return StreamGuard(safety, declared_tool_names(extra))
