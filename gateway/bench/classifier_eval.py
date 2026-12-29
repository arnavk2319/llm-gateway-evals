"""Does the LLM classifier tier earn its cost? (ticket #68, ADR 0005)

The router profiles a request with cheap rules first; when the rules' confidence is below `llm_classify.threshold`
and the tier is enabled, a small model classifies it instead. This compares the two on the golden set, where each
item's task type is known:

  rules only        accuracy of `build_profile`, split by whether the rules were confident (>= threshold) or not
  rules + classifier accuracy when the classifier overrides the low-confidence items (needs a live model)

The classifier can only change items below the threshold, so the share below it caps what it can ever fix, and the
accuracy of the confident items is what it cannot touch. The rules-only arm is deterministic and offline. The
classifier arm calls a real model, so it only runs with `--live <model id>` and the provider key in the environment.

    uv run python -m bench.classifier_eval                       # rules only, writes bench/results/classifier_eval.json
    uv run python -m bench.classifier_eval --live groq/llama-3.1-8b
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import DATA_DIR  # noqa: E402
from app.control_plane.golden import GoldenItem, load_dataset  # noqa: E402
from app.policy import load_policy_file  # noqa: E402
from app.profile import build_profile  # noqa: E402
from app.schemas import ChatRequest  # noqa: E402

RESULTS = Path(__file__).resolve().parent / "results" / "classifier_eval.json"
ROUTING_SET = Path(__file__).resolve().parent.parent / "evals" / "routing" / "natural.jsonl"
Classify = Callable[[GoldenItem], Awaitable[str | None]]


def load_natural() -> list[GoldenItem]:
    """Prompts phrased the way people write them, without the cue words ("classify", "extract", "summarize") the golden
    sets contain. Labels are by the author, so this is a probe of the rules' blind spots, not a measured accuracy."""
    items = []
    for line in ROUTING_SET.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            items.append(GoldenItem(id=r["id"], task_type=r["task_type"], messages=r["messages"], checker={}, request=r.get("request") or {}))
    return items


def rules_profile(item: GoldenItem) -> tuple[str, float]:
    req = ChatRequest.model_validate(item.payload())
    p = build_profile(req)
    return p.task_type, p.confidence


async def evaluate(items: Sequence[GoldenItem], threshold: float, classify: Classify | None = None) -> dict[str, Any]:
    """Per true task type: n, rules accuracy, share below the threshold, accuracy of the confident and unsure items,
    and, when a classifier is given, accuracy after it overrides the unsure items."""
    rows: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "rules_ok": 0, "unsure": 0, "unsure_rules_ok": 0, "sure": 0,
                                                            "sure_ok": 0, "clf_ok": 0, "clf_asked": 0, "clf_failed": 0, "confusions": defaultdict(int)})
    for it in items:
        pred, conf = rules_profile(it)
        r = rows[it.task_type]
        r["n"] += 1
        ok = pred == it.task_type
        r["rules_ok"] += ok
        if conf >= threshold:
            r["sure"] += 1
            r["sure_ok"] += ok
            final = pred
        else:
            r["unsure"] += 1
            r["unsure_rules_ok"] += ok
            final = pred
            if classify is not None:
                r["clf_asked"] += 1
                got = await classify(it)
                if got is None:
                    r["clf_failed"] += 1
                else:
                    final = got
        r["clf_ok"] += final == it.task_type
        if not ok:
            r["confusions"][f"{it.task_type}->{pred}"] += 1
    out: dict[str, Any] = {}
    for t, r in sorted(rows.items()):
        out[t] = {
            "n": r["n"], "rules_accuracy": r["rules_ok"] / r["n"], "below_threshold": r["unsure"] / r["n"],
            "accuracy_when_sure": r["sure_ok"] / r["sure"] if r["sure"] else None,
            "accuracy_when_unsure": r["unsure_rules_ok"] / r["unsure"] if r["unsure"] else None,
            "classifier_accuracy": r["clf_ok"] / r["n"] if classify is not None else None,
            "classifier_calls": r["clf_asked"], "classifier_failed": r["clf_failed"],
            "confusions": dict(r["confusions"]),
        }
    n = sum(v["n"] for v in out.values())
    out["ALL"] = {
        "n": n, "rules_accuracy": sum(v["rules_accuracy"] * v["n"] for v in out.values()) / n if n else None,
        "below_threshold": sum(v["below_threshold"] * v["n"] for v in out.values()) / n if n else None,
        "classifier_accuracy": (sum(v["classifier_accuracy"] * v["n"] for v in out.values() if v["classifier_accuracy"] is not None) / n) if classify is not None and n else None,
        "classifier_calls": sum(v["classifier_calls"] for v in out.values()),
    }
    return out


def decide(report: dict[str, Any], *, min_gain: float = 0.05, live: bool = False) -> dict[str, str]:
    """Per task type: 'off', 'on' or 'needs a live run'. The classifier is worth its cost only where it can raise
    accuracy by at least `min_gain` of the task's items: with no live arm the ceiling is the unsure items the rules got
    wrong, which is what it could at most fix."""
    out: dict[str, str] = {}
    for t, v in report.items():
        if t == "ALL":
            continue
        ceiling = v["below_threshold"] * (1 - (v["accuracy_when_unsure"] or 0.0)) if v["below_threshold"] else 0.0
        if live and v["classifier_accuracy"] is not None:
            gain = v["classifier_accuracy"] - v["rules_accuracy"]
            out[t] = "on" if gain >= min_gain else "off"
        elif ceiling < min_gain:
            out[t] = "off"
        else:
            out[t] = "needs a live run"
    return out


async def live_classifier(model_id: str) -> tuple[Classify, dict[str, Any]]:
    """The same call the gateway's `llm_classify` node makes, against a real provider."""
    import httpx

    from app.config import Settings
    from app.profile import KNOWN_TASKS
    from app.providers.registry import ProviderRegistry

    policy = load_policy_file(DATA_DIR / "seed_policy.yaml")
    spec = policy.model_by_id(model_id)
    if spec is None:
        raise SystemExit(f"{model_id} is not a model in the seed policy")
    stats: dict[str, Any] = {"calls": 0, "latency_ms": 0.0, "cost_usd": 0.0}
    client = httpx.AsyncClient()
    registry = ProviderRegistry(client, Settings())
    provider = registry.get(spec.provider, policy.providers[spec.provider])

    async def classify(item: GoldenItem) -> str | None:
        text = next((m["content"] for m in reversed(item.messages) if m.get("role") == "user" and isinstance(m.get("content"), str)), "")[:2000]
        payload = {"model": spec.model, "messages": [
            {"role": "system", "content": "TASK_CLASSIFIER. Reply with JSON only: " + '{"task_type": one of ' + json.dumps(sorted(KNOWN_TASKS)) + ', "complexity": "low"|"medium"|"high"}.'},
            {"role": "user", "content": text}], "response_format": {"type": "json_object"}, "max_tokens": 60, "temperature": 0}
        t0 = time.perf_counter()
        o = await provider.complete(spec, payload, timeout_s=10, extra={})
        stats["calls"] += 1
        stats["latency_ms"] += (time.perf_counter() - t0) * 1000
        if not o.ok:
            return None
        from app.pricing import compute_cost

        u = o.usage or {}
        stats["cost_usd"] += compute_cost(spec, u.get("prompt_tokens", 0), u.get("completion_tokens", 0))[0]
        try:
            t = json.loads(o.body["choices"][0]["message"]["content"])["task_type"]  # type: ignore[index]
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        return t if t in KNOWN_TASKS else None

    return classify, stats


def render(report: dict[str, Any], decision: dict[str, str], threshold: float) -> str:
    lines = [f"threshold {threshold}", "task            n  rules  below  sure  unsure  clf  decision"]
    f = lambda x: "  -  " if x is None else f"{x:5.0%}"  # noqa: E731
    for t, v in report.items():
        lines.append(f"{t:<14}{v['n']:>3} {f(v['rules_accuracy'])} {f(v['below_threshold'])} {f(v.get('accuracy_when_sure'))} {f(v.get('accuracy_when_unsure'))} {f(v['classifier_accuracy'])}  {decision.get(t, '')}")
    return "\n".join(lines)


async def main_async(args: argparse.Namespace) -> dict[str, Any]:
    ds = load_dataset()
    classify, stats = (await live_classifier(args.live)) if args.live else (None, {})
    sets = {"golden (cue words present)": ds.items, "natural (no cue words)": load_natural()}
    result: dict[str, Any] = {"dataset": ds.version, "threshold": args.threshold, "live_model": args.live, "sets": {}, "classifier_stats": stats}
    for name, items in sets.items():
        report = await evaluate(items, args.threshold, classify)
        decision = decide(report, min_gain=args.min_gain, live=bool(args.live))
        result["sets"][name] = {"report": report, "decision": decision}
        print(f"\n== {name}\n" + render(report, decision, args.threshold))
    RESULTS.parent.mkdir(exist_ok=True)
    RESULTS.write_text(json.dumps(result, indent=2, default=dict))
    return result


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--threshold", type=float, default=0.7)
    ap.add_argument("--min-gain", type=float, default=0.05)
    ap.add_argument("--live", metavar="MODEL_ID", help="also run the classifier arm against this model (needs its provider key)")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
