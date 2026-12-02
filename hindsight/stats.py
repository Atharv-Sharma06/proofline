"""Small-sample statistics, standard library only.

Benchmarks of this kind have tens of cases, not thousands. The honest outputs
at that size are intervals and "cannot tell these two apart", so that is what
this module produces.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence


def percentile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return float("nan")
    pos = (len(sorted_values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def interval(values: Sequence[float], level: float = 0.95) -> tuple[float, float]:
    clean = sorted(v for v in values if not math.isnan(v))
    if not clean:
        return (float("nan"), float("nan"))
    alpha = (1 - level) / 2
    return (percentile(clean, alpha), percentile(clean, 1 - alpha))


def resamples(n: int, reps: int, rng: random.Random) -> list[list[int]]:
    """`reps` bootstrap index lists over `n` items. Shared by every provider so
    that comparisons between providers are paired on the same resampled cases."""
    if n == 0:
        return [[] for _ in range(reps)]
    return [[rng.randrange(n) for _ in range(n)] for _ in range(reps)]


def sign_test(diffs: Sequence[float]) -> float:
    """Exact two-sided sign test on paired differences; ties are dropped."""
    pos = sum(d > 0 for d in diffs)
    neg = sum(d < 0 for d in diffs)
    n = pos + neg
    if n == 0:
        return 1.0
    k = min(pos, neg)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, 2 * tail)


def holm(pvalues: Sequence[float]) -> list[float]:
    """Holm step-down adjustment for testing every pair of providers at once."""
    order = sorted(range(len(pvalues)), key=lambda i: pvalues[i])
    adjusted = [0.0] * len(pvalues)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (len(pvalues) - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def wilson_halfwidth(n: int, p: float = 0.5, z: float = 1.96) -> float:
    """Half-width of a Wilson interval: the resolution `n` cases can support."""
    if n == 0:
        return float("nan")
    denom = 1 + z * z / n
    return z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom


def bootstrap(statistic: Callable[[list[int]], float], index_sets: list[list[int]]) -> list[float]:
    return [statistic(idx) for idx in index_sets]
