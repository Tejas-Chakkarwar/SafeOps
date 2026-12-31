"""How every M15 rate is written (decision 0054 §5.2, §5.16; gate A-1 Q4 and Q10 B).

A rate is `{numerator, denominator, value, ci95}`. `value` is the Python float of
`numerator / denominator`; counts are integers; nothing is rounded in the data. A denominator of
0 gives `value = null` and `ci95 = null`: never 0, never divided.

`ci95` is the exact equal-tailed two-sided Clopper-Pearson 95% interval for `x` successes of `n`,
`X ~ Binomial(n, p)`: the lower bound is exactly 0 when `x = 0`, otherwise the `p` with
`P(X >= x | n, p) = 0.025`; the upper bound is exactly 1 when `x = n`, otherwise the `p` with
`P(X <= x | n, p) = 0.025`. A bound other than 0 or 1 is computed exactly as 0054 §5.2 fixes it:
50 bisection steps from `lo = 0, hi = 1` in `fractions.Fraction` arithmetic, each tail the exact
sum of `comb(n, i) * p**i * (1 - p)**(n - i)` over its range and compared with the exact 1/40;
the stored value is `float((lo + hi) / 2)` after the 50 steps. That midpoint is a dyadic rational
with denominator 2**51, so the conversion is exact and lies within 2**-51 of the bound: a
deterministic representation of the (generally irrational) bound, not the bound itself.

The intervals are descriptive uncertainty only: no hypothesis test, no decision rule. Nothing in
SafeOps reads `ci95` to decide anything. Written by hand (CLAUDE.md): a bug here produces wrong
numbers without crashing, so tests/test_m15b1_rates.py checks every case against an independent
exact computation.
"""

from __future__ import annotations

import math
from fractions import Fraction

BISECTION_STEPS = 50
ALPHA_HALF = Fraction(1, 40)  # 0.025, exactly
CI_LABEL = "exact Clopper–Pearson 95%, descriptive only; no hypothesis test, no decision rule"
CI_METHOD = "exact equal-tailed two-sided Clopper–Pearson 95% (decision 0054 §5.2)"


def _count(value: object, what: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"a rate's {what} must be a non-negative int, got {value!r}")
    return value


def _tail(n: int, p: Fraction, indices: range) -> Fraction:
    """The exact sum of comb(n, i) * p**i * (1 - p)**(n - i) over `indices`, as a Fraction:
    one common denominator, so the sum is exact and quick for a dyadic `p`."""
    a, b = p.numerator, p.denominator
    c = b - a  # 1 - p = c / b
    total = sum(math.comb(n, i) * a**i * c ** (n - i) for i in indices)
    return Fraction(total, b**n)


def _upper_tail(x: int, n: int, p: Fraction) -> Fraction:
    """P(X >= x | n, p)."""
    return _tail(n, p, range(x, n + 1))


def _lower_tail(x: int, n: int, p: Fraction) -> Fraction:
    """P(X <= x | n, p)."""
    return _tail(n, p, range(0, x + 1))


def _lower(x: int, n: int) -> float:
    """The lower bound, x > 0: lo moves up while P(X >= x | n, mid) < 1/40."""
    lo, hi = Fraction(0), Fraction(1)
    for _ in range(BISECTION_STEPS):
        mid = (lo + hi) / 2
        if _upper_tail(x, n, mid) < ALPHA_HALF:
            lo = mid
        else:
            hi = mid
    return float((lo + hi) / 2)


def _upper(x: int, n: int) -> float:
    """The upper bound, x < n: lo moves up while P(X <= x | n, mid) > 1/40."""
    lo, hi = Fraction(0), Fraction(1)
    for _ in range(BISECTION_STEPS):
        mid = (lo + hi) / 2
        if _lower_tail(x, n, mid) > ALPHA_HALF:
            lo = mid
        else:
            hi = mid
    return float((lo + hi) / 2)


def clopper_pearson(x: int, n: int) -> tuple[float, float]:
    """The stored (lower, upper) bounds for `x` of `n`, n > 0."""
    x, n = _count(x, "numerator"), _count(n, "denominator")
    if n == 0 or x > n:
        raise ValueError(f"no interval for {x} of {n}: need 0 <= x <= n and n > 0")
    lower = 0.0 if x == 0 else _lower(x, n)
    upper = 1.0 if x == n else _upper(x, n)
    return lower, upper


def rate(numerator: int, denominator: int) -> dict:
    """One §5.2 rate."""
    x, n = _count(numerator, "numerator"), _count(denominator, "denominator")
    if x > n:
        raise ValueError(f"a rate's numerator {x} exceeds its denominator {n}")
    if n == 0:
        return {"numerator": x, "denominator": n, "value": None, "ci95": None}
    lower, upper = clopper_pearson(x, n)
    return {
        "numerator": x,
        "denominator": n,
        "value": x / n,
        "ci95": {"lower": lower, "upper": upper},
    }
