"""Synthetic request generator with a fixed seed (ADR 0007): a published task mix with realistic size spread.

It yields request *profiles*, the same shape the gateway records in `spans.profile`, so one generator feeds the
benchmark simulation and, via `to_chat`, a live run against a gateway.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from typing import Any

# Share of traffic by task type. Published in the report; change it and the numbers change.
MIX: dict[str, float] = {
    "classification": 0.22, "extraction": 0.14, "summarization": 0.14, "chat": 0.22,
    "code": 0.16, "agent_tool": 0.07, "review": 0.05,
}
_SIZE = {  # (context tokens median, expected output tokens)
    "classification": (150, 16), "extraction": (600, 200), "summarization": (1500, 300), "chat": (300, 300),
    "code": (700, 600), "agent_tool": (500, 300), "review": (1200, 300),
}


def generate(n: int, seed: int, mix: dict[str, float] | None = None) -> Iterator[dict[str, Any]]:
    rng = random.Random(seed)  # noqa: S311 (reproducible workload, not security)
    tasks, weights = zip(*(mix or MIX).items(), strict=True)
    for _ in range(n):
        task = rng.choices(tasks, weights)[0]
        ctx, out = _SIZE[task]
        ctx = max(20, int(rng.lognormvariate(0, 0.5) * ctx))
        yield {
            "task_type": task,
            "profile": {
                "task_type": task,
                "complexity": rng.choices(["low", "medium", "high"], [0.35, 0.5, 0.15])[0],
                "needs_tools": task == "agent_tool",
                "needs_json": task == "extraction" and rng.random() < 0.5,
                "context_tokens": ctx,
                "expected_output_tokens": out,
                "risk": "high" if rng.random() < 0.05 else "low",
            },
            "prompt_tokens": ctx,
            "completion_tokens": out,
        }


def to_chat(row: dict[str, Any]) -> dict[str, Any]:
    """A chat request that makes the gateway classify the row as this task (for a live run)."""
    return {"model": "auto", "messages": [{"role": "user", "content": f"[{row['task_type']}] request"}],
            "metadata": {"task_type": row["task_type"]}}
