"""The frozen success-rate degradation test (decision 0028's post-Milestone-10 amendment §3-§7;
decision 0032 §B; decision 0047 §14). Standard library only; pure.

For the last measured recovery window (`r_s` successes of `r_n`) and a comparator window
(`b_s` of `b_n`), the 2x2 table is

                success     failure
    recovery    r_s         r_n - r_s
    comparator  b_s         b_n - b_s

and the one-sided Fisher exact p-value for "recovery success probability < comparator success
probability" is the lower hypergeometric tail `P(R <= r_s)`, `R` the recovery row's successes
with every margin fixed. It is computed exactly, as a `Fraction`, from integer binomial terms.

Degradation holds only when both strict conditions hold:

    r_s / r_n < b_s / b_n - 0.01      AND      p < 0.05

compared exactly (rationals), never in floating point. Missing or invalid evidence is
UNAVAILABLE, never "not degraded" (0028 §5). The primary diagnostic compares against the
post-fault `fault_verification_window`; the sensitivity diagnostic against `steady_state`. They
are separate functions and are never blended (0028 §4).
"""

from __future__ import annotations

import math
from enum import StrEnum
from fractions import Fraction

DELTA = Fraction(1, 100)  # 0028 §3: an operational floor, (300 - 297) / 300
ALPHA = Fraction(5, 100)  # 0028 §3: one-sided
RATE_TOLERANCE = 1e-9  # the stored-rate arithmetic tolerance the record validator uses


class FisherInputError(ValueError):
    """Counts that can't form a 2x2 table."""


class Degradation(StrEnum):
    DEGRADED = "degraded"
    NOT_DEGRADED = "not_degraded"
    UNAVAILABLE = "unavailable"


def _check(r_s: int, r_n: int, b_s: int, b_n: int) -> None:
    for name, v in (("r_s", r_s), ("r_n", r_n), ("b_s", b_s), ("b_n", b_n)):
        if type(v) is not int:
            raise FisherInputError(f"{name} must be an integer, got {v!r}")
        if v < 0:
            raise FisherInputError(f"{name} must be non-negative, got {v}")
    if r_n == 0 or b_n == 0:
        raise FisherInputError("a window with zero attempts has no success rate")
    if r_s > r_n or b_s > b_n:
        raise FisherInputError(f"successes exceed attempts: {r_s}/{r_n} vs {b_s}/{b_n}")


def lower_tail_p(r_s: int, r_n: int, b_s: int, b_n: int) -> Fraction:
    """P(R <= r_s) exactly, R ~ Hypergeometric(N = r_n + b_n, K = r_s + b_s, draws = r_n)."""
    _check(r_s, r_n, b_s, b_n)
    n_total = r_n + b_n
    k_total = r_s + b_s
    lo = max(0, k_total - b_n)  # the recovery row can't hold fewer successes than this
    # term(k) = C(K, k) * C(N - K, r_n - k); consecutive terms are exact integer ratios.
    term = math.comb(k_total, lo) * math.comb(n_total - k_total, r_n - lo)
    total = 0
    for k in range(lo, r_s + 1):
        total += term
        term = term * (k_total - k) * (r_n - k) // ((k + 1) * (n_total - k_total - r_n + k + 1))
    return Fraction(total, math.comb(n_total, r_n))


def degraded_from_counts(r_s: int, r_n: int, b_s: int, b_n: int) -> bool:
    """The binary term from valid counts: both strict conditions."""
    _check(r_s, r_n, b_s, b_n)
    effect = Fraction(r_s, r_n) < Fraction(b_s, b_n) - DELTA
    return effect and lower_tail_p(r_s, r_n, b_s, b_n) < ALPHA


def _counts(window) -> tuple[int, int] | None:
    """(succeeded, size) of a stored window, or None when 0028 §5 makes it unavailable."""
    if window is None or getattr(window, "state", None) != "complete":
        return None
    succeeded, size, rate = window.succeeded, window.size, window.success_rate
    if type(succeeded) is not int or type(size) is not int or size <= 0 or succeeded < 0:
        return None
    if succeeded > size or rate is None:
        return None
    if not math.isclose(rate, succeeded / size, rel_tol=0.0, abs_tol=RATE_TOLERANCE):
        return None  # stored counts inconsistent with the stored rate
    return succeeded, size


def degradation(recovery_windows, comparator) -> Degradation:
    """The frozen rule on the last measured recovery window against one comparator window."""
    if not recovery_windows:
        return Degradation.UNAVAILABLE
    recovery = _counts(recovery_windows[-1])  # the last measured recovery window (0028 §3)
    base = _counts(comparator)
    if recovery is None or base is None:
        return Degradation.UNAVAILABLE
    r_s, r_n = recovery
    b_s, b_n = base
    return (
        Degradation.DEGRADED
        if degraded_from_counts(r_s, r_n, b_s, b_n)
        else (Degradation.NOT_DEGRADED)
    )


def primary_postfault_degradation(record) -> Degradation:
    """Primary: against the post-fault `fault_verification_window` (0028 §4 A)."""
    return degradation(
        getattr(record, "recovery_windows", None),
        getattr(record, "fault_verification_window", None),
    )


def sensitivity_steady_state_degradation(record) -> Degradation:
    """Sensitivity: against the pre-fault `steady_state` (0028 §4 B). Never blended with the
    primary diagnostic."""
    return degradation(
        getattr(record, "recovery_windows", None), getattr(record, "steady_state", None)
    )
