"""The gateway calling models for itself: judges, golden runs, shadow calls (ADR 0003, 0004, 0005).

These calls pin a model, so they skip `profile` and `route` (the recursion guard) and are recorded as
`origin=internal` spans, which keeps their cost and latency visible next to customer traffic.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from ..events import AttemptEvent, SpanEvent
from ..graph.nodes import merge_extra
from ..policy import ModelSpec, Policy
from ..pricing import compute_cost
from ..providers.base import CallOutcome
from ..providers.registry import ProviderRegistry
from .judge import Throttle


@dataclass
class InternalResult:
    outcome: CallOutcome | None  # None when the call was skipped (throttled)
    span_id: str
    text: str = ""
    tool_calls: list[Any] | None = None


def reply_of(outcome: CallOutcome) -> tuple[str, list[Any]]:
    try:
        msg = (outcome.body or {})["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        return "", []
    content = msg.get("content")
    calls = msg.get("tool_calls") or []
    return (content if isinstance(content, str) else ""), (calls if isinstance(calls, list) else [])


class InternalClient:
    def __init__(self, registry: ProviderRegistry, sink: Any, throttle: Throttle | None = None) -> None:
        self._registry = registry
        self._sink = sink
        self.throttle = throttle or Throttle()

    async def call(
        self,
        policy: Policy,
        spec: ModelSpec,
        messages: list[dict[str, Any]],
        *,
        role: str,
        task_type: str | None,
        run_id: str,
        payload_extra: dict[str, Any] | None = None,
        provider_extra: dict[str, Any] | None = None,
        timeout_s: float = 30.0,
        parent_span_id: str | None = None,
    ) -> InternalResult:
        span_id = "spn_" + uuid.uuid4().hex[:16]
        prov_spec = policy.providers[spec.provider]
        if not await self.throttle.wait(spec.provider, prov_spec.rpm_limit):
            return InternalResult(None, span_id)
        payload: dict[str, Any] = {"model": spec.model, "messages": messages, "temperature": 0, **(payload_extra or {})}
        payload = merge_extra(payload, prov_spec.request_extra)
        provider = self._registry.get(spec.provider, prov_spec)
        t0 = time.perf_counter()
        outcome = await provider.complete(spec, payload, timeout_s=timeout_s, extra=provider_extra or {})
        latency = (time.perf_counter() - t0) * 1000
        text, calls = reply_of(outcome) if outcome.ok else ("", [])
        usage = outcome.usage or {}
        in_tok, out_tok = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        cost, shadow = compute_cost(spec, in_tok, out_tok) if outcome.ok else (0.0, 0.0)
        ev = SpanEvent(
            span_id=span_id, run_id=run_id, parent_span_id=parent_span_id, origin="internal", node_role=role,
            task_type=task_type, policy_version=policy.version, provider=spec.provider, model=spec.id,
            family=spec.family, route_reason=f"pinned for {role}", status="ok" if outcome.ok else "error",
            error_class=None if outcome.ok else outcome.error_class, http_status=outcome.status_code,
            prompt_tokens=in_tok or None, completion_tokens=out_tok or None, cost_usd=cost, shadow_cost_usd=shadow,
            latency_ms=latency, attempt_count=1,
            attempts=[AttemptEvent(1, spec.id, spec.provider, "ok" if outcome.ok else (outcome.error_class or "error"),
                                   latency_ms=latency)],
        )
        try:
            await self._sink.write_many([ev])
        except Exception:  # recording must never break the evaluation itself
            import logging

            logging.getLogger("gateway.control_plane").exception("could not record an internal span")
        return InternalResult(outcome, span_id, text, calls or None)
