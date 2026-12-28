"""Small statistics for evaluation (ADR 0004): bootstrap intervals, agreement with human labels.

Pure and deterministic (seeded), no numpy. Samples here are tens to thousands of scores, so plain Python is enough.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

DEFAULT_MIN_SAMPLES = 30


@dataclass(frozen=True)
class Cell:
    """One aggregated cell, e.g. (task type, model, evaluator). `sufficient` is False under the sample floor, in which
    case the cell is shown but must not support a policy change."""

    n: int
    mean: float | None
    lo: float | None
    hi: float | None
    sufficient: bool

    def to_dict(self) -> dict[str, float | int | bool | None]:
        return {"n": self.n, "mean": self.mean, "lo": self.lo, "hi": self.hi, "sufficient": self.sufficient}


def mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs)


def percentile(sorted_xs: Sequence[float], q: float) -> float:
    if not sorted_xs:
        raise ValueError("empty")
    k = (len(sorted_xs) - 1) * q
    f = int(k)
    c = min(f + 1, len(sorted_xs) - 1)
    return sorted_xs[f] + (sorted_xs[c] - sorted_xs[f]) * (k - f)


def bootstrap_ci(
    xs: Sequence[float], *, n_boot: int = 1000, alpha: float = 0.05, seed: int = 0
) -> tuple[float, float, float]:
    """Mean with a percentile bootstrap interval. A single value or constant data has a zero-width interval."""
    if not xs:
        raise ValueError("no data")
    m = mean(xs)
    if len(xs) == 1 or min(xs) == max(xs):
        return m, m, m
    rng = random.Random(seed)  # noqa: S311 (resampling, not security)
    n = len(xs)
    means = sorted(mean([xs[rng.randrange(n)] for _ in range(n)]) for _ in range(n_boot))
    return m, percentile(means, alpha / 2), percentile(means, 1 - alpha / 2)


def wilson(p: float, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a pass rate. Unlike a percentile bootstrap it is never zero-width, so 20 passes out of
    20 does not look like certainty. Use it for binary scores (golden items)."""
    if n <= 0:
        return 0.0, 1.0
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def summarize(xs: Sequence[float], *, min_samples: int = DEFAULT_MIN_SAMPLES, seed: int = 0) -> Cell:
    if not xs:
        return Cell(0, None, None, None, False)
    m, lo, hi = bootstrap_ci(xs, seed=seed)
    return Cell(len(xs), m, lo, hi, len(xs) >= min_samples)


def diff_ci(
    a: Sequence[float], b: Sequence[float], *, n_boot: int = 1000, alpha: float = 0.05, seed: int = 0
) -> tuple[float, float, float]:
    """Mean(a) - mean(b) with a bootstrap interval, resampling each group independently."""
    if not a or not b:
        raise ValueError("no data")
    d = mean(a) - mean(b)
    rng = random.Random(seed)  # noqa: S311
    na, nb = len(a), len(b)
    ds = sorted(
        mean([a[rng.randrange(na)] for _ in range(na)]) - mean([b[rng.randrange(nb)] for _ in range(nb)])
        for _ in range(n_boot)
    )
    return d, percentile(ds, alpha / 2), percentile(ds, 1 - alpha / 2)


def _ranks(xs: Sequence[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def pearson(x: Sequence[float], y: Sequence[float]) -> float | None:
    n = len(x)
    if n < 2 or n != len(y):
        return None
    mx, my = mean(x), mean(y)
    sx = sum((a - mx) ** 2 for a in x)
    sy = sum((b - my) ** 2 for b in y)
    if sx == 0 or sy == 0:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / (sx * sy) ** 0.5


def spearman(x: Sequence[float], y: Sequence[float]) -> float | None:
    """Rank correlation; None when it is undefined (fewer than two points or no variation)."""
    if len(x) != len(y):
        raise ValueError("length mismatch")
    return pearson(_ranks(x), _ranks(y))


def weighted_kappa(a: Sequence[int], b: Sequence[int], *, categories: Sequence[int] = (1, 2, 3, 4, 5)) -> float | None:
    """Cohen's kappa with quadratic weights for ordinal scores. 1.0 is perfect agreement, 0 is chance level.
    None when it is undefined (no data, or both raters constant on one value)."""
    if len(a) != len(b):
        raise ValueError("length mismatch")
    n = len(a)
    if n == 0:
        return None
    k = len(categories)
    idx = {c: i for i, c in enumerate(categories)}
    obs = [[0.0] * k for _ in range(k)]
    for x, y in zip(a, b, strict=True):
        obs[idx[x]][idx[y]] += 1
    row = [sum(r) for r in obs]
    col = [sum(obs[i][j] for i in range(k)) for j in range(k)]
    num = den = 0.0
    for i in range(k):
        for j in range(k):
            w = ((i - j) / (k - 1)) ** 2
            num += w * obs[i][j]
            den += w * row[i] * col[j] / n
    if den == 0:
        return None
    return 1.0 - num / den


def length_score_correlation(lengths: Sequence[float], scores: Sequence[float]) -> float | None:
    """A judge-bias check: does the score just track how long the reply is?"""
    return spearman(lengths, scores)
