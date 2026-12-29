"""The policy loop (ADR 0005, 0006): propose a candidate, replay it, gate it, then stage it.

State lives in `control_plane_state`: `proposals` (recent proposals and why each passed or failed), `rollout` (the
version in shadow or canary and where it is), `policy_events` (an append-only trail of every transition). Policy
versions themselves are rows in `routing_policy`, so the existing registry shows them.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from ..events import LogEvent
from ..policy import Policy, PolicyStore
from ..policy_registry import PolicyRegistry, fingerprint, publish_meta
from .analysis import golden_quality
from .gates import evaluate
from .graph import CPContext, CPState, Node
from .optimizer import propose
from .replay import heldout_cells, replay
from .rollout import Decision, Evidence, compare_mix, decide
from .shadowcalls import ShadowCallReport, run_shadow_calls
from .store import ControlPlaneStore

log = logging.getLogger("gateway.control_plane")
MAX_PROPOSALS = 20
MAX_EVENTS = 300


def _now() -> datetime:
    return datetime.now(UTC)


class PolicyLoop:
    def __init__(self, store: ControlPlaneStore, sink: Any, policy_store: PolicyStore, clock: Any = _now, client: Any = None) -> None:
        self.client = client  # InternalClient for shadow calls; None turns that estimator off
        self.store = store
        self.sink = sink
        self.policy_store = policy_store
        self.registry = PolicyRegistry(sink)
        self._clock = clock

    # ---- audit trail ------------------------------------------------------------------------------------------

    async def event(self, version: int | None, kind: str, detail: str, who: str = "control_plane") -> None:
        state = await self.store.get_state("policy_events") or {"events": []}
        events = [*state["events"], {"at": self._clock().isoformat(), "version": version, "event": kind,
                                      "detail": detail, "by": who}][-MAX_EVENTS:]
        await self.store.set_state("policy_events", {"events": events})
        log.info("policy %s: %s (%s)", version, kind, detail)

    async def _alert(self, severity: str, message: str, version: int | None) -> None:
        try:
            await self.sink.write_logs([LogEvent(source="gateway", kind="policy_loop", severity=severity, message=message,
                                                 tags={"version": version or 0}, fingerprint=f"policy-loop-{kind_of(message)}")])
        except Exception:
            log.exception("could not write a policy-loop log")

    # ---- propose ----------------------------------------------------------------------------------------------

    async def propose(self, *, force: bool = False) -> dict[str, Any]:
        policy = await self.policy_store.get(force=True)
        cfg = policy.evaluation.rollout
        meta = await self.store.get_state("proposal_meta") or {}
        now = self._clock()
        if not cfg.enabled:
            return {"skipped": "rollout disabled"}
        if await self.store.get_state("rollout"):
            return {"skipped": "a rollout is in progress"}
        if not force and meta.get("at") and (now - datetime.fromisoformat(meta["at"])).total_seconds() < cfg.propose_interval_hours * 3600:
            return {"skipped": "not due"}
        proposals = (await self.store.get_state("proposals") or {"items": []})["items"]
        if any(p.get("version") and p.get("pending") for p in proposals):
            return {"skipped": "a proposal is waiting for approval"}

        rows = await self.store.scores_for(source="golden")
        ms = policy.evaluation.min_samples
        train = golden_quality(rows, min_samples=ms, split="train")
        held = heldout_cells(rows, min_samples=ms)
        await self.store.set_state("proposal_meta", {**meta, "at": now.isoformat()})
        prop = propose(policy, train)
        if prop is None:
            return {"result": "no change supported by the data"}
        fp = fingerprint(prop.policy)
        if any(p.get("fingerprint") == fp and p.get("base_version") == policy.version for p in proposals):
            return {"result": "already proposed"}

        traffic = await self.store.replay_traffic(days=cfg.lookback_days, limit=cfg.max_replay_requests)
        res = replay(policy, prop.policy, traffic, held)
        shadow = await self._shadow_calls(policy, prop.policy, held, cfg)
        status, gates = evaluate(prop, res, cfg, shadow)
        item: dict[str, Any] = {
            "fingerprint": fp, "base_version": policy.version, "at": now.isoformat(), "status": status, "version": None,
            "pending": False, "changes": [c.to_dict() for c in prop.changes], "gates": [g.to_dict() for g in gates],
            "replay": res.to_dict(),
            "shadow_calls": shadow.to_dict() if shadow is not None else None,
        }
        if status == "ready":
            notes = (f"Proposed by the control plane: {len(prop.changes)} changes; replay saves "
                     f"{res.savings:.1%} and retains {res.retention:.1%} of quality." if res.savings is not None and res.retention is not None else "Proposed by the control plane.")
            version = await self.sink.save_policy(
                prop.policy.model_dump(mode="json"), status="draft", created_by="control_plane",
                parent_version=policy.version, meta=publish_meta(prop.policy, "control_plane", notes, {}))
            await self.registry.patch_summary(version, {"proposal": {k: item[k] for k in ("changes", "gates", "replay", "shadow_calls")},
                                                        "state": "awaiting_approval"})
            item.update(version=version, pending=True)
            await self.event(version, "proposed", notes)
            await self._alert("info", f"policy version {version} is ready for approval", version)
        await self.store.set_state("proposals", {"items": [item, *proposals][:MAX_PROPOSALS]})
        return {"result": status, "version": item["version"], "changes": len(prop.changes)}

    async def _shadow_calls(self, base: Policy, cand: Policy, held: Any, cfg: Any) -> ShadowCallReport | None:
        if self.client is None or cfg.shadow_calls_per_proposal <= 0:
            return None
        try:
            return await run_shadow_calls(store=self.store, client=self.client, baseline=base, candidate=cand, heldout=held,
                                          budget=cfg.shadow_calls_per_proposal, run_id=f"cp-shadow-{self._clock().strftime('%Y%m%d%H%M')}",
                                          lookback_days=cfg.lookback_days)
        except Exception:  # an estimator failing must never block or silently pass a proposal
            log.exception("shadow calls failed; continuing without them")
            return None

    async def _close_proposal(self, version: int, status: str) -> None:
        state = await self.store.get_state("proposals") or {"items": []}
        for p in state["items"]:
            if p.get("version") == version:
                p.update(pending=False, status=status)
        await self.store.set_state("proposals", state)

    # ---- human decisions --------------------------------------------------------------------------------------

    async def approve(self, version: int, who: str) -> str:
        """Start the shadow stage for a proposal that passed the gates. Returns 'ok' or a reason."""
        if await self.store.get_state("rollout"):
            return "a rollout is already in progress"
        row = await self.registry.get(version, with_body=False)
        if row is None:
            return "no such version"
        summary = row.get("evalSummary") or {}
        if row["status"] != "draft" or summary.get("state") != "awaiting_approval":
            return "only a proposal that passed the gates can be approved"
        out = await self.registry.transition(version, "shadow", allowed_from={"draft"}, summary={"state": "shadow"})
        if out != "ok":
            return "another version is already being staged" if out == "busy" else "cannot start shadow"
        now = self._clock().isoformat()
        base = await self.registry.active(with_body=False)
        await self.store.set_state("rollout", {"version": version, "baseline_version": base["version"] if base else None,
                                                "stage": "shadow", "step": 0, "share": 0.0, "stage_started": now, "started": now})
        await self._close_proposal(version, "approved")
        await self.event(version, "approved", "shadow stage started", who)
        return "ok"

    async def reject(self, version: int, who: str) -> str:
        out = await self.registry.transition(version, "retired", allowed_from={"draft"}, summary={"state": "rejected"})
        if out != "ok":
            return "only an unapproved proposal can be rejected"
        await self._close_proposal(version, "rejected")
        await self.event(version, "rejected", "rejected by a person", who)
        return "ok"

    async def promote(self, version: int, who: str) -> str:
        ro = await self.store.get_state("rollout")
        if not ro or ro["version"] != version or ro["stage"] != "ready":
            return "this version has not finished its canary"
        return await self._promote(ro, who)

    async def _promote(self, ro: dict[str, Any], who: str) -> str:
        version = ro["version"]
        out = await self.registry.transition(version, "active", allowed_from={"canary"},
                                             summary={"state": "promoted", "canary_share": 0})
        if out != "ok":
            return "could not promote"
        await self.store.delete_state("rollout")
        await self._close_proposal(version, "promoted")
        await self.event(version, "promoted", "now the active policy", who)
        await self._alert("info", f"policy version {version} was promoted", version)
        await self.policy_store.get(force=True)
        return "ok"

    async def rollback(self, version: int, who: str, reason: str) -> str:
        out = await self.registry.transition(version, "rolled_back", allowed_from={"shadow", "canary"},
                                             summary={"state": "rolled_back", "canary_share": 0, "reason": reason})
        if out != "ok":
            return "this version is not being staged"
        await self.store.delete_state("rollout")
        await self._close_proposal(version, "rolled_back")
        await self.event(version, "rolled_back", reason, who)
        await self._alert("warn", f"policy version {version} was rolled back: {reason}", version)
        return "ok"

    # ---- one control-plane step -------------------------------------------------------------------------------

    async def evidence(self, ro: dict[str, Any], policy: Policy) -> Evidence:
        since = datetime.fromisoformat(ro["stage_started"])
        hours = max(0.0, (self._clock() - since).total_seconds() / 3600)
        if ro["stage"] == "shadow":
            cfg = policy.evaluation.rollout
            cand_row = await self.registry.get(ro["version"])
            if cand_row is None:
                return Evidence(hours=hours)
            cand = Policy.model_validate(cand_row["body"])
            base = await self.policy_store.get(force=True)
            rows = await self.store.scores_for(source="golden")
            held = heldout_cells(rows, min_samples=policy.evaluation.min_samples)
            traffic = await self.store.replay_traffic(days=cfg.lookback_days, limit=cfg.max_replay_requests, since=since)
            fresh = replay(base, cand, traffic, held)
            fake = propose_stub(cand_row)
            status, _ = evaluate(fake, fresh, cfg.model_copy(update={"min_replay_requests": min(cfg.min_replay_requests, cfg.shadow_min_requests)}))
            return Evidence(hours=hours, shadow_n=fresh.n, gates_status=status)
        stats = {r["served"]: r for r in await self.store.served_stats(ro["version"], since)}
        can, ctl = stats.get("canary"), stats.get("active")
        costs: dict[str, dict[str, tuple[int, float]]] = {"canary": {}, "active": {}}
        for r in await self.store.served_cost_by_task(ro["version"], since):
            costs[r["served"]][r["task"]] = (r["n"], r["cost"])
        ev = Evidence(hours=hours)
        if can:
            ev.canary_n, ev.canary_p95_ms = can["n"], can["p95"]
            ev.canary_error_rate = can["errors"] / can["n"] if can["n"] else None
            ev.canary_quality = can["q_mean"] if can["q_n"] else None
        if ctl:
            ev.control_n, ev.control_p95_ms = ctl["n"], ctl["p95"]
            ev.control_error_rate = ctl["errors"] / ctl["n"] if ctl["n"] else None
            ev.control_quality = ctl["q_mean"] if ctl["q_n"] else None
        ev.quality_n = min(can["q_n"] if can else 0, ctl["q_n"] if ctl else 0)
        ev.cost_ratio = compare_mix(costs["canary"], costs["active"])
        return ev

    async def step(self) -> dict[str, Any]:
        ro = await self.store.get_state("rollout")
        if not ro:
            return {"stage": None}
        policy = await self.policy_store.get(force=True)
        cfg = policy.evaluation.rollout
        if ro["stage"] == "ready":
            if cfg.auto_promote:
                return {"stage": "ready", "action": await self._promote(ro, "control_plane")}
            return {"stage": "ready", "action": "waiting for approval"}
        ev = await self.evidence(ro, policy)
        d: Decision = decide(ro["stage"], ro.get("step", 0), cfg, ev)
        out: dict[str, Any] = {"stage": ro["stage"], "action": d.action, "reason": d.reason,
                               "canary_n": ev.canary_n, "shadow_n": ev.shadow_n}
        now = self._clock().isoformat()
        if d.action == "rollback":
            await self.rollback(ro["version"], "control_plane", d.reason)
        elif d.action in ("to_canary", "next_step"):
            share = d.share or 0.05
            summary = {"state": "canary", "canary_share": share}
            res = await self.registry.transition(ro["version"], "canary", allowed_from={"shadow", "canary"}, summary=summary)
            if res == "ok":
                ro.update(stage="canary", share=share, step=0 if d.action == "to_canary" else ro.get("step", 0) + 1, stage_started=now)
                await self.store.set_state("rollout", ro)
                await self.event(ro["version"], d.action, d.reason)
        elif d.action in ("ready_to_promote", "promote"):
            ro.update(stage="ready", stage_started=now)
            await self.store.set_state("rollout", ro)
            await self.event(ro["version"], "canary_clean", d.reason)
            if d.action == "promote":
                out["promoted"] = await self._promote(ro, "control_plane")
            else:
                await self._alert("info", f"policy version {ro['version']} finished its canary and is ready to promote", ro["version"])
        return out


def kind_of(message: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in message.lower())[:40]


def propose_stub(row: dict[str, Any]) -> Any:
    """The stored proposal's changes, so the gates that look at them can run again in the shadow stage."""
    from .optimizer import Change, Proposal

    pol = Policy.model_validate(row["body"])
    changes = [Change(c["kind"], c["target"], c["old"], c["new"], c["reason"])
               for c in ((row.get("evalSummary") or {}).get("proposal") or {}).get("changes", [])]
    return Proposal(pol, changes)


def make_loop_nodes(ctx: CPContext) -> list[tuple[str, Node]]:
    loop: PolicyLoop = ctx.extras["loop"]

    async def propose_policy(state: CPState) -> dict[str, Any]:
        return {"stats": {**state.get("stats", {}), "propose_policy": await loop.propose()}}

    async def rollout_step(state: CPState) -> dict[str, Any]:
        return {"stats": {**state.get("stats", {}), "rollout": await loop.step()}}

    return [("propose_policy", propose_policy), ("rollout_step", rollout_step)]
