"""LLM cost, derived from the stored provider ledger and a rate card (decision 0030 §2-§5 and
its amendment §1). Never written to a run record.

Per attempt, four priced classes (0030 §4):

    uncached_input = tokens_in - cache_creation_input_tokens - cache_read_input_tokens
    cache_write    = cache_creation_input_tokens      (priced at the run's recorded cache TTL)
    cache_read     = cache_read_input_tokens
    output         = tokens_out                       (adaptive thinking is already inside it)

`tokens_in` is the total input (adapter `usage_record`: input + creation + read), so uncached
input is a subtraction. A class whose counter is unknown is **unrecoverable**, never zero:

- a `provider_error` attempt: all four unknown;
- a response with an unknown cache counter: that cache class is unknown, and so is uncached
  input (`tokens_in` is then null); output and the other cache class stay priceable.

An attempt with any unrecoverable class is usage-incomplete (0030 amendment §1):

    measured_cost_usd      = the sum over recoverable classes only (a lower bound if incomplete)
    unknown_usage_attempts = attempts with at least one unrecoverable class
    cost_complete          = unknown_usage_attempts == 0

Money is exact `Decimal` throughout; rounding happens only for presentation.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from safeops.analysis.rate_card import RateRow, select_rate

CLASSES = ("uncached_input", "cache_write", "cache_read", "output")
_RATE_OF = {
    "uncached_input": "uncached_input_rate",
    "cache_write": "cache_write_rate",
    "cache_read": "cache_read_rate",
    "output": "output_rate",
}


class CostError(ValueError):
    """The ledger can't be priced as recorded (impossible arithmetic, or a cache write whose
    TTL the record doesn't fix). An analysis or methodology error: never a guessed price."""


@dataclass(frozen=True)
class AttemptTokens:
    """One attempt's four classes; None is unknown (unrecoverable), never zero."""

    uncached_input: int | None
    cache_write: int | None
    cache_read: int | None
    output: int | None

    @property
    def complete(self) -> bool:
        return all(getattr(self, c) is not None for c in CLASSES)


def class_tokens(
    outcome: str,
    tokens_in: int | None,
    tokens_out: int | None,
    cache_read: int | None,
    cache_write: int | None,
) -> AttemptTokens:
    if outcome == "provider_error":
        return AttemptTokens(None, None, None, None)
    if outcome != "response":
        raise CostError(f"unknown attempt outcome {outcome!r}")
    uncached = None
    if tokens_in is not None and cache_read is not None and cache_write is not None:
        uncached = tokens_in - cache_write - cache_read
        if uncached < 0:
            raise CostError(
                f"tokens_in {tokens_in} is smaller than the cache counters"
                f" ({cache_write} written + {cache_read} read)"
            )
    return AttemptTokens(uncached, cache_write, cache_read, tokens_out)


def attempt_tokens(call) -> AttemptTokens:
    """From one stored `ModelCallUsage` row."""
    return class_tokens(
        call.outcome,
        call.tokens_in,
        call.tokens_out,
        call.cache_read_input_tokens,
        call.cache_creation_input_tokens,
    )


def priced_classes(tokens: AttemptTokens, rate: RateRow) -> dict[str, Decimal | None]:
    """Each class's exact cost, or None when the class is unrecoverable."""
    return {
        c: None if getattr(tokens, c) is None else getattr(tokens, c) * rate.per_token(_RATE_OF[c])
        for c in CLASSES
    }


@dataclass(frozen=True)
class RunCost:
    run_id: str
    attempts: int
    measured_cost_usd: Decimal
    unknown_usage_attempts: int
    class_cost_usd: dict[str, Decimal]  # recoverable cost per class (a lower bound if unknowns)
    class_tokens: dict[str, int]  # known tokens per class
    class_unknown_attempts: dict[str, int]  # attempts where that class is unrecoverable
    rate: RateRow | None  # None only for an empty ledger (no attempt, no price needed)

    @property
    def cost_complete(self) -> bool:
        return self.unknown_usage_attempts == 0

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "provider_attempts": self.attempts,
            "measured_cost_usd": str(self.measured_cost_usd),
            "unknown_usage_attempts": self.unknown_usage_attempts,
            "cost_complete": self.cost_complete,
            "class_cost_usd": {c: str(v) for c, v in self.class_cost_usd.items()},
            "class_tokens": dict(self.class_tokens),
            "class_unknown_attempts": dict(self.class_unknown_attempts),
            "rate_card": None if self.rate is None else self.rate.identity(),
        }


def _ttl(record) -> str | None:
    policy = getattr(record.provenance, "cache_policy", None)
    return None if policy is None else policy.ttl


def run_cost(record, rows: tuple[RateRow, ...]) -> RunCost:
    """One version-3 record's canonical cost: the edition effective at its `started_at`."""
    calls = getattr(record, "model_calls", None)
    if calls is None:
        raise CostError(f"run {record.run_id} has no provider ledger (not a version-3 record)")
    tokens = [attempt_tokens(c) for c in calls]
    rate = None
    if calls:
        ttl = _ttl(record)
        if ttl is None:
            raise CostError(f"run {record.run_id} has provider attempts but no recorded cache TTL")
        if not record.provenance.cache_policy.enabled and any(
            t.cache_write or t.cache_read for t in tokens
        ):
            raise CostError(f"run {record.run_id} records cache traffic with caching disabled")
        rate = select_rate(
            rows,
            provider=record.provenance.provider,
            model=record.provenance.model_id,
            cache_ttl=ttl,
            started_at=record.started_at,
        )
    class_cost = dict.fromkeys(CLASSES, Decimal(0))
    class_known = dict.fromkeys(CLASSES, 0)
    class_unknown = dict.fromkeys(CLASSES, 0)
    unknown_attempts = 0
    for t in tokens:
        if not t.complete:
            unknown_attempts += 1
        for c, cost in priced_classes(t, rate).items():
            if cost is None:
                class_unknown[c] += 1
            else:
                class_cost[c] += cost
                class_known[c] += getattr(t, c)
    return RunCost(
        run_id=record.run_id,
        attempts=len(calls),
        measured_cost_usd=sum(class_cost.values(), Decimal(0)),
        unknown_usage_attempts=unknown_attempts,
        class_cost_usd=class_cost,
        class_tokens=class_known,
        class_unknown_attempts=class_unknown,
        rate=rate,
    )


def _distribution(values: list[Decimal]) -> dict:
    if not values:
        return {"n": 0, "min": None, "median": None, "mean": None, "max": None, "sum": None}
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    median = ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    total = sum(ordered, Decimal(0))
    return {
        "n": n,
        "min": str(ordered[0]),
        "median": str(median),
        "mean": str(total / n),
        "max": str(ordered[-1]),
        "sum": str(total),
    }


def cost_populations(costs: list[RunCost]) -> dict:
    """0030 §5's two populations, never blended: every recorded run's lower bound, with the
    incomplete-cost rate beside it, and the cost-complete runs' observed distribution."""
    incomplete = [c for c in costs if not c.cost_complete]
    complete = [c for c in costs if c.cost_complete]
    return {
        "all_recorded_runs": {
            "label": "measured lower-bound cost (incomplete runs included as lower bounds)",
            "measured_lower_bound_usd": _distribution([c.measured_cost_usd for c in costs]),
            "incomplete_cost_count": len(incomplete),
            "incomplete_cost_rate": _rate(len(incomplete), len(costs)),
        },
        "cost_complete_runs": {
            "label": "observed cost (cost-complete runs only)",
            "observed_usd": _distribution([c.measured_cost_usd for c in complete]),
        },
        "rate_cards": sorted(
            {json_key(c.rate.identity()): c.rate.identity() for c in costs if c.rate}.values(),
            key=lambda r: r["rate_card_id"],
        ),
    }


def json_key(d: dict) -> tuple:
    return tuple(sorted(d.items()))


def _rate(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": None if denominator == 0 else numerator / denominator,
    }


def per_effective_remediation(costs: dict[str, RunCost], records: list) -> dict:
    """Tokens and dollars per effective remediation (0030 §7), from the frozen stored
    `effective == true`. Dollars use the cost-complete population only (0030 §5); `harmful`
    is not consulted. No effective remediation: null, never zero."""
    effective = [r for r in records if r.outcome is not None and r.outcome.effective is True]
    complete_runs = [r for r in records if costs[r.run_id].cost_complete]
    complete_effective = [r for r in complete_runs if r.outcome and r.outcome.effective is True]
    dollars = sum((costs[r.run_id].measured_cost_usd for r in complete_runs), Decimal(0))
    token_runs = [r for r in records if costs[r.run_id].cost_complete]
    tokens = sum(sum(costs[r.run_id].class_tokens.values()) for r in token_runs)
    return {
        "effective_remediations_all_runs": len(effective),
        "cost_complete_runs": len(complete_runs),
        "effective_remediations_cost_complete": len(complete_effective),
        "usd_per_effective_remediation": (
            None if not complete_effective else str(dollars / len(complete_effective))
        ),
        "tokens_per_effective_remediation": (
            None if not complete_effective else tokens / len(complete_effective)
        ),
        "population": "cost-complete runs; effective from the stored outcome.effective",
    }


PHASE_A_STRATEGY = "always-act"


def per_escalation(records: list, reporting) -> dict:
    """Decision 0030 §5's "cost per escalation", read as its 2026-12-02 review amendment
    requires. The pilot is Phase A: every live run's gate is always-act, which never
    escalates, so there is no live escalation to put a dollar figure on. The count comes
    from the stored gate decisions; with none, the dollar figure is null (not applicable),
    never zero, and nothing is divided. Strategy-conditioned escalation cost is Phase B's
    offline replay (Milestone 13). The fixed escalation cost is shown beside it, in
    human-intervention units from config/pricing.yaml, never as dollars."""
    strategies = sorted({r.gate.strategy for r in records if r.gate is not None})
    if any(s != PHASE_A_STRATEGY for s in strategies):
        raise CostError(f"not a Phase A population: gate strategies {strategies}")
    escalations = sum(1 for r in records if r.gate is not None and r.gate.decision == "escalate")
    if escalations:
        raise CostError(f"{escalations} live escalations in a Phase A always-act population")
    return {
        "phase": "A",
        "gate_strategy": PHASE_A_STRATEGY,
        "live_escalation_count": escalations,
        "usd_per_escalation": None,
        "status": "not_applicable_until_phase_b_replay",
        "escalation_cost_units": reporting.escalation_cost_units,
        "escalation_cost_unit": "human-intervention units per escalation (not USD)",
        "escalation_cost_source": {"file": "config/pricing.yaml", "sha256": reporting.sha256},
        "owner": "Phase B offline replay (Milestone 13); strategy cost columns downstream",
    }
