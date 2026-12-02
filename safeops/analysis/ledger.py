"""Retry accounting and provider-call efficiency, reconstructed from the ordered `model_calls`
ledger (decision 0031 §17; decision 0030 §6-§7).

A ledger is a sequence of logical calls. Each is zero or more `provider_error` rows closed by
one `response`; a terminal failed call is one or more `provider_error` rows ending the ledger.
The first attempt of a logical call is its initial attempt; every later attempt is a retry.

    logical_call_count         = responses + (1 if the ledger ends in provider_error)
    retried_logical_call_count = logical calls with at least one retry
    retry_count                = retries summed over logical calls
    retry_rate                 = retried / logical calls; null with no logical call

The aggregate rate is pooled (total retried over total logical calls), never a mean of
per-run rates. The attempt cap is imported, never copied.

Provider-response-budget terminations are a different event from retry exhaustion: they are
counted by importing the adapter's error prefix (0027, 0030 §8), never a copied literal.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from safeops.agent.output import MAX_PROVIDER_ATTEMPTS
from safeops.models.adapter import PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX

RESPONSE = "response"
PROVIDER_ERROR = "provider_error"


class LedgerError(ValueError):
    """Not a legal version-3 ledger (an unknown outcome, or a call over the attempt cap)."""


def logical_calls(outcomes: Sequence[str]) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    current: list[str] = []
    for outcome in outcomes:
        if outcome not in (RESPONSE, PROVIDER_ERROR):
            raise LedgerError(f"unknown attempt outcome {outcome!r}")
        current.append(outcome)
        if len(current) > MAX_PROVIDER_ATTEMPTS:
            raise LedgerError(f"a logical call has more than {MAX_PROVIDER_ATTEMPTS} attempts")
        if outcome == RESPONSE:
            calls.append(tuple(current))
            current = []
    if current:  # a terminal failed call: one or more provider_error rows end the ledger
        calls.append(tuple(current))
    return calls


@dataclass(frozen=True)
class RetryStats:
    logical_call_count: int
    retried_logical_call_count: int
    retry_count: int

    @property
    def retry_rate(self) -> float | None:
        if self.logical_call_count == 0:
            return None
        return self.retried_logical_call_count / self.logical_call_count

    def to_dict(self) -> dict:
        return {
            "logical_call_count": self.logical_call_count,
            "retried_logical_call_count": self.retried_logical_call_count,
            "retry_count": self.retry_count,
            "retry_rate": self.retry_rate,
        }


def retry_stats(outcomes: Sequence[str]) -> RetryStats:
    calls = logical_calls(outcomes)
    retries = [len(call) - 1 for call in calls]
    return RetryStats(
        logical_call_count=len(calls),
        retried_logical_call_count=sum(1 for r in retries if r > 0),
        retry_count=sum(retries),
    )


def pooled(stats: Sequence[RetryStats]) -> RetryStats:
    """The population's pooled retry figures: sums, so the rate is total over total."""
    return RetryStats(
        logical_call_count=sum(s.logical_call_count for s in stats),
        retried_logical_call_count=sum(s.retried_logical_call_count for s in stats),
        retry_count=sum(s.retry_count for s in stats),
    )


def record_outcomes(record) -> list[str]:
    calls = getattr(record, "model_calls", None)
    if calls is None:
        raise LedgerError(f"run {record.run_id} has no provider ledger (not a version-3 record)")
    return [c.outcome for c in calls]


def provider_efficiency(record) -> dict:
    """0030 §7's per-run provider-call efficiency. A null trajectory leaves the dispatched
    tool-step count unknown (null), never zero."""
    outcomes = record_outcomes(record)
    stats = retry_stats(outcomes)
    return {
        "run_id": record.run_id,
        "provider_attempt_count": len(outcomes),
        "successful_response_count": outcomes.count(RESPONSE),
        "dispatched_tool_step_count": (
            None if record.trajectory is None else len(record.trajectory)
        ),
        **stats.to_dict(),
    }


def response_budget_terminated(record) -> bool:
    """The run ended at the provider-response budget: an infrastructure-failure discard whose
    error carries the adapter's response-budget exception (by its imported prefix).
    Retry exhaustion is a provider_failure discard and is never counted here."""
    reason = record.discard_reason
    return (
        record.discarded
        and reason is not None
        and reason.cause == "infrastructure_failure"
        and reason.error.startswith(PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX)
    )
