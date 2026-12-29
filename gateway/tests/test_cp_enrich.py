"""Pure pieces of the control plane's `enrich` step and the judge-budget sampling (tickets #58, #101)."""

from app.control_plane.graph import stratify, summarize_cells


def span(task="chat", model="m1", **kw):
    base = {"task_type": task, "model": model, "status": "ok", "fell_back": False, "attempt_count": 1,
            "latency_ms": 100, "overhead_ms": 2.0, "cost_usd": 0.001, "shadow_cost_usd": 0.004,
            "prompt_tokens": 10, "completion_tokens": 5, "origin": "external", "has_content": True,
            "span_id": "s"}
    return {**base, **kw}


def test_cells_carry_real_and_shadow_cost_retry_fallback_and_overhead():
    spans = [
        span(),
        span(attempt_count=2, cost_usd=0.003, overhead_ms=4.0),
        span(status="error", fell_back=True, latency_ms=300, overhead_ms=None),
        span(task="code", model="m2"),
    ]
    cells = {(c["task_type"], c["model"]): c for c in summarize_cells(spans)}
    c = cells[("chat", "m1")]
    assert c["n"] == 3 and abs(c["cost_usd"] - 0.005) < 1e-9 and abs(c["shadow_cost_usd"] - 0.012) < 1e-9
    assert abs(c["error_rate"] - 1 / 3) < 1e-9 and abs(c["fallback_rate"] - 1 / 3) < 1e-9
    assert abs(c["retry_rate"] - 1 / 3) < 1e-9 and c["tokens"] == 45
    assert c["overhead_p50_ms"] is not None and 2.0 <= c["overhead_p50_ms"] <= 4.0  # the span with no overhead is skipped
    assert cells[("code", "m2")]["n"] == 1 and cells[("code", "m2")]["retry_rate"] == 0


def test_missing_values_and_empty_windows_do_not_break_the_summary():
    assert summarize_cells([]) == []
    odd = span(task=None, model=None, latency_ms=None, overhead_ms=None, cost_usd=None, shadow_cost_usd=None,
               prompt_tokens=None, completion_tokens=None, attempt_count=None)
    (c,) = summarize_cells([odd])
    assert c["task_type"] == "(none)" and c["p50_ms"] is None and c["overhead_p95_ms"] is None and c["cost_usd"] == 0


def test_stratify_spreads_a_small_budget_over_every_task_type():
    burst = [span(task="chat", span_id=f"c{i}") for i in range(6)]
    rare = [span(task="code", span_id="k0"), span(task="review", span_id="r0")]
    order = [s["span_id"] for s in stratify(burst + rare)]
    assert sorted(order) == sorted(s["span_id"] for s in burst + rare)  # nothing lost or duplicated
    assert set(order[:3]) == {"c0", "k0", "r0"}  # the first three judge calls cover all three types
    assert [o for o in order if o.startswith("c")] == [f"c{i}" for i in range(6)]  # oldest first within a type
    assert stratify([]) == []
