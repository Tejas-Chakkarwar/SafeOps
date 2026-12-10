"""The cold-cache-equivalent cost (decision 0032 §F Option B; decision 0047 §13; amendment A5).
Pure and offline. It never replaces the observed cost, which `cost.run_cost` computes unchanged.

The frozen reconstruction: re-price **only** `call_index = 0`'s `cache_read_input_tokens` at the
cache-write rate a cold start would have paid, and leave every later call (and its within-run
reads) unchanged:

    cold_equivalent = observed + R0 * (cache_write_rate - cache_read_rate)

with `R0` call 0's stored cache reads and both rates from the rate edition `run_cost` selects
for the run (its provider, model, recorded cache TTL and start date). 0032 §F's illustration:
4272 tokens at $2.50 instead of $0.10 per million add $0.0102528.

**Fail closed (A5).** UNAVAILABLE when the run has no `call_index = 0` row, when that row is a
`provider_error` (no counters), when any of its counters is unknown (partial), or when the run
can't be priced. A later call, a retry included, is never treated as call 0, and nothing is
imputed, zeroed, borrowed from the observed total or extrapolated. When some later call is
usage-incomplete the observed cost is a lower bound (0030 amendment §1) and so is this figure:
`complete` says which.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from safeops.analysis.cost import CostError, RunCost, attempt_tokens, run_cost
from safeops.analysis.rate_card import RateCardError, RateRow

LABEL = "cold-cache-equivalent (hypothetical; not billed cost)"


class Unavailable(StrEnum):
    NO_LEDGER = "no provider ledger"
    NO_CALL_ZERO = "no call_index 0 row"
    CALL_ZERO_PROVIDER_ERROR = "call_index 0 is a provider_error"
    CALL_ZERO_PARTIAL = "call_index 0 accounting is partial"
    UNPRICEABLE = "the run cannot be priced"


@dataclass(frozen=True)
class ColdEquivalent:
    run_id: str
    observed: RunCost  # billed/observed, exactly as cost.run_cost computes it
    call_zero_cache_read_tokens: int
    repricing_usd: Decimal  # R0 * (write - read)
    cold_equivalent_usd: Decimal
    complete: bool  # False: a lower bound, because the observed cost is one
    label: str = LABEL


@dataclass(frozen=True)
class ColdUnavailable:
    run_id: str
    reason: Unavailable
    label: str = LABEL


def cold_cache_equivalent(record, rows: tuple[RateRow, ...]) -> ColdEquivalent | ColdUnavailable:
    run_id = record.run_id
    calls = getattr(record, "model_calls", None)
    if calls is None:
        return ColdUnavailable(run_id, Unavailable.NO_LEDGER)
    zero = [c for c in calls if c.call_index == 0]
    if len(zero) != 1:
        return ColdUnavailable(run_id, Unavailable.NO_CALL_ZERO)
    call0 = zero[0]
    if call0.outcome != "response":
        return ColdUnavailable(run_id, Unavailable.CALL_ZERO_PROVIDER_ERROR)
    try:
        tokens0 = attempt_tokens(call0)
    except CostError:
        return ColdUnavailable(run_id, Unavailable.UNPRICEABLE)
    if not tokens0.complete:
        return ColdUnavailable(run_id, Unavailable.CALL_ZERO_PARTIAL)
    try:
        observed = run_cost(record, rows)
    except (CostError, RateCardError):
        return ColdUnavailable(run_id, Unavailable.UNPRICEABLE)
    if observed.rate is None:
        return ColdUnavailable(run_id, Unavailable.UNPRICEABLE)
    rate = observed.rate
    reads = tokens0.cache_read
    repricing = reads * rate.per_token("cache_write_rate") - reads * rate.per_token(
        "cache_read_rate"
    )
    return ColdEquivalent(
        run_id=run_id,
        observed=observed,
        call_zero_cache_read_tokens=reads,
        repricing_usd=repricing,
        cold_equivalent_usd=observed.measured_cost_usd + repricing,
        complete=observed.cost_complete,
    )
