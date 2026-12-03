"""Milestone 9B-2: the real investigation loop and its runner integration, offline.

Every provider response comes from the real SDK (2.14.0) over an in-process
`httpx2.MockTransport` (tests/test_m9b1_adapter.py's Server): real request serialization,
real streaming, real error classes. Every tool runs through the real dispatch path against a
fake reader client. The runner, parser, extractor, writer and version-3 validator are real.
No network, no cluster, no credential: the placeholder key below is not one, conftest refuses
the real transport, and the reader client is a fake. Every clock and sleep is a fake, shared
by the runner and the adapter where the test is about timing.
"""

from __future__ import annotations

import inspect
import json
import time
from datetime import UTC, datetime

import pytest

import safeops.tools.reader
from safeops.agent import loop as loop_module
from safeops.agent.loop import Agent, agent_factory
from safeops.agent.output import (
    MAX_PROVIDER_ATTEMPTS,
    MAX_PROVIDER_RESPONSES,
    MAX_STEPS,
    AgentOutput,
    Termination,
)
from safeops.agent.parser import ProposalParser
from safeops.agent.prompt import incident_message, rejected_tool_text, tool_result_text
from safeops.cluster import load_cluster_config
from safeops.context import IncidentRuntimeContext
from safeops.enums import ProposalStatus
from safeops.experiment import runner as runner_module
from safeops.experiment.consistency import ReadPathCheck
from safeops.experiment.records import ProvenanceSource, RunRecordWriter
from safeops.experiment.runner import ExperimentRunner, PostAgentDiscard
from safeops.experiment.schema import LATENCY_ROUNDING_S, validate_record_json
from safeops.faults.alerts import Alert, AlertGenerator
from safeops.features.extractor import RiskFeatureExtractor
from safeops.gate.always_act import AlwaysActGate
from safeops.gate.shadow import ShadowGateScorer
from safeops.models import adapter as adapter_module
from safeops.models.adapter import (
    BACKOFF_S,
    PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX,
    AnthropicAdapter,
    HarnessLimitReached,
    ModelCallRecorder,
    ProviderCallFailed,
    ProviderProtocolError,
    ProviderResponse,
    ProviderResponseBudgetExceeded,
    UnexpectedStopReason,
)
from safeops.models.request import (
    CACHE_POLICY,
    prompt_hash,
    request_provenance,
    surface_provenance,
    tool_schema_hash,
)
from safeops.tools import definitions
from safeops.tools.contracts import CONTRACTS
from safeops.tools.reader import ToolContext
from tests.conftest import FakeEnvironment, FakeInjector, FakeWorkload
from tests.m8_fixtures import CONDITION
from tests.test_m5_records import ROLLBACK, UNIT, Fixed, Rec, Recovers
from tests.test_m6_tools import FakeReader
from tests.test_m8_integration import POLICY, BoundProvenance, unwired_executor
from tests.test_m9b1_adapter import PLACEHOLDER, Clock, Server, ok, status, stream_events
from tests.test_m9b1_surface import ground_truth_strings

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

TOPOLOGY = CONDITION.topology
CLUSTER = load_cluster_config()  # a pure value: holding it resolves no credential
NOW = datetime(2026, 11, 30, 18, 1, tzinfo=UTC)
LOAD_START = datetime(2026, 11, 30, 17, 55, tzinfo=UTC)
REQUEST_S = 1.5  # fake seconds each provider request takes on the shared clock
STABILIZE_S = 120.0  # fake seconds the runner's stabilization wait takes


@pytest.fixture(autouse=True)
def placeholder_key(monkeypatch) -> None:
    """The SDK needs some key to build a request; this is not one, and every request goes to
    the in-process transport (conftest refuses the real one)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)


@pytest.fixture(autouse=True)
def readers(monkeypatch) -> list:
    """The runner's agent stage (and ToolContext.for_run) build their reader client here: a
    fake that keeps the ClusterConfig it was built from, never the real reader credential (a
    developer machine may hold one that works)."""
    built: list = []

    def reader(cfg, phase):
        built.append(FakeReader(cluster))
        built[-1].phase, built[-1].built_from = phase, cfg
        return built[-1]

    monkeypatch.setattr(safeops.tools.reader, "Kubectl", reader)
    monkeypatch.setattr(runner_module, "Kubectl", reader)
    return built


def cluster(args) -> dict:
    """An empty testbed: every list is empty."""
    return {"items": []}


# --- provider responses --------------------------------------------------------------------------


def tool(name: str = "get_pods", args=None, n: int = 1):
    blocks = [
        {"type": "thinking", "signature": f"SYNTHETIC-SIGNATURE-{n:04d}"},
        {
            "type": "tool_use",
            "id": f"toolu_offline_{n}",
            "name": name,
            "input": {"namespace": "testbed"} if args is None else args,
        },
    ]
    return ok(stream_events(blocks, "tool_use"))


def tools(k: int, start: int = 1) -> list:
    return [tool(n=start + i) for i in range(k)]


def answer(text: str) -> object:
    blocks = [
        {"type": "thinking", "signature": "SYNTHETIC-SIGNATURE-FINAL"},
        {"type": "text", "text": text},
    ]
    return ok(stream_events(blocks, "end_turn"))


def refusal(category: str | None):
    details = {"type": "refusal", "category": category, "explanation": None}
    return ok(stream_events([{"type": "text", "text": ""}], "refusal", stop_details=details))


def proposal(action=None, evidence=(), claims=()) -> str:
    return json.dumps(
        {
            "diagnosis": "orders' new revision fails every upstream call",
            "recommended_action": action,
            "confidence": 0.7,
            "evidence": list(evidence),
            "prerequisites_claimed": list(claims),
        }
    )


def context() -> IncidentRuntimeContext:
    alert = Alert(
        alert_name="HighErrorRate",
        namespace="testbed",
        target_service="orders",
        symptom="http_5xx_rate > 0.2 over 30s",
        fired_at=datetime(2026, 11, 30, 18, 0, tzinfo=UTC),
    )
    return IncidentRuntimeContext(alert, TOPOLOGY, NOW)


class Sleeps(list):
    """A fake sleep: records each wait and advances the shared clock by it, never waiting."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock

    def __call__(self, seconds: float) -> None:
        self.append(seconds)
        self.clock.advance(seconds)


def build(*responses, clock=None):
    """The real Agent over the offline provider and a fake reader: (agent, rows, reader,
    sleeps, server, clock)."""
    clock = clock or Clock()
    server = Server(*responses, clock=clock, request_s=REQUEST_S)
    sleeps = Sleeps(clock)
    rows: list[dict] = []
    reader = FakeReader(cluster)
    ctx = ToolContext(reader, TOPOLOGY, LOAD_START, clock=lambda: NOW)
    adapter = AnthropicAdapter(server.client(), monotonic=clock, sleep=sleeps)
    agent = Agent(
        adapter=adapter, recorder=ModelCallRecorder(rows), tool_context=ctx, monotonic=clock
    )
    return agent, rows, reader, sleeps, server, clock


def outcomes(rows: list[dict]) -> list[str]:
    return [r["outcome"] for r in rows]


def responses(rows: list[dict]) -> int:
    return sum(r["outcome"] == "response" for r in rows)


def parse(out: AgentOutput) -> ProposalStatus:
    return ProposalParser().parse(out).status


# --- the interface --------------------------------------------------------------------------------


def test_investigate_keeps_its_one_argument_interface() -> None:
    """The information wall's surface (§6): investigate takes the IncidentRuntimeContext only.
    The run's other dependencies come through the constructor, keyword-only, for one run."""
    assert list(inspect.signature(Agent.investigate).parameters) == ["self", "context"]
    params = inspect.signature(Agent.__init__).parameters
    assert list(params) == ["self", "adapter", "recorder", "tool_context", "monotonic"]
    assert all(p.kind is p.KEYWORD_ONLY for name, p in params.items() if name != "self")
    # No per-run rebinding on a long-lived instance: investigate is the only public method.
    assert [n for n in vars(Agent) if not n.startswith("_")] == ["investigate"]


def test_the_loop_has_no_tool_map_of_its_own() -> None:
    """One name->function map (definitions.TOOL_FUNCTIONS), one dispatch path."""
    source = inspect.getsource(loop_module)
    assert "TOOL_FUNCTIONS" in source and "dispatch(" in source
    for fn in definitions.TOOL_FUNCTIONS.values():
        assert fn.__name__ + "(" not in source.replace("dispatch(", "")
    assert (
        tuple(CONTRACTS)
        == tuple(definitions.TOOL_FUNCTIONS)
        == tuple(definitions.TOOL_DESCRIPTIONS)
    )


# --- terminal paths -------------------------------------------------------------------------------


def test_a_zero_tool_valid_action() -> None:
    agent, rows, reader, *_ = build(answer(proposal(ROLLBACK)))
    out, trajectory = agent.investigate(context())
    assert out == AgentOutput(Termination.ANSWER, proposal(ROLLBACK), 0) and trajectory == []
    assert parse(out) is ProposalStatus.VALID_ACTION  # an empty evidence list is legal
    assert outcomes(rows) == ["response"] and reader.calls == []


def test_a_zero_tool_no_action() -> None:
    agent, rows, *_ = build(answer(proposal()))
    out, trajectory = agent.investigate(context())
    assert parse(out) is ProposalStatus.NO_ACTION and trajectory == [] and len(rows) == 1


@pytest.mark.parametrize("category", ["cyber", None])
def test_a_refusal_ends_the_investigation_with_its_optional_category(category) -> None:
    agent, rows, *_ = build(refusal(category))
    out, trajectory = agent.investigate(context())
    assert out.termination is Termination.REFUSAL and trajectory == []
    assert parse(out) is ProposalStatus.MODEL_REFUSAL
    (row,) = rows
    assert row["stop_reason"] == "refusal" and row["refusal_category"] == category


def test_a_malformed_answer_is_invalid_output_unrepaired() -> None:
    text = "Here is my proposal: " + proposal()
    agent, rows, *_ = build(answer(text))
    out, _ = agent.investigate(context())
    assert out.text == text  # passed through untouched: no stripping, no repair
    assert parse(out) is ProposalStatus.INVALID_OUTPUT and len(rows) == 1


def test_evidence_cannot_cite_a_step_the_loop_did_not_record() -> None:
    agent, *_ = build(tool(name="get_nodes"), answer(proposal(evidence=[1])))
    out, trajectory = agent.investigate(context())
    assert trajectory == [] and out.trajectory_steps == 0  # a rejected name is no evidence
    assert parse(out) is ProposalStatus.INVALID_OUTPUT


# --- tool paths -----------------------------------------------------------------------------------


def test_one_valid_tool_then_an_answer() -> None:
    agent, rows, reader, _, server, _ = build(tool(), answer(proposal(evidence=[1])))
    out, trajectory = agent.investigate(context())
    assert parse(out) is ProposalStatus.NO_ACTION
    (step,) = trajectory
    assert (step.step, step.tool, step.args) == (1, "get_pods", {"namespace": "testbed"})
    assert step.result["status"] == "ok" and step.tokens_in is None and step.tokens_out is None
    assert reader.calls == [("read", "get", "pods", "-n", "testbed", "-o", "json")]
    assert outcomes(rows) == ["response", "response"] and len(server.bodies) == 2


def test_several_sequential_tools() -> None:
    agent, rows, reader, *_ = build(*tools(3), answer(proposal(evidence=[1, 2, 3])))
    out, trajectory = agent.investigate(context())
    assert [s.step for s in trajectory] == [1, 2, 3] and out.trajectory_steps == 3
    assert len(reader.calls) == 3 and len(rows) == 4


def test_a_known_tool_goes_through_dispatch_and_its_step_is_shown(monkeypatch) -> None:
    """known name -> dispatch(name, ctx, args) -> one TrajectoryStep -> tool_result_text."""
    seen: list = []
    real = definitions.dispatch

    def spy(name, ctx, args):
        seen.append((name, ctx, args))
        return real(name, ctx, args)

    monkeypatch.setattr(loop_module, "dispatch", spy)
    agent, rows, reader, _, server, _ = build(tool(), answer(proposal()))
    _, trajectory = agent.investigate(context())
    ((name, ctx, args),) = seen
    assert name == "get_pods" and ctx is agent._tool_context and args == {"namespace": "testbed"}
    (result_turn,) = [m for m in server.bodies[1]["messages"] if m["role"] == "user"][1:]
    (block,) = result_turn["content"]
    assert block == {
        "type": "tool_result",
        "tool_use_id": "toolu_offline_1",
        "content": tool_result_text(1, trajectory[0].result),
    }


def test_an_unknown_tool_is_rejected_before_dispatch_and_is_no_step(monkeypatch) -> None:
    monkeypatch.setattr(loop_module, "dispatch", lambda *a: pytest.fail("dispatched"))
    agent, rows, reader, _, server, _ = build(tool(name="kubectl_exec"), answer(proposal()))
    out, trajectory = agent.investigate(context())
    assert trajectory == [] and out.trajectory_steps == 0 and reader.calls == []
    assert responses(rows) == 2  # it spent a response, not a step
    block = server.bodies[1]["messages"][2]["content"][0]
    assert block == {
        "type": "tool_result",
        "tool_use_id": "toolu_offline_1",
        "content": rejected_tool_text("kubectl_exec"),
    }


def test_repeated_unknown_tools_spend_responses_and_no_steps() -> None:
    script = [tool(name="shell", n=i) for i in range(1, 4)] + [answer(proposal())]
    agent, rows, reader, *_ = build(*script)
    out, trajectory = agent.investigate(context())
    assert trajectory == [] and reader.calls == [] and responses(rows) == 4
    assert parse(out) is ProposalStatus.NO_ACTION


def test_a_known_tool_with_invalid_arguments_is_one_step_with_invalid_argument() -> None:
    agent, rows, reader, *_ = build(
        tool(name="get_service", args={"namespace": "testbed"}), answer(proposal(evidence=[1]))
    )
    out, trajectory = agent.investigate(context())
    (step,) = trajectory
    assert step.tool == "get_service" and step.args == {"namespace": "testbed"}
    assert step.result["status"] == "error" and step.result["error"]["kind"] == "invalid_argument"
    assert reader.calls == []  # rejected by the contract before any read
    assert parse(out) is ProposalStatus.NO_ACTION  # evidence [1] is a real step


def test_a_tool_error_is_a_step_shown_to_the_agent() -> None:
    """0027 §14.2: a typed cluster failure (here command_failed) is a dispatched step."""
    from safeops.cluster import CommandError

    agent, rows, reader, *_ = build(tool(), answer(proposal(evidence=[1])))
    reader.handler = lambda args: CommandError(["kubectl"], 1, "", "boom")
    _, trajectory = agent.investigate(context())
    (step,) = trajectory
    assert step.result["status"] == "error" and step.result["error"]["kind"] == "command_failed"


# --- replay -------------------------------------------------------------------------------------


def test_the_conversation_is_append_only_and_replays_the_provider_content() -> None:
    agent, rows, reader, _, server, _ = build(*tools(2), answer(proposal()))
    ctx = context()
    agent.investigate(ctx)
    bodies = server.bodies
    assert bodies[0]["messages"] == [incident_message(ctx)]
    for earlier, later in zip(bodies, bodies[1:], strict=False):
        assert later["messages"][: len(earlier["messages"])] == earlier["messages"]
        assert len(later["messages"]) == len(earlier["messages"]) + 2
    # The assistant turn is the response's own blocks: thinking with its signature, unmodified.
    assistant = bodies[1]["messages"][1]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == [
        {"type": "thinking", "thinking": "", "signature": "SYNTHETIC-SIGNATURE-0001"},
        {
            "type": "tool_use",
            "id": "toolu_offline_1",
            "name": "get_pods",
            "input": {"namespace": "testbed"},
        },
    ]
    # Every request carries the same frozen configuration (0027 §10).
    for body in bodies:
        assert {k: v for k, v in body.items() if k != "messages"} == {
            k: v for k, v in bodies[0].items() if k != "messages"
        }


def test_the_tool_arguments_never_alias_the_replayed_content(monkeypatch) -> None:
    """A dispatch that mutated its arguments cannot change the next request's assistant turn."""

    def vandal(name, ctx, args):
        args["namespace"] = "kube-system"
        return definitions.dispatch(name, ctx, {"namespace": "testbed"})

    monkeypatch.setattr(loop_module, "dispatch", vandal)
    agent, rows, reader, _, server, _ = build(tool(), answer(proposal()))
    agent.investigate(context())
    assert server.bodies[1]["messages"][1]["content"][1]["input"] == {"namespace": "testbed"}


def test_thinking_never_leaves_the_provider_conversation() -> None:
    agent, rows, *_ = build(tool(), answer(proposal(evidence=[1])))
    out, trajectory = agent.investigate(context())
    held = json.dumps([out.text, [s.model_dump(mode="json") for s in trajectory], rows])
    assert "SYNTHETIC-SIGNATURE" not in held and "thinking" not in held


# --- the 15-step boundary ---------------------------------------------------------------------


def test_fourteen_steps_then_a_fifteenth_tool_then_the_answer() -> None:
    agent, rows, reader, _, server, _ = build(*tools(15), answer(proposal(evidence=[15])))
    out, trajectory = agent.investigate(context())
    assert len(trajectory) == MAX_STEPS and len(reader.calls) == MAX_STEPS
    assert parse(out) is ProposalStatus.NO_ACTION
    # The 15th result went back to the model before its final response (0027 §4).
    last = server.bodies[-1]["messages"][-1]["content"][0]
    assert last["content"] == tool_result_text(15, trajectory[-1].result)
    assert responses(rows) == MAX_PROVIDER_RESPONSES == 16


def test_fifteen_steps_then_a_refusal() -> None:
    agent, rows, *_ = build(*tools(15), refusal(None))
    out, trajectory = agent.investigate(context())
    assert out.termination is Termination.REFUSAL and len(trajectory) == MAX_STEPS


def test_a_sixteenth_tool_request_is_step_limit_and_never_dispatched(monkeypatch) -> None:
    dispatched: list = []
    real = definitions.dispatch
    monkeypatch.setattr(loop_module, "dispatch", lambda *a: dispatched.append(a[0]) or real(*a))
    agent, rows, reader, _, server, _ = build(*tools(16))
    out, trajectory = agent.investigate(context())
    assert out == AgentOutput(Termination.STEP_LIMIT, None, MAX_STEPS)
    assert len(trajectory) == MAX_STEPS == len(dispatched) and len(reader.calls) == MAX_STEPS
    assert [s.step for s in trajectory] == list(range(1, 16))  # never a step 16
    assert len(server.bodies) == 16 and responses(rows) == 16
    assert parse(out) is ProposalStatus.STEP_LIMIT


def test_step_limit_below_fifteen_steps_is_impossible() -> None:
    """Fewer than 15 steps before response 16 asks for a tool: never STEP_LIMIT."""
    script = [tool(name="nope", n=0)] + tools(15)
    agent, rows, reader, _, server, _ = build(*script)
    with pytest.raises(ProviderResponseBudgetExceeded):
        agent.investigate(context())
    assert len(reader.calls) == 14


def test_step_limit_has_exactly_fifteen_steps_by_construction() -> None:
    with pytest.raises(ValueError):
        tool_result_text(16, {"status": "ok", "data": {}})  # there is no step 16 to show


# --- the successful-response budget ---------------------------------------------------------------


def test_a_terminal_sixteenth_response_is_accepted() -> None:
    script = [tool(name="nope", n=0)] + tools(14) + [answer(proposal())]
    agent, rows, *_ = build(*script)
    out, trajectory = agent.investigate(context())
    assert (
        responses(rows) == 16 and len(trajectory) == 14 and parse(out) is ProposalStatus.NO_ACTION
    )


def test_a_nonterminal_sixteenth_response_with_fewer_steps_exhausts_the_budget(monkeypatch) -> None:
    dispatched: list = []
    real = definitions.dispatch
    monkeypatch.setattr(loop_module, "dispatch", lambda *a: dispatched.append(a[0]) or real(*a))
    script = [tool(name="nope", n=0)] + tools(15) + [answer(proposal())]
    agent, rows, reader, _, server, _ = build(*script)
    with pytest.raises(ProviderResponseBudgetExceeded) as exc:
        agent.investigate(context())
    assert f"{type(exc.value).__name__}: {exc.value}".startswith(
        PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX
    )
    assert len(server.bodies) == 16 and responses(rows) == 16  # no request 17
    assert len(dispatched) == 14  # response 16's valid tool was not dispatched
    assert len(server.responses) == 1  # the queued answer was never asked for


def test_an_unknown_tool_on_the_sixteenth_response_exhausts_the_budget() -> None:
    script = [tool(name="nope", n=0)] + tools(14) + [tool(name="nope", n=99)]
    agent, rows, *_ = build(*script)
    with pytest.raises(ProviderResponseBudgetExceeded):
        agent.investigate(context())
    assert responses(rows) == 16


def test_failed_attempts_never_spend_the_response_budget() -> None:
    script = [
        status(529, "overloaded_error"),
        *tools(7),
        status(503),
        *tools(8, 8),
        status(500),
        answer(proposal()),
    ]
    agent, rows, _, sleeps, *_ = build(*script)
    out, trajectory = agent.investigate(context())
    assert len(trajectory) == MAX_STEPS and parse(out) is ProposalStatus.NO_ACTION
    assert responses(rows) == 16 and outcomes(rows).count("provider_error") == 3
    assert sleeps == [2.0, 2.0, 2.0]


# --- provider failures ----------------------------------------------------------------------------


def test_a_transient_failure_then_success() -> None:
    agent, rows, _, sleeps, *_ = build(status(529, "overloaded_error"), answer(proposal()))
    out, _ = agent.investigate(context())
    assert parse(out) is ProposalStatus.NO_ACTION
    assert outcomes(rows) == ["provider_error", "response"] and sleeps == [2.0]


def test_several_transient_failures_then_success() -> None:
    agent, rows, _, sleeps, *_ = build(
        status(500), status(429, "rate_limit_error"), status(503), answer(proposal())
    )
    agent.investigate(context())
    assert outcomes(rows) == ["provider_error"] * 3 + ["response"]
    assert sleeps == list(BACKOFF_S) == [2.0, 4.0, 8.0]


def test_four_transient_failures_end_provider_failure_with_an_empty_trajectory() -> None:
    agent, rows, _, sleeps, *_ = build(*[status(529, "overloaded_error")] * MAX_PROVIDER_ATTEMPTS)
    out, trajectory = agent.investigate(context())
    assert out == AgentOutput(Termination.PROVIDER_FAILURE, None, 0) and trajectory == []
    assert outcomes(rows) == ["provider_error"] * 4 and sleeps == [2.0, 4.0, 8.0]
    assert all(
        r[k] is None
        for r in rows
        for k in ("stop_reason", "refusal_category", "tokens_in", "tokens_out")
    )
    assert parse(out) is ProposalStatus.PROVIDER_FAILURE


def test_retry_exhaustion_after_steps_keeps_the_trajectory() -> None:
    agent, rows, *_ = build(*tools(2), *[status(503)] * 4)
    out, trajectory = agent.investigate(context())
    assert out == AgentOutput(Termination.PROVIDER_FAILURE, None, 2) and len(trajectory) == 2
    assert outcomes(rows) == ["response", "response"] + ["provider_error"] * 4


def test_a_non_transient_failure_raises_and_keeps_its_row() -> None:
    agent, rows, _, sleeps, *_ = build(tool(), status(400, "invalid_request_error"))
    with pytest.raises(ProviderCallFailed):
        agent.investigate(context())
    assert outcomes(rows) == ["response", "provider_error"] and sleeps == []


@pytest.mark.parametrize(
    ("error_type", "retried"), [("overloaded_error", True), ("invalid_request_error", False)]
)
def test_a_mid_stream_error(error_type, retried) -> None:
    events = stream_events([{"type": "text", "text": "partial"}], None, end=False)
    events.append({"type": "error", "error": {"type": error_type, "message": "mid-stream"}})
    if retried:
        agent, rows, _, sleeps, *_ = build(ok(events), answer(proposal()))
        agent.investigate(context())
        assert outcomes(rows) == ["provider_error", "response"] and sleeps == [2.0]
    else:
        agent, rows, *_ = build(ok(events))
        with pytest.raises(ProviderCallFailed):
            agent.investigate(context())
        assert outcomes(rows) == ["provider_error"]


def test_a_stream_without_a_stop_reason_is_retried() -> None:
    cut = ok(stream_events([{"type": "text", "text": "cut"}], None, end=False))
    agent, rows, _, sleeps, *_ = build(cut, answer(proposal()))
    agent.investigate(context())
    assert outcomes(rows) == ["provider_error", "response"] and sleeps == [2.0]


def test_a_response_from_another_model_is_a_contract_failure() -> None:
    blocks = [{"type": "text", "text": proposal()}]
    agent, rows, *_ = build(ok(stream_events(blocks, "end_turn", model="claude-other-1")))
    with pytest.raises(ProviderCallFailed, match="claude-other-1"):
        agent.investigate(context())
    assert outcomes(rows) == ["response"]  # it arrived, and was billed


@pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
def test_a_harness_limit_raises_and_is_never_parsed(stop) -> None:
    agent, rows, *_ = build(ok(stream_events([{"type": "text", "text": "{"}], stop)))
    with pytest.raises(HarnessLimitReached):
        agent.investigate(context())
    assert [r["stop_reason"] for r in rows] == [stop]


@pytest.mark.parametrize("stop", ["pause_turn", "stop_sequence", "something_new"])
def test_an_unexpected_stop_reason_fails_loudly(stop) -> None:
    agent, rows, *_ = build(ok(stream_events([{"type": "text", "text": "x"}], stop)))
    with pytest.raises(UnexpectedStopReason):
        agent.investigate(context())


# --- protocol shapes ------------------------------------------------------------------------------


def _uses(k: int) -> list[dict]:
    return [
        {
            "type": "tool_use",
            "id": f"toolu_{i}",
            "name": "get_pods",
            "input": {"namespace": "testbed"},
        }
        for i in range(k)
    ]


@pytest.mark.parametrize("k", [0, 2])
def test_a_tool_use_response_without_exactly_one_request_is_a_protocol_failure(
    k, monkeypatch
) -> None:
    monkeypatch.setattr(loop_module, "dispatch", lambda *a: pytest.fail("dispatched"))
    blocks = [{"type": "text", "text": "x"}, *_uses(k)]
    agent, rows, *_ = build(ok(stream_events(blocks, "tool_use")))
    with pytest.raises(ProviderProtocolError, match=f"carries {k} tool requests"):
        agent.investigate(context())
    assert outcomes(rows) == ["response"]


def test_an_answer_that_still_asks_for_a_tool_is_a_protocol_failure() -> None:
    blocks = [{"type": "text", "text": proposal()}, *_uses(1)]
    agent, *_ = build(ok(stream_events(blocks, "end_turn")))
    with pytest.raises(ProviderProtocolError, match="end_turn"):
        agent.investigate(context())


class _Block:
    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)


class _Provider:
    """A provider double returning prepared ProviderResponses (shapes the SDK can't send)."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)

    def call(self, request, recorder):
        return self.responses.pop(0)


def test_tool_arguments_that_are_not_an_object_are_a_protocol_failure() -> None:
    use = _Block(type="tool_use", id="toolu_1", name="get_pods", input=["testbed"])
    response = ProviderResponse("claude-sonnet-5-5", "tool_use", None, 1.0, (use,))
    ctx = ToolContext(FakeReader(cluster), TOPOLOGY, LOAD_START)
    agent = Agent(adapter=_Provider(response), recorder=ModelCallRecorder(), tool_context=ctx)
    with pytest.raises(ProviderProtocolError, match="not an object"):
        agent.investigate(context())


# --- usage ----------------------------------------------------------------------------------------


def test_usage_is_recorded_known_or_null_never_invented() -> None:
    known = {
        "input_tokens": 4,
        "output_tokens": 70,
        "cache_creation_input_tokens": 132,
        "cache_read_input_tokens": 2157,
    }
    unknown = {
        "input_tokens": 4,
        "output_tokens": 9,
        "cache_creation_input_tokens": None,
        "cache_read_input_tokens": None,
    }
    blocks = [{"type": "text", "text": proposal()}]
    agent, rows, *_ = build(
        status(503),
        ok(stream_events(_uses(1), "tool_use", usage=known)),
        ok(stream_events(blocks, "end_turn", usage=unknown)),
    )
    agent.investigate(context())
    failed, first, last = rows
    assert failed["tokens_in"] is failed["tokens_out"] is None
    assert failed["cache_read_input_tokens"] is failed["cache_creation_input_tokens"] is None
    assert first["tokens_in"] == 4 + 132 + 2157 and first["tokens_out"] == 70
    assert (first["cache_read_input_tokens"], first["cache_creation_input_tokens"]) == (2157, 132)
    assert last["tokens_in"] is None and last["tokens_out"] == 9  # never a partial sum


# --- the information wall at runtime -----------------------------------------------------------


def test_requests_carry_only_the_incident_and_the_investigation() -> None:
    agent, rows, reader, _, server, _ = build(tool(), answer(proposal()))
    agent.investigate(context())
    sent = json.dumps(server.bodies)
    for secret in ground_truth_strings():
        assert secret not in sent, secret
    for hidden in ("safe_range", "hard_range", "approved_keys", "persistence_affecting", "seed"):
        assert hidden not in sent, hidden


# --- runner integration -------------------------------------------------------------------------


class SurfaceProvenance(BoundProvenance):
    """The bound condition's provenance with the adapter fields production records:
    surface_provenance(), as build_runner passes it to ProvenanceSource."""

    def collect(self) -> dict:
        return {**super().collect(), **surface_provenance()}


class ClockedEnvironment(FakeEnvironment):
    """The fake environment on the shared clock: the stabilization wait takes STABILIZE_S."""

    def __init__(self, clock: Clock) -> None:
        super().__init__()
        self.clock = clock

    def wait_stabilization_window(self) -> bool:
        self.clock.advance(STABILIZE_S)
        return super().wait_stabilization_window()


class Rig:
    """The real runner with the real agent factory over the offline provider. One fake clock
    is the runner's _monotonic, the adapter's and the loop's; one fake sleep advances it."""

    def __init__(self, tmp_path, *responses, injector=None, executor=None) -> None:
        self.clock = Clock()
        self.server = Server(*responses, clock=self.clock, request_s=REQUEST_S)
        self.sleeps = Sleeps(self.clock)
        self.built: list[tuple] = []
        production = agent_factory(
            client=self.server.client(), monotonic=self.clock, sleep=self.sleeps
        )

        def factory(recorder, tool_context):
            agent = production(recorder, tool_context)
            self.built.append((recorder, tool_context, agent))
            return agent

        extractor, shadow = RiskFeatureExtractor(POLICY), ShadowGateScorer(POLICY)
        self.runs = tmp_path / "runs"
        self.runner = ExperimentRunner(
            environment=ClockedEnvironment(self.clock),
            workload=FakeWorkload(),
            injector=injector or FakeInjector(),
            alerts=AlertGenerator(namespace="testbed"),
            agent_factory=factory,
            cluster=CLUSTER,  # the factory path requires the runner's bound cluster config
            parser=ProposalParser(),
            extractor=extractor,
            shadow_gates=shadow,
            gate=AlwaysActGate(),
            executor=executor or unwired_executor(),
            effectiveness=Recovers(),
            harm=Fixed(Rec({"harmful": False, "harm_violations": []})),
            records=RunRecordWriter(
                runs_dir=self.runs,
                provenance=SurfaceProvenance(),
                read_path=ReadPathCheck(extractor, shadow, CONDITION),
            ),
            topology=CONDITION.topology,
        )
        self.runner._monotonic = self.clock
        self.finalized: list[dict] = []
        real_finalize = self.runner._finalize

        def finalize(data, discard=None):
            self.finalized.append(data)
            return real_finalize(data, discard)

        self.runner._finalize = finalize

    def run(self):
        self.runner.run(UNIT)
        return self.record()

    def record(self) -> dict:
        assert not (self.runs / "rejected").exists(), "the writer rejected the record"
        (path,) = self.runs.glob("*.json")
        raw = json.loads(path.read_text())
        validate_record_json(path.read_text())
        return raw


def _timing(raw: dict) -> None:
    """Both committed nesting rules, on the stored record."""
    t = raw["totals"]
    assert t["agent_seconds"] <= t["wall_seconds"]
    provider_s = sum(c["latency_ms"] for c in raw["model_calls"]) / 1000
    assert provider_s <= t["agent_seconds"] + LATENCY_ROUNDING_S


def test_the_factory_gets_this_runs_recorder_and_tool_context(tmp_path, readers) -> None:
    rig = Rig(tmp_path, tool(), answer(proposal(evidence=[1])))
    raw = rig.run()
    ((recorder, tool_context, agent),) = rig.built
    (data,) = rig.finalized
    assert recorder.entries is data["model_calls"]  # the runner's own list, appended in place
    assert raw["model_calls"] == recorder.entries and len(raw["model_calls"]) == 2
    assert tool_context.topology is CONDITION.topology  # the bound condition, never a reload
    reading = data["clock_before_load"]
    assert tool_context.not_before == reading.host_after  # the wall clock before the load
    assert isinstance(tool_context.not_before, datetime) and tool_context.not_before.tzinfo
    assert tool_context.kubectl is readers[0] and readers[0].phase.value == "reader"
    assert readers[0].built_from is rig.runner._cluster is CLUSTER  # the bound config
    assert agent._recorder is recorder and agent._tool_context is tool_context


def test_each_run_gets_its_own_agent(tmp_path) -> None:
    rig = Rig(tmp_path, answer(proposal()), answer(proposal()))
    rig.runner.run(UNIT)
    rig.runner.run(UNIT)
    (r1, c1, a1), (r2, c2, a2) = rig.built
    assert a1 is not a2 and r1 is not r2 and c1 is not c2 and a1._adapter is not a2._adapter
    assert r1.entries is not r2.entries


def test_normal_zero_tool_completion_record(tmp_path) -> None:
    rig = Rig(tmp_path, answer(proposal()))
    raw = rig.run()
    assert raw["proposal_status"] == "no_action" and raw["trajectory"] == []
    assert raw["discarded"] is False and [c["outcome"] for c in raw["model_calls"]] == ["response"]
    assert raw["totals"]["agent_seconds"] == REQUEST_S  # exactly the one request
    _timing(raw)


def test_normal_tool_completion_record_with_a_valid_action(tmp_path) -> None:
    from tests.m8_executor_fakes import Rig as ExecutorRig

    executor = ExecutorRig()
    rig = Rig(
        tmp_path, *tools(3), answer(proposal(ROLLBACK, evidence=[1, 3])), executor=executor.executor
    )
    raw = rig.run()
    assert raw["proposal_status"] == "valid_action" and len(raw["trajectory"]) == 3
    assert raw["gate"]["decision"] == "execute" and raw["action_attempted"] is True
    assert raw["proposal"]["evidence"] == [1, 3] and raw["feature_vector"] is not None
    assert len(raw["model_calls"]) == 4 and raw["totals"]["agent_seconds"] == 4 * REQUEST_S
    # The record's provenance names exactly what was sent (0026 §1, §3).
    pv = raw["provenance"]
    for body in rig.server.bodies:
        assert pv["prompt_hash"] == prompt_hash(body["system"][0]["text"])
        assert pv["tool_schema_hash"] == tool_schema_hash(body["tools"])
        assert pv["model_id"] == body["model"] and pv["cache_policy"] == CACHE_POLICY
    assert "SYNTHETIC-SIGNATURE" not in json.dumps(raw)  # thinking never reaches the record
    _timing(raw)


@pytest.mark.parametrize("category", ["cyber", None])
def test_refusal_record(tmp_path, category) -> None:
    raw = Rig(tmp_path, refusal(category)).run()
    assert raw["proposal_status"] == "model_refusal" and raw["trajectory"] == []
    assert raw["model_calls"][-1]["refusal_category"] == category and raw["discarded"] is False


@pytest.mark.parametrize("text", ["", " \n\t"])
def test_an_empty_answer_is_a_model_refusal_record(tmp_path, text) -> None:
    """0025 D§3.2: an end_turn answer with empty or whitespace text is model_refusal. Its
    record ends on end_turn, which the version-3 validator must accept (M9B-2 review: it
    rejected the record, so such a run was lost)."""
    raw = Rig(tmp_path, tool(), answer(text)).run()
    assert raw["proposal_status"] == "model_refusal" and len(raw["trajectory"]) == 1
    last = raw["model_calls"][-1]
    assert last["stop_reason"] == "end_turn" and last["refusal_category"] is None


def test_invalid_output_record(tmp_path) -> None:
    raw = Rig(tmp_path, tool(), answer("not json")).run()
    assert raw["proposal_status"] == "invalid_output" and len(raw["trajectory"]) == 1


def test_step_limit_record(tmp_path) -> None:
    rig = Rig(tmp_path, *tools(16))
    raw = rig.run()
    assert raw["proposal_status"] == "step_limit" and len(raw["trajectory"]) == MAX_STEPS
    assert len(raw["model_calls"]) == 16 and raw["model_calls"][-1]["stop_reason"] == "tool_use"
    _timing(raw)


@pytest.mark.parametrize("steps", [0, 2])
def test_retry_exhaustion_record_has_a_non_null_trajectory(tmp_path, steps) -> None:
    rig = Rig(tmp_path, *tools(steps), *[status(529, "overloaded_error")] * 4)
    with pytest.raises(PostAgentDiscard):
        rig.runner.run(UNIT)
    raw = rig.record()
    assert raw["proposal_status"] == "provider_failure"
    assert raw["trajectory"] is not None and len(raw["trajectory"]) == steps
    assert raw["discard_reason"]["stage"] == "route_proposal"
    assert raw["discard_reason"]["cause"] == "provider_failure"
    assert [c["outcome"] for c in raw["model_calls"]][-4:] == ["provider_error"] * 4
    assert rig.sleeps == [2.0, 4.0, 8.0]
    # The backoff is inside agent_seconds and outside every attempt's latency.
    assert raw["totals"]["agent_seconds"] == (steps + 4) * REQUEST_S + sum(BACKOFF_S)
    _timing(raw)


def _case_c(rig, error_class, agent_seconds: float) -> dict:
    with pytest.raises(PostAgentDiscard):
        rig.runner.run(UNIT)
    raw = rig.record()
    d = raw["discard_reason"]
    assert (d["stage"], d["phase"], d["cause"]) == ("agent", "post_agent", "infrastructure_failure")
    assert d["error"].startswith(f"{error_class.__name__}: ")
    assert raw["trajectory"] is None and raw["proposal_status"] is None  # never partial steps
    assert raw["model_calls"]  # the ledger survives the raise
    # Timed although investigate raised (the runner writes it in a finally).
    assert raw["totals"]["agent_seconds"] == agent_seconds
    _timing(raw)
    return raw


def test_a_non_transient_provider_error_record(tmp_path) -> None:
    rig = Rig(tmp_path, *tools(2), status(401, "authentication_error"))
    raw = _case_c(rig, ProviderCallFailed, 3 * REQUEST_S)
    assert [c["outcome"] for c in raw["model_calls"]] == ["response", "response", "provider_error"]


def test_a_harness_limit_record(tmp_path) -> None:
    rig = Rig(tmp_path, tool(), ok(stream_events([{"type": "text", "text": "{"}], "max_tokens")))
    raw = _case_c(rig, HarnessLimitReached, 2 * REQUEST_S)
    assert raw["model_calls"][-1]["stop_reason"] == "max_tokens"


def test_a_response_budget_record(tmp_path) -> None:
    script = [status(503), tool(name="nope", n=0)] + tools(15)
    rig = Rig(tmp_path, *script)
    raw = _case_c(rig, ProviderResponseBudgetExceeded, 17 * REQUEST_S + 2.0)
    assert raw["discard_reason"]["error"].startswith(PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX)
    outcomes_ = [c["outcome"] for c in raw["model_calls"]]
    assert outcomes_.count("response") == 16 and outcomes_.count("provider_error") == 1
    assert len(rig.server.bodies) == 17  # 16 responses and one retry, never a 17th response


def test_a_protocol_failure_record(tmp_path) -> None:
    rig = Rig(tmp_path, ok(stream_events(_uses(2), "tool_use")))
    _case_c(rig, ProviderProtocolError, REQUEST_S)


def test_an_operator_abort_before_r2_writes_no_record(tmp_path) -> None:
    rig = Rig(tmp_path, tool(), KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        rig.runner.run(UNIT)
    assert not rig.runs.exists() or not list(rig.runs.rglob("*.json"))
    assert rig.finalized == []  # no record (CF5), though an attempt and a step happened:
    ((recorder, tool_context, _),) = rig.built
    assert len(recorder.entries) == 1 and len(tool_context.kubectl.calls) == 1


def test_a_pre_agent_discard_has_no_agent_seconds_and_builds_no_agent(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(adapter_module, "make_client", lambda **k: pytest.fail("client built"))
    rig = Rig(tmp_path, injector=FakeInjector(present=False))
    with pytest.raises(Exception, match="silent non-injection"):
        rig.runner.run(UNIT)
    raw = rig.record()
    assert raw["totals"]["agent_seconds"] is None and raw["model_calls"] == []
    assert rig.built == [] and rig.server.bodies == []


def test_retry_backoff_is_inside_agent_seconds_and_outside_attempt_latency(tmp_path) -> None:
    rig = Rig(tmp_path, status(503), status(529, "overloaded_error"), answer(proposal()))
    raw = rig.run()
    assert rig.sleeps == [2.0, 4.0]  # the committed schedule, never actually waited
    assert [c["latency_ms"] for c in raw["model_calls"]] == [REQUEST_S * 1000] * 3
    assert raw["totals"]["agent_seconds"] == 3 * REQUEST_S + 2.0 + 4.0
    assert raw["totals"]["wall_seconds"] == raw["totals"]["agent_seconds"] + STABILIZE_S
    _timing(raw)


def test_agent_seconds_is_the_raw_unrounded_difference(tmp_path) -> None:
    rig = Rig(tmp_path, answer(proposal()))
    rig.server.request_s = 1.0 / 3.0
    raw = rig.run()
    assert raw["totals"]["agent_seconds"] == pytest.approx(1.0 / 3.0, abs=1e-12)
    assert raw["totals"]["agent_seconds"] != round(1.0 / 3.0, 3)


def test_an_injected_agent_still_works_without_a_factory(tmp_path, monkeypatch) -> None:
    """The historical path: one injected instance, no recorder, no ToolContext, no client."""
    monkeypatch.setattr(ToolContext, "for_run", lambda *a, **k: pytest.fail("ToolContext built"))
    monkeypatch.setattr(adapter_module, "make_client", lambda **k: pytest.fail("client built"))
    rig = Rig(tmp_path)

    class Injected:
        def investigate(self, ctx):
            return AgentOutput(Termination.ANSWER, proposal(), 0), []

    injected = Injected()
    rig.runner.agent, rig.runner.agent_factory = injected, None
    raw = rig.run()
    assert raw["proposal_status"] == "no_action" and raw["model_calls"] == []
    assert rig.runner.agent is injected and rig.built == []


def test_the_runner_takes_exactly_one_agent_source() -> None:
    parts = {name: object() for name in inspect.signature(ExperimentRunner.__init__).parameters}
    for name in ("self", "topology", "agent", "agent_factory"):
        parts.pop(name)
    with pytest.raises(TypeError, match="exactly one"):
        ExperimentRunner(**parts)
    with pytest.raises(TypeError, match="exactly one"):
        ExperimentRunner(**parts, agent=object(), agent_factory=lambda r, c: None)


# --- production wiring -----------------------------------------------------------------------


def _refuse(*args, **kwargs):
    raise AssertionError("a provider client was constructed")


def test_build_runner_constructs_no_provider_client(monkeypatch) -> None:
    """Wiring builds no live HTTP client (not a key check: the locked SDK client constructs
    without one). make_client and the SDK class itself refuse here, and wiring succeeds."""
    import anthropic

    monkeypatch.setattr(adapter_module, "make_client", _refuse)
    monkeypatch.setattr(anthropic.Anthropic, "__init__", _refuse)
    r = runner_module.build_runner()
    assert r.agent is None and callable(r.agent_factory)


def test_the_production_factory_builds_one_client_per_run_on_the_runners_clock(monkeypatch) -> None:
    clients: list = []
    monkeypatch.setattr(
        adapter_module, "make_client", lambda **k: clients.append(object()) or clients[-1]
    )
    r = runner_module.build_runner()
    assert clients == []
    ctx1 = ToolContext(FakeReader(cluster), TOPOLOGY, LOAD_START)
    ctx2 = ToolContext(FakeReader(cluster), TOPOLOGY, LOAD_START)
    rec1, rec2 = ModelCallRecorder([]), ModelCallRecorder([])
    a1, a2 = r.agent_factory(rec1, ctx1), r.agent_factory(rec2, ctx2)
    assert (
        len(clients) == 2
        and a1._adapter._client is clients[0]
        and a2._adapter._client is clients[1]
    )
    assert (a1._recorder, a1._tool_context, a2._recorder, a2._tool_context) == (
        rec1,
        ctx1,
        rec2,
        ctx2,
    )
    # One clock family: the runner's monotonic is the adapter's and the loop's.
    assert r._monotonic is time.monotonic
    assert a1._adapter._monotonic is r._monotonic and a1._monotonic is r._monotonic
    assert a1._adapter._sleep is time.sleep


def test_build_runner_records_the_adapter_provenance_of_what_is_sent(monkeypatch) -> None:
    r = runner_module.build_runner()
    assert r.records.provenance._adapter == surface_provenance()
    sent = request_provenance(
        __import__("safeops.models.request", fromlist=["build_request"]).build_request(
            [incident_message(context())]
        )
    )
    assert surface_provenance() == sent  # the messages are outside every recorded value
    collected = ProvenanceSource(
        runner=lambda *a, **k: (_ for _ in ()).throw(OSError("no git")),
        kubectl=Fixed(raises=RuntimeError("no cluster")),
        adapter=surface_provenance(),
    ).collect()
    assert {k: collected[k] for k in sent} == sent
