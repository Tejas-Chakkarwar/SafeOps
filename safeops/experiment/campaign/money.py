"""Exact campaign money (decision 0047 §12; amendments A9; clarifications A18.1, A18.4).

Every amount is a `decimal.Decimal` parsed from a plain decimal string. Binary floating point is
never an authoritative amount: a float, an exponent, a sign, `NaN` or `Infinity` is refused, and
arithmetic runs in a context that traps any inexact or rounded result instead of rounding it.

The frozen values (§12, A9, A18.1), written out as literals:

| Value | Amount |
|---|---|
| pre-M14 qualification ledger, hard cap over all attempts | $1.00 |
| Phase-A ledger, hard cap (re-attempts included) | $50.00 |
| admission reservation per provider-backed attempt | $0.25 |
| retained dedicated-provider capacity preflight, at least | $60.00 |

Pure: no I/O, no provider, no clock.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Clamped, Context, Decimal, Inexact, InvalidOperation, Rounded

QUALIFICATION_CAP_USD = Decimal("1.00")
PHASE_A_CAP_USD = Decimal("50.00")
RESERVATION_USD = Decimal("0.25")
PROVIDER_CAPACITY_MIN_USD = Decimal("60.00")

# The canonical frozen strings a freeze records (freeze.py); never re-rendered from a Decimal.
FROZEN_BUDGET_STRINGS = {
    "qualification": "1.00",
    "phase_a": "50.00",
    "reservation": "0.25",
    "provider_capacity_min": "60.00",
}

# The same grammar as the manifest's cost_usd: a plain non-negative decimal, at most 6 integer
# and 12 fractional digits, no sign, no exponent, no leading zeros.
_USD = re.compile(r"(?:0|[1-9]\d{0,5})(?:\.\d{1,12})?")

# Enough precision for any sum of manifest amounts; every inexact or rounded result is an error.
_EXACT = Context(prec=60, traps=[Inexact, Rounded, InvalidOperation, Clamped])


class MoneyError(ValueError):
    """Not an exact, plain, non-negative USD amount."""


def parse_usd(value: object) -> Decimal:
    """The exact amount of a plain decimal string. Anything else is refused, never coerced."""
    if type(value) is not str or _USD.fullmatch(value) is None:
        raise MoneyError(f"{value!r} is not a plain non-negative decimal USD string")
    return Decimal(value)


def exact_sum(amounts: Iterable[Decimal]) -> Decimal:
    total = Decimal("0")
    for amount in amounts:
        if type(amount) is not Decimal or not amount.is_finite() or amount < 0:
            raise MoneyError(f"{amount!r} is not an exact non-negative amount")
        total = _EXACT.add(total, amount)
    return total


def admits_reservation(spent: Decimal, cap: Decimal) -> bool:
    """§12's admission gate: reconciled cumulative spend plus the $0.25 reservation is at most
    the cap. Exact; equality admits."""
    return _EXACT.add(spent, RESERVATION_USD) <= cap


def overrun_proven(cost_usd: object) -> bool:
    """A18.4 (Reading R6): retained cost evidence proves an overrun when it is strictly greater
    than the $0.25 reservation. Exactly $0.25 is not an overrun. A PARTIAL amount is a lower
    bound, so it proves an overrun as soon as it exceeds $0.25 (0033 §A6)."""
    return parse_usd(cost_usd) > RESERVATION_USD


def capacity_sufficient(capacity: Decimal) -> bool:
    """A9, A18.1: the retained preflight proves at least $60.00. Exactly $60.00 suffices."""
    return capacity >= PROVIDER_CAPACITY_MIN_USD
