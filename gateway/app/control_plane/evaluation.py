"""Evaluation nodes (ADR 0004): validators and judge on captured traffic, and the golden-set runner."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from ..checks import run_checks, score
from ..events import LogEvent
from ..policy import ModelSpec
from .analysis import audit_decision, cost_regret, golden_quality
from .golden import GoldenItem, load_dataset
from .golden import check as golden_check
from .graph import CPContext, CPState, Node, stratify
from .internal import InternalClient
from .judge import RUBRIC_VERSION, judge_messages, normalize, parse_verdict, pick_judge
from .stats import spearman, weighted_kappa

log = logging.getLogger("gateway.control_plane")

VALIDATOR_VERSION = "v1"
AUDIT_VERSION = "v1"
REGRET_DAYS = 7
CHUNK = 4  # golden items per resumable unit


def _needs_json(profile: Any) -> bool:
    return bool(profile.get("needs_json")) if isinstance(profile, dict) else False


# ---- golden runs ---------------------------------------------------------------------------------------------

def _roll(item_id: str, model_id: str, rep: int) -> float:
    h = hashlib.sha256(f"{item_id}:{model_id}:{rep}".encode()).hexdigest()
    return int(h[:8], 16) / 0xFFFFFFFF


def mock_oracle(item: GoldenItem, spec: ModelSpec, rep: int) -> dict[str, Any]:
    """What a mock model answers on a golden item: the right answer with probability equal to its quality prior for
    the task type, deterministically per (item, model, repetition). Real providers never see this."""
    c = item.checker
    answer: str | None = None
    tool: dict[str, Any] | None = None
    t = c.get("type")
    if t in ("choice", "exact"):
        answer = str(c["expected"])
    elif t == "json_fields":
        answer = json.dumps(c["expected"])
    elif t in ("contains_all", "contains_any"):
        answer = " ".join(str(k) for k in c["keywords"]) if t == "contains_all" else str(c["keywords"][0])
    elif t == "regex":
        answer = str(c.get("sample") or "")
    elif t == "tool_call":
        tool = {"name": c["name"], "args": {**(c.get("args") or {})}}
        if c["name"] == "search_docs":
            tool["args"] = {"query": "docs"}
    if _roll(item.id, spec.id, rep) < spec.quality_for(item.task_type):
        return {"answer": answer, "tool_call": tool}
    return {"answer": "I am not sure.", "tool_call": None}


def make_eval_nodes(ctx: CPContext) -> list[tuple[str, Node]]:
    store = ctx.store
    ex = ctx.extras
    client: InternalClient = ex["client"]

    async def quality_eval(state: CPState) -> dict[str, Any]:
        policy = await ex["policy_store"].get()
        spans = stratify([s for s in state.get("spans", []) if s["has_content"] and s["status"] == "ok"])
        stats = {"validator_scored": 0, "judge_scored": 0, "judge_failed": 0, "judge_skipped": 0}
        if not spans:
            return {"stats": {**state.get("stats", {}), "quality": stats}}
        contents = await store.contents([s["span_id"] for s in spans])
        ids = [s["span_id"] for s in spans if s["span_id"] in contents]
        done_val = await store.scored_span_ids("validator", VALIDATOR_VERSION, ids)
        rows: list[dict[str, Any]] = []
        calls_left = policy.evaluation.max_judge_calls_per_tick
        for s in spans:
            c = contents.get(s["span_id"])
            if c is None:
                continue
            text, calls = c["reply"] or "", c["tool_calls"] or []
            base = {"span_id": s["span_id"], "task_type": s["task_type"], "model": s["model"], "source": "traffic"}
            if s["span_id"] not in done_val:
                results = run_checks(text, calls, policy.quality_checks, needs_json=_needs_json(s["profile"]))
                bad = [r.name for r in results if not r.passed]
                rows.append({**base, "evaluator": "validator", "evaluator_version": VALIDATOR_VERSION,
                             "score": score(results), "verdict": "pass" if not bad else "fail:" + ",".join(bad)})
                stats["validator_scored"] += 1
            if ctx.out_of_time():
                break
            judge = pick_judge(policy, None, judged=s["model"], user_content=s["origin"] != "internal")
            if judge is None:
                stats["judge_skipped"] += 1
                continue
            evaluator = f"judge:{judge.id}"
            if calls_left <= 0 or await store.scored_span_ids(evaluator, RUBRIC_VERSION, [s["span_id"]]):
                continue
            calls_left -= 1
            res = await client.call(
                policy, judge, judge_messages(s["task_type"], c["messages"], text, calls),
                role="quality_judge", task_type=s["task_type"], run_id=f"cp-{state.get('run_id')}",
                parent_span_id=s["span_id"],
            )
            verdict = parse_verdict(res.text) if res.outcome is not None and res.outcome.ok else None
            if verdict is None:
                stats["judge_failed" if res.outcome is not None else "judge_skipped"] += 1
                continue
            rows.append({**base, "evaluator": evaluator, "evaluator_version": RUBRIC_VERSION,
                         "score": normalize(verdict[0]), "verdict": f"{verdict[0]}/5", "rationale": verdict[1]})
            stats["judge_scored"] += 1
        await store.write_scores(rows)
        return {"stats": {**state.get("stats", {}), "quality": stats}}

    async def golden_eval(state: CPState) -> dict[str, Any]:
        policy = await ex["policy_store"].get()
        cfg = policy.evaluation
        settings = ex["settings"]
        ds = load_dataset(ex.get("golden_dir"))
        now = datetime.now(UTC)
        models = sorted(policy.available_models(), key=lambda m: m.id)
        if not models or not ds.items:
            return {"stats": {**state.get("stats", {}), "golden": {"skipped": "no models or items"}}}

        last = await store.get_state("golden_last_cycle")
        due = (
            datetime.fromisoformat(last["at"]) + timedelta(hours=cfg.golden_interval_hours)
            if last and last.get("version") == ds.version and cfg.golden_interval_hours > 0 else None
        )
        if due is not None and due > now:
            return {"stats": {**state.get("stats", {}), "golden": {"skipped": "cycle not due"}}}
        prog = await store.get_state("golden_progress") or {}
        done: set[str] = set(prog.get("done", [])) if prog.get("version") == ds.version else set()
        chunks: list[tuple[str, int, list[GoldenItem]]] = []  # small units so a stopped tick loses little work
        for t in sorted({i.task_type for i in ds.items}):
            items_t = ds.for_task(t)
            chunks += [(t, k, items_t[k * CHUNK:(k + 1) * CHUNK]) for k in range((len(items_t) + CHUNK - 1) // CHUNK)]
        units = [(m, t, k, items, r) for m in models for (t, k, items) in chunks for r in range(cfg.golden_repeats)]
        budget_calls = int(ex.get("golden_calls_per_tick", 150))
        stats = {"calls": 0, "scored": 0, "skipped": 0, "units_done": 0}
        rows: list[dict[str, Any]] = []
        for m, task, k, unit_items, rep in units:
            uid = f"{m.id}|{task}|{k}|{rep}"
            if uid in done:
                continue
            if ctx.out_of_time() or stats["calls"] >= budget_calls:
                break
            complete = True
            unit_rows: list[dict[str, Any]] = []
            for item in unit_items:
                if ctx.out_of_time() or stats["calls"] >= budget_calls:
                    complete = False
                    break
                extra = {"mock_oracle": mock_oracle(item, m, rep)} if m.provider == "mock" else None
                res = await client.call(
                    policy, m, item.messages, role="golden_runner", task_type=task, run_id=f"cp-golden-{ds.version}",
                    payload_extra={k: v for k, v in item.request.items() if k in ("tools", "tool_choice", "response_format")},
                    provider_extra=extra,
                )
                if res.outcome is None:  # throttled: try the rest next tick
                    complete = False
                    stats["skipped"] += 1
                    break
                stats["calls"] += 1
                if not res.outcome.ok:
                    continue  # an error is not a wrong answer; it says nothing about quality
                verdict = golden_check(item, res.text, res.tool_calls or [], allow_exec=bool(settings.golden_exec_code))
                if verdict.skipped:
                    stats["skipped"] += 1
                    continue
                unit_rows.append({"span_id": res.span_id, "evaluator": "golden", "evaluator_version": ds.version,
                             "score": 1.0 if verdict.passed else 0.0, "verdict": "pass" if verdict.passed else "fail",
                             "rationale": verdict.detail, "task_type": task, "model": m.id, "source": "golden",
                             "item_id": item.id, "dataset_version": ds.version, "split": item.split})
                stats["scored"] += 1
            if not complete:  # a partly run unit is dropped whole and rerun next tick, so nothing is scored twice
                break
            rows += unit_rows
            done.add(uid)
            stats["units_done"] += 1
        if rows:
            await store.write_scores(rows)
        cycle_complete = all(f"{m.id}|{t}|{k}|{r}" in done for m, t, k, _, r in units)
        if cycle_complete:
            await store.set_state("golden_last_cycle", {"at": now.isoformat(), "version": ds.version})
            await store.set_state("golden_progress", {"version": ds.version, "done": []})
        else:
            await store.set_state("golden_progress", {"version": ds.version, "done": sorted(done)})
        return {"stats": {**state.get("stats", {}), "golden": {**stats, "cycle_complete": cycle_complete,
                                                              "dataset_version": ds.version}}}

    async def golden_cells(min_samples: int) -> dict[Any, Any]:
        return golden_quality(await store.scores_for(source="golden"), min_samples=min_samples)

    async def judge_calibration(state: CPState) -> dict[str, Any]:
        """Agreement of each judge with the human labels. Judges that disagree too much may not gate a policy."""
        pairs: dict[tuple[str, str], tuple[list[int], list[int]]] = {}
        for r in await store.judge_vs_human():
            j, h = pairs.setdefault((r["evaluator"], r["version"]), ([], []))
            j.append(r["judge"])
            h.append(r["human"])
        rows = [{"evaluator": e, "version": v, "n": len(j), "kappa": weighted_kappa(j, h),
                 "spearman": spearman([float(x) for x in j], [float(x) for x in h])} for (e, v), (j, h) in pairs.items()]
        await store.write_calibration(rows)
        return {"stats": {**state.get("stats", {}), "calibrated": len(rows)}}

    async def route_audit(state: CPState) -> dict[str, Any]:
        policy = await ex["policy_store"].get()
        cfg = policy.evaluation
        spans = [s for s in state.get("spans", []) if s["origin"] == "external" and s["status"] == "ok"][: cfg.audit_per_tick]
        counts: dict[str, int] = {}
        rows: list[dict[str, Any]] = []
        if spans:
            golden = await golden_cells(cfg.min_samples)
            for s in spans:
                a = audit_decision(policy, s, golden)
                counts[a.verdict] = counts.get(a.verdict, 0) + 1
                if a.score is not None:
                    rows.append({"span_id": s["span_id"], "evaluator": "route_audit", "evaluator_version": AUDIT_VERSION,
                                 "score": a.score, "verdict": a.verdict, "rationale": a.detail, "task_type": s["task_type"],
                                 "model": s["model"], "source": "traffic"})
            await store.write_scores(rows)
        return {"stats": {**state.get("stats", {}), "route_audit": counts}}

    async def cost_regret_analysis(state: CPState) -> dict[str, Any]:
        policy = await ex["policy_store"].get()
        golden = await golden_cells(policy.evaluation.min_samples)
        result = cost_regret(policy, await store.traffic_cells(REGRET_DAYS), golden)
        await store.set_state("cost_regret", {"computed_at": datetime.now(UTC).isoformat(), "window_days": REGRET_DAYS, **result})
        return {"stats": {**state.get("stats", {}), "regret_usd": round(result["total_regret_usd"], 8)}}

    async def self_monitor(state: CPState) -> dict[str, Any]:
        policy = await ex["policy_store"].get()
        usage = await store.internal_usage(24)
        internal = sum(u["shadow_cost_usd"] for u in usage)
        external = await store.external_shadow_cost(24)
        share = internal / external if external > 0 else None
        report = {"computed_at": datetime.now(UTC).isoformat(), "window_hours": 24, "roles": usage,
                  "internal_shadow_cost_usd": internal, "external_shadow_cost_usd": external, "internal_cost_share": share,
                  "overhead": [{**d, "day": d["day"].date().isoformat()} for d in await store.overhead_by_day(7)]}
        await store.set_state("self_monitor", report)
        over = share is not None and share > policy.evaluation.max_internal_cost_share
        if over and ex.get("sink") is not None:
            await ex["sink"].write_logs([LogEvent(
                source="gateway", kind="control_plane_cost", severity="warn",
                message=f"the gateway's own calls cost {share:.0%} of customer traffic (limit "
                        f"{policy.evaluation.max_internal_cost_share:.0%})",
                tags={"share": round(share or 0, 4)}, fingerprint="control-plane-cost")])
        return {"stats": {**state.get("stats", {}), "internal_cost_share": share, "internal_cost_alert": over}}

    return [("quality_eval", quality_eval), ("golden_eval", golden_eval), ("judge_calibration", judge_calibration), ("route_audit", route_audit),
            ("cost_regret_analysis", cost_regret_analysis), ("self_monitor", self_monitor)]
