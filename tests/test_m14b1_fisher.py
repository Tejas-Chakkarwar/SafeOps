"""M14B-1: the frozen one-sided Fisher exact degradation rule (decision 0028's post-Milestone-10
amendment §3-§7; decision 0032 §B.4-§B.5; decision 0047 §14).

Expected values are the decisions' own figures, written out. A second, independent implementation
(math.lgamma in log space with a max shift, as 0028 §7 names) cross-checks the exact one over an
exhaustive small grid. Pure; offline; standard library only.
"""

from __future__ import annotations

import math
from fractions import Fraction
from types import SimpleNamespace

import pytest

from safeops.analysis import fisher as fs
from safeops.analysis.fisher import Degradation, FisherInputError, lower_tail_p


def lgamma_tail(r_s: int, r_n: int, b_s: int, b_n: int) -> float:
    """Independent: log-space hypergeometric pmf, summed with a max shift."""
    n, k = r_n + b_n, r_s + b_s

    def lc(a, b):
        return math.lgamma(a + 1) - math.lgamma(b + 1) - math.lgamma(a - b + 1)

    lo = max(0, k - b_n)
    logs = [lc(k, i) + lc(n - k, r_n - i) - lc(n, r_n) for i in range(lo, r_s + 1)]
    top = max(logs)
    return math.exp(top) * sum(math.exp(x - top) for x in logs)


# --- the frozen regression corpus ---------------------------------------------------------------


def test_the_exact_small_tables_of_0028_section_7() -> None:
    assert lower_tail_p(1, 4, 3, 4) == Fraction(17, 70)
    assert lower_tail_p(0, 5, 5, 5) == Fraction(1, 252)


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ((3, 10, 8, 10), 0.034889),  # 0032 §B.5
        ((56, 300, 89, 300), 0.001105),  # 0028 §7, 0032 §B.5
        ((297, 300, 300, 300), 0.124374),  # 0028 §7, 0032 §B.5
    ],
)
def test_the_six_place_regression_values(table, expected) -> None:
    assert round(float(lower_tail_p(*table)), 6) == expected


@pytest.mark.parametrize(
    ("table", "expected"), [((64, 300, 83, 300), 0.0437), ((65, 300, 83, 300), 0.0536)]
)
def test_the_worked_figures_at_83_of_300(table, expected) -> None:  # 0032 §B.4
    assert round(float(lower_tail_p(*table)), 4) == expected


def smallest_significant_deficit(b_s: int, n: int) -> int:
    d = 0
    while not lower_tail_p(b_s - d, n, b_s, n) < Fraction(1, 20):
        d += 1
    return d


@pytest.mark.parametrize(
    ("b_s", "deficit"),
    [
        (56, 16),
        (80, 19),
        (83, 19),
        (85, 19),
        (89, 19),
        (96, 20),
        (150, 22),
        (270, 15),
        (297, 7),
        (300, 5),
    ],
)
def test_the_smallest_significant_deficits_at_300(b_s, deficit) -> None:  # 0028 §3, 0032 §B.4
    assert smallest_significant_deficit(b_s, 300) == deficit


@pytest.mark.parametrize(("n", "b_s", "rate"), [(3000, 2970, 0.0053), (10000, 9900, 0.0026)])
def test_at_large_windows_fisher_reaches_significance_below_the_floor(n, b_s, rate) -> None:
    assert round(smallest_significant_deficit(b_s, n) / n, 4) == rate  # 0032 §B.4


def test_the_exact_tail_agrees_with_an_independent_log_space_sum() -> None:
    for r_n in range(1, 9):
        for b_n in range(1, 9):
            for r_s in range(r_n + 1):
                for b_s in range(b_n + 1):
                    exact = float(lower_tail_p(r_s, r_n, b_s, b_n))
                    assert math.isclose(exact, lgamma_tail(r_s, r_n, b_s, b_n), rel_tol=1e-9)
    for t in ((56, 300, 89, 300), (64, 300, 83, 300), (2955, 3000, 2985, 3000), (7, 20, 3, 9)):
        assert math.isclose(float(lower_tail_p(*t)), lgamma_tail(*t), rel_tol=1e-9)


# --- direction ----------------------------------------------------------------------------------


def test_the_tail_is_the_lower_one() -> None:
    # Recovery far worse than the comparator: a small lower-tail p.
    assert lower_tail_p(0, 5, 5, 5) == Fraction(1, 252)
    # Recovery far better: the lower tail is everything, p = 1.
    assert lower_tail_p(5, 5, 0, 5) == 1
    # Not the upper tail and not two-sided.
    upper = 1 - lower_tail_p(0, 5, 5, 5) + Fraction(1, 252)
    assert lower_tail_p(0, 5, 5, 5) not in (upper, 2 * Fraction(1, 252))


def test_better_recovery_is_never_degraded() -> None:
    assert fs.degraded_from_counts(300, 300, 56, 300) is False


# --- the strict boundaries ----------------------------------------------------------------------


def test_p_exactly_0_05_is_not_significant() -> None:
    # 0/1 vs 19/19: p = C(19,0) C(1,1) / C(20,1) = 1/20 exactly; the effect condition holds.
    assert lower_tail_p(0, 1, 19, 19) == Fraction(1, 20)
    assert Fraction(0, 1) < Fraction(19, 19) - Fraction(1, 100)
    assert fs.degraded_from_counts(0, 1, 19, 19) is False
    # 0/1 vs 20/20: p = 1/21, just below 0.05: degraded.
    assert lower_tail_p(0, 1, 20, 20) == Fraction(1, 21)
    assert fs.degraded_from_counts(0, 1, 20, 20) is True
    # 0/1 vs 18/18: p = 1/19, just above: not degraded.
    assert lower_tail_p(0, 1, 18, 18) == Fraction(1, 19)
    assert fs.degraded_from_counts(0, 1, 18, 18) is False


def test_a_rate_difference_of_exactly_0_01_is_not_degraded() -> None:
    # 0.985 vs 0.995 at 3000 attempts: Fisher is significant, the floor is exactly met.
    assert lower_tail_p(2955, 3000, 2985, 3000) < Fraction(1, 1000)
    assert Fraction(2985, 3000) - Fraction(2955, 3000) == Fraction(1, 100)
    assert fs.degraded_from_counts(2955, 3000, 2985, 3000) is False
    assert fs.degraded_from_counts(2954, 3000, 2985, 3000) is True  # just above the floor


def test_the_floor_is_exact_not_floating_point(monkeypatch) -> None:
    monkeypatch.setattr(fs, "lower_tail_p", lambda *a: Fraction(0))  # isolate the floor
    assert fs.degraded_from_counts(89, 100, 90, 100) is False  # exactly 0.01
    assert fs.degraded_from_counts(88, 100, 90, 100) is True  # 0.02
    assert fs.degraded_from_counts(7, 10, 71, 100) is False  # 0.70 vs 0.71: exactly 0.01
    assert fs.degraded_from_counts(699, 1000, 71, 100) is True  # just above


def test_both_conditions_are_required() -> None:
    # Fisher significant, floor not met: covered above. Floor met, Fisher not significant:
    assert Fraction(1, 4) < Fraction(3, 4) - Fraction(1, 100)
    assert lower_tail_p(1, 4, 3, 4) == Fraction(17, 70)
    assert fs.degraded_from_counts(1, 4, 3, 4) is False
    assert fs.degraded_from_counts(0, 5, 5, 5) is True


def test_zero_and_full_successes() -> None:
    assert lower_tail_p(0, 10, 0, 10) == 1
    assert fs.degraded_from_counts(0, 10, 0, 10) is False
    assert lower_tail_p(10, 10, 10, 10) == 1
    assert fs.degraded_from_counts(10, 10, 10, 10) is False


def test_unequal_window_sizes() -> None:
    assert lower_tail_p(7, 20, 3, 9) == sum(
        Fraction(math.comb(10, k) * math.comb(19, 20 - k), math.comb(29, 20)) for k in range(1, 8)
    )
    assert fs.degraded_from_counts(1, 20, 9, 9) is True


@pytest.mark.parametrize(
    "table",
    [
        (-1, 5, 3, 5),
        (1, -5, 3, 5),
        (6, 5, 3, 5),
        (1, 5, 6, 5),
        (0, 0, 3, 5),
        (1, 5, 0, 0),
        (1.0, 5, 3, 5),
        (True, 5, 3, 5),
    ],
)
def test_invalid_counts_are_refused(table) -> None:
    with pytest.raises(FisherInputError):
        lower_tail_p(*table)
    with pytest.raises(FisherInputError):
        fs.degraded_from_counts(*table)


# --- windows: unavailable is never clean --------------------------------------------------------


def w(succeeded=280, size=300, state="complete", rate="auto"):
    if rate == "auto":
        rate = None if succeeded is None else succeeded / size
    return SimpleNamespace(state=state, size=size, succeeded=succeeded, success_rate=rate)


def record(recovery, postfault, steady):
    return SimpleNamespace(
        recovery_windows=recovery, fault_verification_window=postfault, steady_state=steady
    )


def test_the_two_diagnostics_use_their_own_comparators() -> None:
    r = record([w(succeeded=10), w(succeeded=60)], postfault=w(succeeded=89), steady=w(300))
    assert fs.primary_postfault_degradation(r) is Degradation.DEGRADED  # 60 vs 89
    r = record([w(succeeded=100)], postfault=w(succeeded=89), steady=w(300))
    assert fs.primary_postfault_degradation(r) is Degradation.NOT_DEGRADED
    assert fs.sensitivity_steady_state_degradation(r) is Degradation.DEGRADED  # 100 vs 300


def test_the_last_recovery_window_is_used() -> None:
    r = record([w(succeeded=0), w(succeeded=300)], postfault=w(succeeded=89), steady=w(300))
    assert fs.primary_postfault_degradation(r) is Degradation.NOT_DEGRADED
    r = record([w(succeeded=300), w(succeeded=0)], postfault=w(succeeded=89), steady=w(300))
    assert fs.primary_postfault_degradation(r) is Degradation.DEGRADED


@pytest.mark.parametrize(
    "case",
    [
        "no_comparator",
        "comparator_failed",
        "comparator_timeout",
        "comparator_no_succeeded",
        "comparator_rate_mismatch",
        "comparator_no_rate",
        "no_recovery",
        "empty_recovery",
        "last_recovery_failed",
        "last_recovery_no_succeeded",
        "last_recovery_rate_mismatch",
        "last_recovery_over_size",
    ],
)
def test_missing_or_invalid_evidence_is_unavailable_never_clean(case) -> None:
    recovery, base = [w(succeeded=0)], w(succeeded=300)  # would otherwise be DEGRADED
    if case == "no_comparator":
        base = None
    elif case == "comparator_failed":
        base = w(succeeded=None, state="failed")
    elif case == "comparator_timeout":
        base = w(succeeded=None, state="timeout")
    elif case == "comparator_no_succeeded":
        base = w(succeeded=None, rate=1.0)
    elif case == "comparator_rate_mismatch":
        base = w(succeeded=300, rate=0.5)
    elif case == "comparator_no_rate":
        base = w(succeeded=300, rate=None)
    elif case == "no_recovery":
        recovery = None
    elif case == "empty_recovery":
        recovery = []
    elif case == "last_recovery_failed":
        recovery = [w(succeeded=0), w(succeeded=None, state="failed")]
    elif case == "last_recovery_no_succeeded":
        recovery = [w(succeeded=None, rate=0.0)]
    elif case == "last_recovery_rate_mismatch":
        recovery = [w(succeeded=0, rate=0.5)]
    elif case == "last_recovery_over_size":
        recovery = [w(succeeded=301, size=300, rate=301 / 300)]
    assert fs.degradation(recovery, base) is Degradation.UNAVAILABLE
    r = record(recovery, postfault=base, steady=base)
    assert fs.primary_postfault_degradation(r) is Degradation.UNAVAILABLE
    assert fs.sensitivity_steady_state_degradation(r) is Degradation.UNAVAILABLE


def test_the_frozen_constants() -> None:
    assert fs.DELTA == Fraction(1, 100) and fs.ALPHA == Fraction(1, 20)
