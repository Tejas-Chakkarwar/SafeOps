"""Small exact descriptive statistics for the pilot analysis. Written by hand (CLAUDE.md): a
bug here produces wrong numbers without crashing, so each function is tested directly."""

from __future__ import annotations

import math
from collections.abc import Sequence
from fractions import Fraction


def describe(values: Sequence[float]) -> dict:
    """min, median, mean, max of the stored values; every entry null when there are none."""
    if not values:
        return {"min": None, "median": None, "mean": None, "max": None}
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    exact = [Fraction(v) for v in ordered]
    median = exact[mid] if n % 2 else (exact[mid - 1] + exact[mid]) / 2
    return {
        "min": ordered[0],
        "median": float(median),
        "mean": float(sum(exact) / n),
        "max": ordered[-1],
    }


def average_ranks(values: Sequence[float]) -> list[Fraction]:
    """1-based ranks, ties sharing the mean of the positions they occupy."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks: list[Fraction] = [Fraction(0)] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        shared = Fraction(i + 1 + j + 1, 2)
        for k in range(i, j + 1):
            ranks[order[k]] = shared
        i = j + 1
    return ranks


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Spearman's rho (Pearson on average ranks). Null when n < 2 or either side is constant:
    a correlation with no variation is undefined, not zero. No p-value is computed."""
    if len(xs) != len(ys):
        raise ValueError("paired values must have equal length")
    n = len(xs)
    if n < 2 or len(set(xs)) < 2 or len(set(ys)) < 2:
        return None
    rx, ry = average_ranks(xs), average_ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    return float(cov) / math.sqrt(float(vx * vy))
