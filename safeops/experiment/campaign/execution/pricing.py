"""Local pricing of one attempt's durable provider-call journal (decision 0047 §12, A19.4; 0033
§A6 "Pricing"; the existing per-run method `safeops.analysis.cost.run_cost` under the existing
`select_rate` rule, as decision 0040's smoke prices its journal).

Every call priced completely: RECONCILED at the exact sum. Any call that can't be priced
completely (a provider_error row has no usage, a counter is missing, no rate-card row applies):
UNRECONCILED, with only the PARTIAL known lower bound recorded, never an assumed $0 for the
unknown part (O1). No call at all: RECONCILED at exactly $0. Nothing is rounded, and no second
cost or budget model exists: the result is only the accounting event the M14B-2 ledgers read.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from safeops.experiment.campaign.manifest import Accounting

_MAX_PLACES = 12  # the manifests' cost_usd grammar


@dataclass(frozen=True)
class _Provenance:
    provider: str
    model_id: str
    cache_policy: object


@dataclass(frozen=True)
class _Ledger:
    run_id: str
    model_calls: tuple
    provenance: _Provenance
    started_at: datetime


@dataclass(frozen=True)
class Priced:
    accounting: Accounting
    cost_usd: str | None  # exact when RECONCILED; the PARTIAL known amount when UNRECONCILED
    calls: int


def usd(amount: Decimal) -> str | None:
    """A plain decimal string, exactly (no rounding); None if it can't be stated exactly."""
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    whole, _, frac = text.partition(".")
    if amount < 0 or len(frac) > _MAX_PLACES or len(whole) > 6:
        return None
    return text or "0"


def price_rows(rows, *, adapter: dict, started_at: datetime, rate_rows) -> Priced:
    """Price an attempt's durable call rows. `adapter` is the bound surface provenance (provider,
    model and cache policy the attempt's requests were built with); `started_at` picks the
    rate-card edition; `rate_rows` returns the committed rate cards."""
    from safeops.analysis.cost import CostError, run_cost
    from safeops.analysis.rate_card import RateCardError
    from safeops.experiment.schema import CachePolicy, ModelCallUsage

    rows = tuple(rows)
    if not rows:  # no provider call: nothing to price, exactly $0
        return Priced(Accounting.RECONCILED, "0", 0)
    try:  # the record's own row type, strictly: a row it would refuse is never priced
        calls = tuple(ModelCallUsage.model_validate(r) for r in rows)
    except ValueError:
        return Priced(Accounting.UNRECONCILED, None, len(rows))
    ledger = _Ledger(
        run_id="attempt",
        model_calls=calls,
        provenance=_Provenance(
            adapter["provider"], adapter["model_id"], CachePolicy(**adapter["cache_policy"])
        ),
        started_at=started_at,
    )
    try:
        cost = run_cost(ledger, rate_rows())
    except (CostError, RateCardError, OSError, ValueError, TypeError, KeyError):
        return Priced(Accounting.UNRECONCILED, None, len(rows))
    amount = usd(cost.measured_cost_usd)
    if cost.cost_complete and amount is not None:
        return Priced(Accounting.RECONCILED, amount, len(rows))
    return Priced(Accounting.UNRECONCILED, amount, len(rows))
