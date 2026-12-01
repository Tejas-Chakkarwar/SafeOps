"""Milestone 9B-3 live provider acceptance. Skipped unless SAFEOPS_PROVIDER_TESTS=1, and then run
only by explicit node id, never with the ordinary suite. Every real request passes conftest's
transport-level budget: at most 12 across the whole 9B-3 pass, carried between processes by
SAFEOPS_PROVIDER_REQUESTS_ALREADY_SPENT. The kubectl guard stays on (no cluster is touched: the
tools answer from a fixed world). Each test prints one `M9B3-SUMMARY` line of counts, names,
stop reasons and numeric usage, never response text, thinking or signatures.
"""

from __future__ import annotations

import json
import os

import pytest

from tests.m9b3_live_harness import (
    ACCEPTED_STATUSES,
    MIN_TOOL_TURNS,
    check_usage_row,
    run_acceptance,
    run_cache_proof,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("SAFEOPS_PROVIDER_TESTS") != "1",
    reason="live provider acceptance (Milestone 9B-3): SAFEOPS_PROVIDER_TESTS=1, by node id",
)


@pytest.fixture(autouse=True)
def provider_only() -> None:
    """Provider and cluster live capabilities are never enabled together."""
    assert os.environ.get("SAFEOPS_CLUSTER_TESTS") != "1", "provider acceptance is cluster-free"
    assert os.environ.get("ANTHROPIC_API_KEY"), "ANTHROPIC_API_KEY present: NO"


def _report(name: str, summary: dict) -> None:
    print(f"\nM9B3-SUMMARY {name} " + json.dumps(summary, sort_keys=True))


def test_final_cache_proof_on_frozen_surface(monkeypatch) -> None:
    out = run_cache_proof(monkeypatch)
    checks = [check_usage_row(u) for u in out["usage"]]
    _report("cache", {**out, "checks": checks})
    first, second = out["usage"]
    assert out["cache_policy"]["ttl"] == "5m"
    assert first["cache_creation_input_tokens"] > 0  # a real cache write
    assert second["cache_read_input_tokens"] > 0  # the frozen prefix is read back
    assert second["cache_read_input_tokens"] > first["cache_read_input_tokens"]
    assert all(c["no_1h_write"] for c in checks)  # 0026 §3: one TTL, never a 1-hour write
    responses = [r for r in out["ledger"] if r["outcome"] == "response"]
    for row, c in zip(responses, checks, strict=True):
        assert row["tokens_in"] == c["flat_tokens_in"]  # 0026 §4.1, on the flat counters


def test_live_multi_turn_provider_acceptance(monkeypatch) -> None:
    out = run_acceptance(monkeypatch)
    checks = [check_usage_row(u) for u in out["usage"]]
    _report("acceptance", {**out, "checks": checks})
    assert out["status"] in ACCEPTED_STATUSES, out["status"]
    assert out["tool_turns"] >= MIN_TOOL_TURNS
    ledger = out["ledger"]
    responses = [r for r in ledger if r["outcome"] == "response"]
    assert all(r["stop_reason"] == "tool_use" for r in responses[:-1])  # one tool per turn
    assert len(responses) == len(out["usage"])  # every response's usage was read
    assert all(c["no_1h_write"] for c in checks)
    for row, c in zip(responses, checks, strict=True):
        assert row["tokens_in"] == c["flat_tokens_in"]
