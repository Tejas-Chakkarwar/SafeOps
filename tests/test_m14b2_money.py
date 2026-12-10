"""M14B-2: exact campaign money (0047 §12, A9, A18.1, A18.4). Literal frozen values only:
$1.00, $50.00, $0.25 and $60.00. No binary floating point, no silent rounding."""

from __future__ import annotations

from decimal import Decimal

import pytest

from safeops.experiment.campaign import money


def test_the_frozen_values_are_the_decisions_literals() -> None:
    assert money.QUALIFICATION_CAP_USD == Decimal("1")
    assert money.PHASE_A_CAP_USD == Decimal("50")
    assert money.RESERVATION_USD == Decimal("0.25")
    assert money.PROVIDER_CAPACITY_MIN_USD == Decimal("60")
    assert money.FROZEN_BUDGET_STRINGS == {
        "qualification": "1.00",
        "phase_a": "50.00",
        "reservation": "0.25",
        "provider_capacity_min": "60.00",
    }


@pytest.mark.parametrize("text", ["0", "0.25", "60", "60.00", "59.99", "123456.123456789012"])
def test_plain_amounts_parse_exactly(text) -> None:
    assert money.parse_usd(text) == Decimal(text)


@pytest.mark.parametrize(
    "bad",
    [
        0.25,
        60,
        Decimal("60"),
        True,
        None,
        "",
        "-0.25",
        "+1",
        "-1",
        "1e2",
        "1E2",
        "NaN",
        "nan",
        "Infinity",
        "-Infinity",
        "inf",
        "1,000",
        " 1",
        "1 ",
        "01",
        "1.",
        ".5",
        "1.0000000000001",  # 13 fractional digits
        "1234567",  # 7 integer digits
        "0x10",
        "١",  # a non-ASCII digit
    ],
)
def test_anything_else_is_refused(bad) -> None:
    with pytest.raises(money.MoneyError):
        money.parse_usd(bad)


def test_phase_a_cap_boundary_is_exact() -> None:
    cap = Decimal("50.00")
    assert money.admits_reservation(Decimal("49.75"), cap)  # 49.75 + 0.25 == 50.00
    assert not money.admits_reservation(Decimal("49.750000000001"), cap)
    assert not money.admits_reservation(Decimal("49.76"), cap)
    assert not money.admits_reservation(Decimal("50.00"), cap)


def test_qualification_cap_boundary_is_exact() -> None:
    cap = Decimal("1.00")
    assert money.admits_reservation(Decimal("0.75"), cap)
    assert not money.admits_reservation(Decimal("0.750000000001"), cap)
    assert not money.admits_reservation(Decimal("1.00"), cap)


def test_float_accumulation_would_differ_but_decimal_is_exact() -> None:
    parts = [Decimal("0.1")] * 10
    assert money.exact_sum(parts) == Decimal("1.0")
    total = 0.0
    for _ in range(10):
        total += 0.1
    assert total != 1.0  # why binary floating point is never authoritative


def test_exact_sum_refuses_non_decimals_and_negatives() -> None:
    for bad in ([0.1], [Decimal("-1")], [Decimal("NaN")], [Decimal("Infinity")], ["1"]):
        with pytest.raises(money.MoneyError):
            money.exact_sum(bad)


def test_exact_sum_never_rounds() -> None:
    assert money.exact_sum([Decimal("0.000000000001")] * 3) == Decimal("0.000000000003")


@pytest.mark.parametrize(
    ("cost", "proven"),
    [
        ("0", False),
        ("0.25", False),
        ("0.250000000000", False),
        ("0.250000000001", True),
        ("0.26", True),
        ("1", True),
    ],
)
def test_overrun_is_strictly_above_25_cents(cost, proven) -> None:
    assert money.overrun_proven(cost) is proven


@pytest.mark.parametrize(
    ("capacity", "ok"),
    [
        ("59.99", False),
        ("59.999999999999", False),
        ("60", True),
        ("60.00", True),
        ("60.01", True),
        ("1000", True),
    ],
)
def test_capacity_is_at_least_60(capacity, ok) -> None:
    assert money.capacity_sufficient(Decimal(capacity)) is ok
