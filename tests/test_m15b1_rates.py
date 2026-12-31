"""M15B-1: the rate primitive and the exact Clopper-Pearson interval (decision 0054 §5.2, §5.16).

Every expected value here is computed independently of `safeops.analysis.rates`: closed forms
where the binomial tail has one (x = 0, x = n, n = 2), the test's own exact-integer bisection for
the stored-value rule, and the bound's defining property checked in exact arithmetic on either
side of the stored value. Offline and pure.
"""

from __future__ import annotations

import math
from fractions import Fraction

import pytest

from safeops.analysis import rates

ALPHA_HALF = Fraction(1, 40)  # 0.025, exactly
STEPS = 50


# --- the test's own exact computation -------------------------------------------------------------


def upper_tail(x: int, n: int, p: Fraction) -> Fraction:
    """P(X >= x | n, p), exactly (the test's own sum, from the top down)."""
    return sum(
        (Fraction(math.comb(n, i)) * p**i * (1 - p) ** (n - i) for i in range(n, x - 1, -1)),
        Fraction(0),
    )


def lower_tail(x: int, n: int, p: Fraction) -> Fraction:
    """P(X <= x | n, p) = 1 - P(X >= x + 1 | n, p), exactly."""
    return 1 - upper_tail(x + 1, n, p) if x < n else Fraction(1)


def bisect_integers(x: int, n: int, side: str, steps: int = STEPS) -> tuple[int, int, int]:
    """0054 §5.2's bisection in the test's own exact-integer form: the bracket is
    [lo / 2**k, hi / 2**k], and a midpoint is the integer lo + hi over 2**(k+1)."""
    lo, hi, k = 0, 1, 0
    for _ in range(steps):
        lo, hi, k = 2 * lo, 2 * hi, k + 1
        mid = (lo + hi) // 2
        p = Fraction(mid, 2**k)
        if side == "lower":
            go_up = upper_tail(x, n, p) < ALPHA_HALF
        else:
            go_up = lower_tail(x, n, p) > ALPHA_HALF
        if go_up:
            lo = mid
        else:
            hi = mid
    return lo, hi, k


def stored_value(x: int, n: int, side: str) -> float:
    """The stored representation: float((lo + hi) / 2) after the 50 steps (exact: denominator
    2**51)."""
    lo, hi, k = bisect_integers(x, n, side)
    return float(Fraction(lo + hi, 2 ** (k + 1)))


# --- the primitive --------------------------------------------------------------------------------


def test_a_rate_is_numerator_denominator_value_and_ci95() -> None:
    r = rates.rate(3, 11)
    assert set(r) == {"numerator", "denominator", "value", "ci95"}
    assert r["numerator"] == 3 and type(r["numerator"]) is int
    assert r["denominator"] == 11 and type(r["denominator"]) is int
    assert type(r["value"]) is float and r["value"].hex() == (3 / 11).hex()
    assert set(r["ci95"]) == {"lower", "upper"}


def test_denominator_zero_is_null_value_and_null_interval() -> None:
    assert rates.rate(0, 0) == {"numerator": 0, "denominator": 0, "value": None, "ci95": None}


@pytest.mark.parametrize(
    ("x", "n"), [(-1, 3), (4, 3), (1, -1), (True, 3), (1, True), (1.0, 3), (1, 3.0), (None, 3)]
)
def test_a_rate_needs_integer_counts_with_0_le_x_le_n(x, n) -> None:
    with pytest.raises(ValueError):
        rates.rate(x, n)


def test_the_value_is_python_division_never_rounded() -> None:
    for x, n in [(1, 3), (2, 3), (97, 193), (193, 193), (0, 250), (1, 250)]:
        assert rates.rate(x, n)["value"].hex() == (x / n).hex()


# --- the boundary values: exactly 0 and exactly 1 -------------------------------------------------


@pytest.mark.parametrize("n", [1, 2, 11, 250])
def test_x_zero_has_lower_bound_exactly_zero_and_the_closed_form_upper(n) -> None:
    lower, upper = rates.clopper_pearson(0, n)
    assert lower == 0.0 and lower.hex() == (0.0).hex() and type(lower) is float
    # P(X <= 0 | n, p) = (1 - p)^n = 0.025  =>  p_U = 1 - 0.025^(1/n)
    assert abs(upper - (1 - 0.025 ** (1 / n))) < 2**-48
    assert upper.hex() == stored_value(0, n, "upper").hex()


@pytest.mark.parametrize("n", [1, 2, 11, 250])
def test_x_equal_n_has_upper_bound_exactly_one_and_the_closed_form_lower(n) -> None:
    lower, upper = rates.clopper_pearson(n, n)
    assert upper == 1.0 and upper.hex() == (1.0).hex() and type(upper) is float
    # P(X >= n | n, p) = p^n = 0.025  =>  p_L = 0.025^(1/n)
    assert abs(lower - 0.025 ** (1 / n)) < 2**-48
    assert lower.hex() == stored_value(n, n, "lower").hex()


def test_the_rate_carries_the_exact_boundaries() -> None:
    assert rates.rate(0, 5)["ci95"]["lower"] == 0.0
    assert rates.rate(5, 5)["ci95"]["upper"] == 1.0
    assert rates.rate(5, 5)["value"] == 1.0


# --- an interior value ----------------------------------------------------------------------------


def test_one_of_two_matches_its_closed_forms() -> None:
    # n = 2, x = 1: P(X >= 1) = 1 - (1 - p)^2 = 0.025 and P(X <= 1) = 1 - p^2 = 0.025.
    lower, upper = rates.clopper_pearson(1, 2)
    assert abs(lower - (1 - math.sqrt(0.975))) < 2**-48
    assert abs(upper - math.sqrt(0.975)) < 2**-48


def test_three_of_eleven_against_the_independent_exact_computation() -> None:
    lower, upper = rates.clopper_pearson(3, 11)
    # The stored-value rule, computed by the test's own exact-integer bisection.
    assert lower.hex() == stored_value(3, 11, "lower").hex()
    assert upper.hex() == stored_value(3, 11, "upper").hex()
    # The bound to 8 decimals, from the test's own 80-step exact bisection (both tails).
    assert abs(lower - 0.06021773) < 5e-9
    assert abs(upper - 0.60974256) < 5e-9
    # The defining property, exactly, on either side of the stored value (final width 2^-50).
    e = Fraction(1, 2**50)
    fl, fu = Fraction(lower), Fraction(upper)
    assert upper_tail(3, 11, fl - e) < ALPHA_HALF <= upper_tail(3, 11, fl + e)
    assert lower_tail(3, 11, fu - e) > ALPHA_HALF >= lower_tail(3, 11, fu + e)


@pytest.mark.parametrize(("x", "n"), [(1, 2), (3, 11), (97, 193), (1, 250), (249, 250)])
def test_a_stored_bound_is_the_dyadic_midpoint_with_denominator_2_to_the_51(x, n) -> None:
    for bound, side in zip(rates.clopper_pearson(x, n), ("lower", "upper"), strict=True):
        assert (Fraction(bound) * 2**51).denominator == 1
        assert bound.hex() == stored_value(x, n, side).hex()


@pytest.mark.parametrize(("x", "n"), [(1, 2), (3, 11), (5, 7), (0, 4), (4, 4)])
def test_the_bounds_mirror_exactly(x, n) -> None:
    """By the binomial symmetry X -> n - X, p -> 1 - p, the two bisections are mirror images, and
    1 - m is exact for a dyadic m with denominator 2**51."""
    lower, _ = rates.clopper_pearson(x, n)
    _, upper = rates.clopper_pearson(n - x, n)
    assert upper.hex() == (1 - lower).hex()


@pytest.mark.parametrize(("x", "n"), [(1, 2), (3, 11), (0, 9), (9, 9), (50, 193)])
def test_the_interval_contains_the_point_estimate(x, n) -> None:
    lower, upper = rates.clopper_pearson(x, n)
    assert 0.0 <= lower <= x / n <= upper <= 1.0
    assert lower < upper


def test_clopper_pearson_refuses_denominator_zero() -> None:
    with pytest.raises(ValueError):
        rates.clopper_pearson(0, 0)


def test_the_interval_is_labelled_descriptive_only() -> None:
    assert rates.CI_LABEL == (
        "exact Clopper–Pearson 95%, descriptive only; no hypothesis test, no decision rule"
    )
    assert rates.BISECTION_STEPS == 50
    assert rates.ALPHA_HALF == Fraction(1, 40)
