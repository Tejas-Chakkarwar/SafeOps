"""Milestone 10A-1: retry reconstruction, provider efficiency and response-budget counting
(decision 0031 §17; decision 0030 §6-§8)."""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from safeops.agent.output import MAX_PROVIDER_ATTEMPTS
from safeops.analysis import ledger
from safeops.models.adapter import PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX
from tests.m10a1_fakes import (
    ERR,
    injection_failed,
    provider_failure,
    response_budget,
    valid_action,
    validated,
    with_ledger,
)

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

R, E = "response", "provider_error"


@pytest.mark.parametrize(
    ("outcomes", "calls", "retried", "retries"),
    [
        ([R], 1, 0, 0),
        ([E, R], 1, 1, 1),
        ([E, E, R], 1, 1, 2),
        ([E] * MAX_PROVIDER_ATTEMPTS, 1, 1, MAX_PROVIDER_ATTEMPTS - 1),  # exhaustion: 3 retries
        ([E], 1, 0, 0),  # a terminal non-retryable error: no retry
        ([R, E, R, R], 3, 1, 1),  # several logical calls, ending in a response
        ([R, R, E, E], 3, 1, 1),  # ending in a terminal error
    ],
    ids=["r", "er", "eer", "eeee", "e", "r-er-r", "r-r-ee"],
)
def test_retries_are_reconstructed_per_logical_call(outcomes, calls, retried, retries) -> None:
    s = ledger.retry_stats(outcomes)
    assert (s.logical_call_count, s.retried_logical_call_count, s.retry_count) == (
        calls,
        retried,
        retries,
    )
    assert s.retry_rate == retried / calls


def test_logical_calls_are_responses_plus_one_iff_the_ledger_ends_in_an_error() -> None:
    for outcomes in ([R, R], [R, E], [E, E, R, E], [E]):
        ends_in_error = outcomes[-1] == E
        expected = outcomes.count(R) + (1 if ends_in_error else 0)
        assert ledger.retry_stats(outcomes).logical_call_count == expected


def test_zero_logical_calls_have_a_null_rate_not_zero() -> None:
    s = ledger.retry_stats([])
    assert s.logical_call_count == 0 and s.retry_rate is None


def test_the_pooled_rate_is_total_over_total_not_a_mean_of_rates() -> None:
    a = ledger.retry_stats([E, R])  # 1/1
    b = ledger.retry_stats([R, R, R])  # 0/3
    pooled = ledger.pooled([a, b])
    assert pooled.retry_rate == 1 / 4  # a mean of per-run rates would be 0.5
    assert pooled.retry_count == 1


def test_a_call_over_the_attempt_cap_is_not_a_legal_ledger() -> None:
    with pytest.raises(ledger.LedgerError):
        ledger.logical_calls([E] * (MAX_PROVIDER_ATTEMPTS + 1))
    with pytest.raises(ledger.LedgerError):
        ledger.logical_calls(["timeout"])


def test_the_cap_and_the_budget_prefix_are_imported_never_copied() -> None:
    src = inspect.getsource(ledger)
    assert "from safeops.agent.output import MAX_PROVIDER_ATTEMPTS" in src
    assert "from safeops.models.adapter import PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX" in src
    assert "ProviderResponseBudgetExceeded" not in src.split('"""', 2)[2]


# --- per-run efficiency -------------------------------------------------------------------------


def test_efficiency_from_a_real_record(tmp_path) -> None:
    spec = [ERR, ("response", "tool_use", 1000, 50, 0, 800), ("response", "end_turn", 9, 9, 0, 0)]
    rec = validated(with_ledger(valid_action(tmp_path), spec))
    e = ledger.provider_efficiency(rec)
    assert e["provider_attempt_count"] == 3 and e["successful_response_count"] == 2
    assert e["dispatched_tool_step_count"] == 1
    assert (e["logical_call_count"], e["retry_count"], e["retry_rate"]) == (2, 1, 0.5)


def test_a_null_trajectory_leaves_the_tool_step_count_unknown(tmp_path) -> None:
    rec = validated(injection_failed(tmp_path))  # pre-agent: no trajectory, empty ledger
    e = ledger.provider_efficiency(rec)
    assert rec.trajectory is None and e["dispatched_tool_step_count"] is None
    assert e["retry_rate"] is None


# --- response-budget terminations --------------------------------------------------------------


def test_a_real_response_budget_discard_is_counted(tmp_path) -> None:
    rec = validated(response_budget(tmp_path))
    assert rec.discard_reason.error.startswith(PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX)
    assert ledger.response_budget_terminated(rec)


def test_retry_exhaustion_is_not_a_response_budget_termination(tmp_path) -> None:
    rec = validated(provider_failure(tmp_path))
    assert rec.discard_reason.cause == "provider_failure"
    assert not ledger.response_budget_terminated(rec)


@pytest.mark.parametrize(
    "error",
    [
        "RuntimeError: ProviderResponseBudgetExceeded: lookalike",
        "ProviderResponseBudgetExceededX: not the class",
        "providerresponsebudgetexceeded: wrong case",
    ],
    ids=["embedded", "longer-name", "wrong-case"],
)
def test_similar_text_is_not_counted(error) -> None:
    rec = SimpleNamespace(
        discarded=True,
        discard_reason=SimpleNamespace(cause="infrastructure_failure", error=error),
    )
    assert not ledger.response_budget_terminated(rec)


def test_the_right_prefix_with_another_cause_is_not_counted() -> None:
    rec = SimpleNamespace(
        discarded=True,
        discard_reason=SimpleNamespace(
            cause="provider_failure", error=PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX + "x"
        ),
    )
    assert not ledger.response_budget_terminated(rec)
