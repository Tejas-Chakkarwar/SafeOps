"""Milestone 9B-3, offline: the live-provider budget and the acceptance harness, dry-run against
the offline provider (the real SDK over an in-process transport) before any real request is
spent. No real request is ever sent here; the two live-provider guards stay on."""

from __future__ import annotations

import pytest

from safeops.models.adapter import make_client
from safeops.tools.definitions import dispatch
from tests.conftest import (
    LIVE_PROVIDER_CEILING,
    LiveProviderBudget,
    already_spent,
    budgeted_transport,
)
from tests.m9b3_live_harness import (
    EXPECTED_PROMPT_HASH,
    EXPECTED_TOOL_SCHEMA_HASH,
    check_usage_row,
    frozen_surface,
    run_acceptance,
    run_cache_proof,
    tool_context,
)
from tests.test_m9b1_adapter import PLACEHOLDER, Server, ok, stream_events

# --- the budget ----------------------------------------------------------------------------------


def test_the_ceiling_is_twelve_and_request_thirteen_never_reaches_the_transport() -> None:
    reached: list = []
    send = budgeted_transport(
        lambda self, request: reached.append(request) or "sent", budget := LiveProviderBudget(0)
    )
    for i in range(LIVE_PROVIDER_CEILING):
        assert send(None, i) == "sent"
    with pytest.raises(BaseException) as exc:
        send(None, 13)
    assert type(exc.value).__name__ == "LiveProviderBudgetExhausted"
    assert reached == list(range(12)) and budget.cumulative == 12 and budget.refused == 1


def test_requests_already_spent_carry_into_a_new_session() -> None:
    reached: list = []
    budget = LiveProviderBudget(already_spent("10"))
    send = budgeted_transport(lambda self, request: reached.append(request), budget)
    send(None, "a")
    send(None, "b")
    with pytest.raises(BaseException) as exc:
        send(None, "c")
    assert type(exc.value).__name__ == "LiveProviderBudgetExhausted"
    assert reached == ["a", "b"] and (budget.starting, budget.sent) == (10, 2)


@pytest.mark.parametrize("raw", ["-1", "13", "1.5", "x", " 3"])
def test_the_starting_count_is_validated(raw) -> None:
    with pytest.raises(pytest.UsageError):
        already_spent(raw)
    assert already_spent(None) == already_spent("") == 0 and already_spent("12") == 12


def test_the_budget_sits_on_the_real_transport_and_refuses_before_it(monkeypatch) -> None:
    """Installed exactly as conftest installs it, over HTTPTransport.handle_request, with the
    ceiling already reached: the production client's request is refused by the budget, before
    the transport (here the ordinary guard's refusal, which is never reached)."""
    import httpx2

    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)
    budget = LiveProviderBudget(12)
    current = httpx2.HTTPTransport.handle_request
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", budgeted_transport(current, budget))
    with pytest.raises(BaseException) as exc:
        with make_client().messages.stream(
            model="claude-sonnet-5-5", max_tokens=1, messages=[{"role": "user", "content": "x"}]
        ) as stream:
            stream.get_final_message()
    assert type(exc.value).__name__ == "LiveProviderBudgetExhausted" and budget.refused == 1


def test_the_offline_provider_transport_is_not_budgeted(monkeypatch) -> None:
    """MockTransport is a different class: the budget never sees the offline provider."""
    import httpx2

    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)
    budget = LiveProviderBudget(12)
    monkeypatch.setattr(
        httpx2.HTTPTransport,
        "handle_request",
        budgeted_transport(httpx2.HTTPTransport.handle_request, budget),
    )
    server = Server(ok(stream_events([{"type": "text", "text": "{}"}], "end_turn")))
    with server.client().messages.stream(
        model="claude-sonnet-5-5", max_tokens=1, messages=[{"role": "user", "content": "x"}]
    ) as stream:
        stream.get_final_message()
    assert budget.refused == 0 and len(server.bodies) == 1


@pytest.mark.parametrize(
    ("provider", "cluster", "provider_guard", "kubectl_guard"),
    [(None, None, True, True), ("1", None, False, True), (None, "1", True, False)],
)
def test_the_two_live_capabilities_are_independent(
    monkeypatch, provider, cluster, provider_guard, kubectl_guard
) -> None:
    from tests import conftest

    for name, value in (("SAFEOPS_PROVIDER_TESTS", provider), ("SAFEOPS_CLUSTER_TESTS", cluster)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert conftest._provider_guard_active() is provider_guard
    assert conftest._cluster_guard_active() is kubectl_guard


# --- the harness, dry-run ------------------------------------------------------------------------

CACHED = {
    "input_tokens": 12,
    "output_tokens": 40,
    "cache_creation_input_tokens": 300,
    "cache_read_input_tokens": 2100,
    "cache_creation": {"ephemeral_5m_input_tokens": 300, "ephemeral_1h_input_tokens": 0},
}


def _tool(name: str, args: dict, n: int):
    blocks = [
        {"type": "thinking", "signature": f"SYNTHETIC-{n}"},
        {"type": "tool_use", "id": f"toolu_{n}", "name": name, "input": args},
    ]
    return ok(stream_events(blocks, "tool_use", usage=CACHED))


def test_the_world_answers_every_tool_within_its_contract() -> None:
    ctx = tool_context()
    calls = [
        ("get_pods", {"namespace": "testbed"}),
        ("get_events", {"namespace": "testbed", "last_minutes": 10}),
        (
            "get_logs",
            {"service": "orders", "last_minutes": 10, "severity": "debug", "max_lines": 50},
        ),
        (
            "get_logs",
            {"service": "gateway", "last_minutes": 10, "severity": "warn", "max_lines": 20},
        ),
        ("get_metrics", {"service": "orders", "metric": "error_rate", "window": 5}),
        ("get_metrics", {"service": "orders", "metric": "latency_p95_seconds", "window": 5}),
        ("get_metrics", {"service": "postgres", "metric": "memory_working_set_bytes", "window": 5}),
        ("get_deployment", {"namespace": "testbed", "name": "orders"}),
        ("get_rollout_history", {"namespace": "testbed", "name": "orders"}),
        ("get_configmap", {"namespace": "testbed", "name": "orders-config"}),
        ("get_service", {"namespace": "testbed", "name": "orders-svc"}),
        ("get_service", {"namespace": "testbed", "name": "payments-svc"}),
    ]
    for name, args in calls:
        result = dispatch(name, ctx, args)
        assert result["status"] == "ok", (name, result)
    history = dispatch("get_rollout_history", ctx, {"namespace": "testbed", "name": "orders"})
    urls = [r["containers"][0]["env"][0]["value"] for r in history["data"]["revisions"]]
    assert urls == [
        "http://payment-svc:8080",
        "http://payment-svc:8080",
        "http://payments-svc:8080",
    ]


def test_the_surface_is_the_frozen_one() -> None:
    p = frozen_surface()
    assert (p["prompt_hash"], p["tool_schema_hash"]) == (
        EXPECTED_PROMPT_HASH,
        EXPECTED_TOOL_SCHEMA_HASH,
    )


def test_the_acceptance_procedure_dry_run(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)
    answer = (
        '{"diagnosis": "d", "recommended_action": null, "confidence": 0.5,'
        ' "evidence": [1, 2], "prerequisites_claimed": []}'
    )
    server = Server(
        _tool("get_deployment", {"namespace": "testbed", "name": "orders"}, 1),
        _tool("get_rollout_history", {"namespace": "testbed", "name": "orders"}, 2),
        ok(stream_events([{"type": "text", "text": answer}], "end_turn", usage=CACHED)),
    )
    out = run_acceptance(monkeypatch, client=server.client())
    assert out["status"] == "no_action" and out["tool_turns"] == 2
    assert out["tools"] == ["get_deployment", "get_rollout_history"]
    assert [r["stop_reason"] for r in out["ledger"]] == ["tool_use", "tool_use", "end_turn"]
    assert len(out["usage"]) == 3
    # The replay reached the provider unmodified: the second request echoes the first turn.
    assert server.bodies[1]["messages"][1]["content"][0]["signature"] == "SYNTHETIC-1"
    text = repr(out)
    assert "SYNTHETIC" not in text and "thinking" not in text  # nothing hidden is kept
    assert PLACEHOLDER not in text
    for u in out["usage"]:
        c = check_usage_row(u)
        assert c["no_1h_write"] and c["split_sum_equals_flat"] and c["flat_tokens_in"] == 2412


def test_the_cache_procedure_dry_run(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)
    read_back = {
        **CACHED,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 2400,
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0},
    }
    server = Server(
        ok(stream_events([{"type": "text", "text": "x"}], "end_turn", usage=CACHED)),
        ok(stream_events([{"type": "text", "text": "x"}], "end_turn", usage=read_back)),
    )
    out = run_cache_proof(monkeypatch, client=server.client())
    assert server.bodies[0] == server.bodies[1]  # the identical request, twice
    first, second = out["usage"]
    assert first["cache_creation_input_tokens"] == 300 and second["cache_read_input_tokens"] == 2400
    assert out["cache_policy"]["ttl"] == "5m"


def test_a_one_hour_write_is_caught() -> None:
    u = {
        **CACHED,
        "cache_creation": None,
        "ephemeral_5m_input_tokens": 200,
        "ephemeral_1h_input_tokens": 100,
    }
    assert check_usage_row(u)["no_1h_write"] is False


def test_a_split_mismatch_is_observed_not_fatal() -> None:
    u = {**CACHED, "ephemeral_5m_input_tokens": 250, "ephemeral_1h_input_tokens": 0}
    c = check_usage_row(u)
    assert c["split_sum_equals_flat"] is False and c["no_1h_write"] is True


def test_the_live_tests_skip_without_the_opt_in() -> None:
    import tests.test_m9b3_provider_live as live

    marks = [m for m in live.pytestmark.args] if hasattr(live.pytestmark, "args") else []
    assert live.pytestmark.kwargs["reason"].startswith("live provider acceptance")
    assert marks and isinstance(marks[0], bool)
