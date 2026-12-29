"""Active health probes (ticket #20).

A tripped circuit used to heal only when a real user request happened to be the trial. This loop sends the trial
instead: once a circuit's cooldown is over it sends one tiny request to that model (or the provider's cheapest model)
and closes the circuit only if it succeeds. Optionally it also probes providers that have had no traffic for a while,
so a dead one is known before the next user arrives. Probes use one token of output, are spaced by `min_gap_s`, and
feed the same breakers as real traffic. They are not recorded as spans: they are not user traffic.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .graph.nodes import Deps, merge_extra
from .policy import ModelSpec, Policy

log = logging.getLogger("gateway.probes")


def probe_model(policy: Policy, provider: str, model: str | None, env: Any = None) -> ModelSpec | None:
    """The model to probe: the named one, else the provider's cheapest available model."""
    avail = [m for m in policy.available_models(env) if m.provider == provider]
    if model:
        return next((m for m in avail if m.id == model), None)
    return sorted(avail, key=lambda m: (m.price.input_per_1m + m.price.output_per_1m, m.tier, m.id))[0] if avail else None


async def probe_once(deps: Deps, *, timeout_s: float = 10.0) -> list[dict[str, Any]]:
    """Run every probe that is due now. Returns what was probed (for tests and logs)."""
    s = deps.settings
    policy = await deps.policy_store.get()
    due = deps.health.due_probes(min_gap_s=s.health_probe_gap_s, idle_after_s=s.health_idle_after_s if s.health_probes == "idle" else 0.0)
    done: list[dict[str, Any]] = []
    for provider, model in due:
        spec = probe_model(policy, provider, model)
        prov_spec = policy.providers.get(provider)
        if spec is None or prov_spec is None:
            deps.health.note_probe(provider, model, "ok")  # nothing to probe any more (removed from policy): stop waiting
            continue
        payload = merge_extra({"model": spec.model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1, "temperature": 0}, prov_spec.request_extra)
        outcome = await deps.registry.get(provider, prov_spec).complete(spec, payload, timeout_s=timeout_s, extra={})
        cls = "ok" if outcome.ok else (outcome.error_class or "internal")
        opened = deps.health.note_probe(provider, model, cls, outcome.retry_after_s)
        if opened:
            log.warning("probe: circuit opened for %s: %s", provider, opened)
        done.append({"provider": provider, "model": spec.id, "ok": outcome.ok, "class": cls})
    return done


async def run_probes(deps: Deps) -> None:
    deps.health.trial_gated = True
    interval = max(1.0, deps.settings.health_probe_interval_s)
    while True:
        try:
            await probe_once(deps)
        except asyncio.CancelledError:
            raise
        except Exception:  # a probe failing must never take the gateway down
            log.exception("health probe pass failed")
        await asyncio.sleep(interval)
