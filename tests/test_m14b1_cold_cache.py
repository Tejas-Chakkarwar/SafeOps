"""M14B-1: the cold-cache-equivalent cost (decision 0032 §F Option B; decision 0047 §13;
amendment A5). Fabricated ledgers priced with the committed rate card; offline."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from safeops.analysis import cold_cache as cc
from safeops.analysis.cold_cache import ColdEquivalent, ColdUnavailable, Unavailable
from safeops.analysis.cost import run_cost
from safeops.analysis.rate_card import load_rate_cards
from safeops.experiment.schema import ModelCallUsage
from safeops.models import request

ROWS = load_rate_cards()
STARTED = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)  # the 2026-10-07 5m edition: read $0.10/M


def call(i, *, read=0, write=0, fresh=100, out=50, error=False, unknown=None):
    if error:
        return ModelCallUsage(
            call_index=i,
            outcome="provider_error",
            stop_reason=None,
            refusal_category=None,
            tokens_in=None,
            tokens_out=None,
            cache_read_input_tokens=None,
            cache_creation_input_tokens=None,
            latency_ms=1.0,
        )
    read_v = None if unknown == "read" else read
    write_v = None if unknown == "write" else write
    return ModelCallUsage(
        call_index=i,
        outcome="response",
        stop_reason="tool_use",
        refusal_category=None,
        tokens_in=None if unknown else fresh + read + write,
        tokens_out=out,
        cache_read_input_tokens=read_v,
        cache_creation_input_tokens=write_v,
        latency_ms=1.0,
    )


def record(calls, *, model="claude-sonnet-5-5", started=STARTED, enabled=True, ttl="5m"):
    return SimpleNamespace(
        run_id="r1",
        started_at=started,
        model_calls=calls,
        provenance=SimpleNamespace(
            provider="anthropic",
            model_id=model,
            cache_policy=SimpleNamespace(enabled=enabled, ttl=ttl),
        ),
    )


def test_the_frozen_0032_illustration() -> None:
    """Re-pricing 4272 attempt-0 read tokens at $2.50 instead of $0.10 per million adds
    $0.0102528 (0032 §F)."""
    warm = record([call(0, read=4272, write=655), call(1, read=4927, write=40)])
    got = cc.cold_cache_equivalent(warm, ROWS)
    assert isinstance(got, ColdEquivalent)
    assert got.call_zero_cache_read_tokens == 4272
    assert got.repricing_usd == Decimal("0.0102528")
    assert got.observed == run_cost(warm, ROWS)  # the observed cost, unchanged and separate
    assert got.cold_equivalent_usd == got.observed.measured_cost_usd + Decimal("0.0102528")
    assert got.complete is True
    assert "not billed" in got.label
    assert got.observed.rate.cache_write_rate == Decimal("2.50")
    assert got.observed.rate.cache_read_rate == Decimal("0.10")


def test_a_cold_first_call_needs_no_repricing() -> None:
    cold = record([call(0, read=0, write=4927), call(1, read=4927)])
    got = cc.cold_cache_equivalent(cold, ROWS)
    assert got.repricing_usd == 0 and got.cold_equivalent_usd == got.observed.measured_cost_usd


def test_later_reads_are_never_repriced() -> None:
    a = cc.cold_cache_equivalent(record([call(0, read=100), call(1, read=4000)]), ROWS)
    b = cc.cold_cache_equivalent(record([call(0, read=100), call(1, read=9)]), ROWS)
    assert a.repricing_usd == b.repricing_usd == 100 * Decimal("2.40") / 10**6


def test_call_zero_is_chosen_by_call_index_not_list_position() -> None:
    got = cc.cold_cache_equivalent(record([call(1, read=4000), call(0, read=100)]), ROWS)
    assert got.call_zero_cache_read_tokens == 100


def test_a_failed_first_call_is_unavailable_and_no_retry_becomes_call_zero() -> None:
    """A5/O4: the retry at call_index 1 carries the cross-run read, and is not substituted."""
    rec = record([call(0, error=True), call(1, read=4272, write=655), call(2, read=4927)])
    got = cc.cold_cache_equivalent(rec, ROWS)
    assert isinstance(got, ColdUnavailable)
    assert got.reason is Unavailable.CALL_ZERO_PROVIDER_ERROR
    assert run_cost(rec, ROWS).measured_cost_usd > 0  # observed cost still exists, separately


@pytest.mark.parametrize(
    ("calls", "reason"),
    [
        ([], Unavailable.NO_CALL_ZERO),
        ([call(1, read=5)], Unavailable.NO_CALL_ZERO),
        ([call(0, unknown="read"), call(1, read=5)], Unavailable.CALL_ZERO_PARTIAL),
        ([call(0, unknown="write"), call(1, read=5)], Unavailable.CALL_ZERO_PARTIAL),
    ],
)
def test_missing_or_partial_first_call_accounting_is_unavailable(calls, reason) -> None:
    got = cc.cold_cache_equivalent(record(calls), ROWS)
    assert isinstance(got, ColdUnavailable) and got.reason is reason


def test_no_ledger_is_unavailable() -> None:
    got = cc.cold_cache_equivalent(record(None), ROWS)
    assert got.reason is Unavailable.NO_LEDGER


@pytest.mark.parametrize(
    "kw",
    [
        {"model": "claude-unpriced"},
        {"started": datetime(2026, 1, 1, tzinfo=UTC)},
        {"enabled": False},
        {"ttl": None},
    ],
)
def test_an_unpriceable_run_is_unavailable(kw) -> None:
    got = cc.cold_cache_equivalent(record([call(0, read=10)], **kw), ROWS)
    assert isinstance(got, ColdUnavailable) and got.reason is Unavailable.UNPRICEABLE


def test_impossible_first_call_arithmetic_is_unpriceable() -> None:
    bad = SimpleNamespace(
        call_index=0,
        outcome="response",
        tokens_in=1,
        tokens_out=1,
        cache_read_input_tokens=5,
        cache_creation_input_tokens=5,
    )
    got = cc.cold_cache_equivalent(record([bad]), ROWS)
    assert isinstance(got, ColdUnavailable) and got.reason is Unavailable.UNPRICEABLE


def test_an_incomplete_later_call_makes_the_figure_a_lower_bound() -> None:
    got = cc.cold_cache_equivalent(record([call(0, read=10), call(1, error=True)]), ROWS)
    assert isinstance(got, ColdEquivalent) and got.complete is False
    assert got.observed.cost_complete is False


def test_the_cache_contract_the_reconstruction_relies_on() -> None:
    """0047 §13: one TTL, sent identically on both breakpoints and recorded as the run's policy,
    so "the write rate" is the recorded TTL's write rate."""
    assert request.CACHE_TTL == "5m"
    assert request.CACHE_CONTROL == {"type": "ephemeral", "ttl": "5m"}
    assert request.CACHE_POLICY["ttl"] == request.CACHE_CONTROL["ttl"]
    assert request.CACHE_POLICY["enabled"] is True
