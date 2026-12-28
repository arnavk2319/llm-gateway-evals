"""Sampled, redacted capture of prompts and replies for evaluation (ADR 0003).

Off by default. A request is captured only when all of these hold: capture is enabled (rate above 0), the reply
was not streamed, nothing sensitive was seen (the safety gate marked no secret, personal data or sensitive flag),
the caller's account opted in (or the call is the gateway's own), and the random draw falls under the rate.
Whatever is stored passes through redaction and a length cap first; matched text is never logged.
"""

from __future__ import annotations

import json
import random
import time
from typing import Any

from .checks import reply_text
from .config import Settings
from .profile import text_of
from .safety import redact, scan

NEVER_NOTES = ("redacted:secrets", "redacted:pii", "sensitive:", "blocked:")


def eligible(settings: Settings, state: dict[str, Any], rng: random.Random | None = None) -> bool:
    if settings.capture_content_rate <= 0:
        return False
    final = state.get("final") or {}
    if final.get("kind") != "json" or state.get("sensitive"):
        return False
    if any(n.startswith(NEVER_NOTES) for n in state.get("safety_notes", [])):
        return False
    consent = bool(state.get("eval_sampling")) or state.get("origin") == "internal"
    if not consent:
        return False
    draw = (rng or random).random()
    return draw < settings.capture_content_rate


def _clean(text: str, limit: int, counts: dict[str, set[str]]) -> tuple[str, bool]:
    found = scan(text)
    counts["secrets"].update(found.secrets)
    counts["pii"].update(found.pii)
    cleaned = redact(text, secrets=True, pii=True)
    return (cleaned[:limit], True) if len(cleaned) > limit else (cleaned, False)


def build_content(settings: Settings, state: dict[str, Any]) -> dict[str, Any] | None:
    """The row for `span_content`, or None when there is nothing to store."""
    final = state.get("final") or {}
    req = state.get("request")
    if req is None or not isinstance(final.get("body"), dict):
        return None
    limit = settings.capture_max_chars
    counts: dict[str, set[str]] = {"secrets": set(), "pii": set()}
    truncated = False
    messages: list[dict[str, Any]] = []
    for m in req.messages:
        text, cut = _clean(text_of(m.content), limit, counts)
        truncated |= cut
        messages.append({"role": m.role, "content": text})
    reply, calls = reply_text(final["body"])
    reply, cut = _clean(reply, limit, counts)
    truncated |= cut
    cleaned_calls = []
    for c in calls[:8]:
        fn = c.get("function", {}) if isinstance(c, dict) else {}
        args = fn.get("arguments")
        args_text, _ = _clean(args if isinstance(args, str) else json.dumps(args or {}), limit, counts)
        cleaned_calls.append({"name": fn.get("name"), "arguments": args_text})
    return {
        "messages": messages, "reply": reply, "tool_calls": cleaned_calls or None,
        "redaction": {k: sorted(v) for k, v in counts.items() if v}, "truncated": truncated,
        "expires_at": time.time() + settings.capture_ttl_days * 86400,
    }
