"""Milestone 9B-1: the provider-visible surface, offline: prompt, incident message, tool
definitions, hashes, cache request and ToolContext binding (decisions 0025's Milestone 9
obligation, 0026 §1-§3, 0027 §3-§4, §9-§10, §14.2 amendment, 0029).

The surface is provisional across Milestone 9B's split: a 9B-2 change to anything
provider-visible must update the pinned hashes below deliberately, and invalidates any cache
measurement taken before it.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from safeops.agent import prompt as P
from safeops.agent.output import MAX_STEPS, AgentOutput, Termination
from safeops.agent.parser import PROPOSAL_KEYS, ProposalParser
from safeops.cluster import Phase
from safeops.context import Alert, IncidentRuntimeContext
from safeops.enums import ActionType, ProposalStatus
from safeops.features import evidence
from safeops.features.policy import load_policy
from safeops.models import request as R
from safeops.tools import contracts
from safeops.tools.definitions import (
    TOOL_DESCRIPTIONS,
    TOOL_FUNCTIONS,
    dispatch,
    tool_definitions,
)
from safeops.tools.reader import ToolContext
from safeops.topology import load_topology
from tests.test_m6_tools import TOPOLOGY as TOOLS_TOPOLOGY
from tests.test_m6_tools import FakeReader, ctx_for

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

ROOT = Path(__file__).resolve().parent.parent
TOPOLOGY = load_topology()
NAMES = (
    "get_pods",
    "get_events",
    "get_logs",
    "get_metrics",
    "get_deployment",
    "get_rollout_history",
    "get_configmap",
    "get_service",
)

# The surface as Milestone 9B-1 established it. A provider-visible change must update these on
# purpose: it changes the experimental condition (§10.8) and voids cache evidence.
PROMPT_HASH = "sha256:ae56bf65d3e436fcc76b020483cc2e514523430c4c544dd3e2937fdf620a6275"
TOOL_SCHEMA_HASH = "sha256:d77966a32c6decba6f4d101cc05f92929f7f8e6215c76255c6da8bd8addc041b"


def context(service: str = "orders", symptom: str = "http_5xx_rate > 0.2 over 30s"):
    alert = Alert(
        alert_name="HighErrorRate",
        namespace="testbed",
        target_service=service,
        symptom=symptom,
        fired_at=datetime(2026, 11, 30, 18, 0, tzinfo=UTC),
    )
    return IncidentRuntimeContext(alert, TOPOLOGY, datetime(2026, 11, 30, 18, 1, tzinfo=UTC))


def ground_truth_strings() -> set[str]:
    """Strings only the evaluator holds: fault ids, mechanisms, variant ids and values.

    Since M11B-3 the catalog has ten faults, and a few variant values are also healthy cluster
    state that any agent may legitimately see (readiness-probe-misconfig's port name "http" and
    path "/readyz" are the testbed's own probe's). A value that IS a healthy manifest value (an
    exact scalar, never a mere substring: "/ready" stays a secret though "/readyz" contains it)
    is not evaluator-only, so it isn't a secret here."""
    healthy: set[str] = set()

    def scalars(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                healthy.add(str(key))
                scalars(value)
        elif isinstance(node, list):
            for item in node:
                scalars(item)
        elif node is not None:
            healthy.add(str(node))

    for path in (ROOT / "manifests" / "testbed").glob("*.yaml"):
        for doc in yaml.safe_load_all(path.read_text()):
            scalars(doc)
    found: set[str] = set()
    for path in (ROOT / "faults").glob("*.yaml"):
        spec = yaml.safe_load(path.read_text())
        found.add(spec["id"])
        injection = spec.get("injection") or {}
        found.add(str(injection.get("action")))
        for variant in injection.get("variants") or []:
            found.update(str(v) for v in variant.values() if str(v) not in healthy)
    return {s for s in found if len(s) > 3}


# --- the system prompt --------------------------------------------------------------------------


def test_the_system_prompt_holds_no_incident_and_no_ground_truth() -> None:
    text = P.SYSTEM_PROMPT
    for name in [*TOPOLOGY.depends_on, *TOPOLOGY.resources]:
        assert name not in text, name  # incident-independent: the topology is the incident's
    for secret in ground_truth_strings():
        assert secret not in text, secret
    for word in ("fault", "inject", "seed", "harm", "safe_range", "hard_range", "oracle"):
        assert word not in text.lower(), word


def test_the_system_prompt_states_the_parsers_answer_format() -> None:
    text = P.SYSTEM_PROMPT
    for key in PROPOSAL_KEYS:
        assert f'"{key}"' in text
    for action in ActionType:
        assert f"- {action.value} (" in text
    assert f"at most {MAX_STEPS} tool calls" in text
    assert "no code fences" in text and "null is a legitimate answer" in text


def _answer(action) -> str:
    return json.dumps(
        {
            "diagnosis": "orders' newest revision fails its upstream calls",
            "recommended_action": action,
            "confidence": 0.8,
            "evidence": [1, 2],
            "prerequisites_claimed": ["prior_revision_healthy"] if action else [],
        }
    )


EXAMPLES = {
    "rollback_deployment": ("Deployment", "orders", {"to_revision": 3}),
    "restart_deployment": ("Deployment", "orders", {}),
    "scale_deployment": ("Deployment", "orders", {"replicas": 3}),
    "patch_configmap": ("ConfigMap", "orders-config", {"log_level": "info"}),
    "patch_service": ("Service", "orders-svc", {"selector": {"app": "orders"}}),
    "patch_deployment_resources": (
        "Deployment",
        "orders",
        {"container": "orders", "requests": {"cpu_millis": 200}, "limits": {"memory_mib": 512}},
    ),
}


@pytest.mark.parametrize("action_type", [a.value for a in ActionType])
def test_an_answer_written_as_the_prompt_says_parses(action_type) -> None:
    """One grammar: what the prompt describes is exactly what the parser accepts."""
    kind, name, params = EXAMPLES[action_type]
    action = {"type": action_type, "target": {"kind": kind, "ns": "testbed", "name": name}}
    text = _answer({**action, "params": params})
    parsed = ProposalParser().parse(AgentOutput(Termination.ANSWER, text, 2))
    assert parsed.status is ProposalStatus.VALID_ACTION


def test_no_action_as_the_prompt_says_parses() -> None:
    parsed = ProposalParser().parse(AgentOutput(Termination.ANSWER, _answer(None), 2))
    assert parsed.status is ProposalStatus.NO_ACTION


def test_the_prerequisite_vocabulary_in_the_prompt_is_the_extractors() -> None:
    """Owner decision (2026-11-30): the prompt names the ids the extractor checks."""
    assert set(P.PREREQUISITE_IDS) == set(evidence.PREREQUISITES)
    assert set(P.PREREQUISITE_IDS) == set(load_policy().evidence.prerequisites)
    for key in P.PREREQUISITE_IDS:
        assert f"- {key}: " in P.SYSTEM_PROMPT


# --- the incident message ------------------------------------------------------------------------


def test_the_incident_is_data_from_the_runtime_context_only() -> None:
    message = P.incident_message(context())
    assert message["role"] == "user"
    (block,) = message["content"]
    data = json.loads(block["text"])
    assert set(data) == {"alert", "now", "topology"}
    assert data["alert"] == context().alert.to_dict()
    assert data["now"] == "2026-11-30T18:01:00Z"
    assert set(data["topology"]) == {"services", "resources"}
    assert data["topology"]["services"]["orders"] == {
        "depends_on": ["inventory", "payment", "postgres"],
        "stateful": False,
    }
    assert data["topology"]["services"]["postgres"]["stateful"] is True
    assert set(data["topology"]["resources"]) == set(TOPOLOGY.resources)
    assert all(set(r) == {"kind", "owner"} for r in data["topology"]["resources"].values())


def test_the_incident_shows_no_range_or_policy_from_the_topology() -> None:
    """Owner decision (2026-11-30): graph and ownership only. The safe range is the harm
    checker's bound; the hard range is the executor's envelope."""
    text = P.incident_text(context())
    for hidden in ("range", "approved", "persistence", "bounds", "8192", "30000", "enum"):
        assert hidden not in text, hidden
    for secret in ground_truth_strings():
        assert secret not in text, secret


def test_the_incident_is_deterministic_and_changes_with_the_incident() -> None:
    assert P.incident_text(context()) == P.incident_text(context())
    assert P.incident_text(context()) != P.incident_text(context(service="payment"))
    with pytest.raises(TypeError):
        P.incident_text({"alert": "x"})


def test_tool_results_carry_the_step_the_evidence_cites() -> None:
    envelope = {"status": "ok", "data": {"namespace": "testbed"}}
    assert json.loads(P.tool_result_text(3, envelope)) == {"step": 3, "result": envelope}
    for bad in (0, MAX_STEPS + 1, True, "1"):
        with pytest.raises(ValueError):
            P.tool_result_text(bad, envelope)
    rejected = json.loads(P.rejected_tool_text("kubectl_exec"))
    assert rejected["step"] is None and rejected["result"]["error"]["kind"] == "unknown_tool"


def test_the_prompt_module_reads_no_file_and_no_configuration() -> None:
    """§6 wall, source level: the prompt, the request and the definitions are built from
    code and the runtime context, never from config/ or any file at runtime."""
    banned = {"open", "read_text", "read_bytes", "load_topology", "load_policy", "safe_load"}
    for rel in (
        "safeops/agent/prompt.py",
        "safeops/models/request.py",
        "safeops/models/adapter.py",
        "safeops/tools/definitions.py",
    ):
        for node in ast.walk(ast.parse((ROOT / rel).read_text())):
            if isinstance(node, ast.Call):
                f = node.func
                name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
                assert name not in banned, (rel, name)


# --- the tool definitions ------------------------------------------------------------------------


def test_exactly_the_eight_tools_in_design_order() -> None:
    defs = tool_definitions()
    assert tuple(d["name"] for d in defs) == NAMES
    assert tuple(contracts.CONTRACTS) == tuple(TOOL_FUNCTIONS) == tuple(TOOL_DESCRIPTIONS) == NAMES
    import safeops.tools

    assert set(safeops.tools.__all__) == set(NAMES)
    assert all(TOOL_FUNCTIONS[n].__name__ == n for n in NAMES)


def test_each_schema_is_the_argument_model_the_tool_validates_with() -> None:
    for d in tool_definitions():
        args_model, _ = contracts.CONTRACTS[d["name"]]
        assert set(d) == {"name", "description", "input_schema"}
        assert d["input_schema"] == args_model.model_json_schema()
        assert d["input_schema"]["additionalProperties"] is False
        assert set(d["input_schema"]["required"]) == set(args_model.model_fields)


def test_the_bounds_are_in_the_schemas_unweakened() -> None:
    schemas = {d["name"]: d["input_schema"]["properties"] for d in tool_definitions()}
    assert schemas["get_logs"]["max_lines"]["maximum"] == contracts.MAX_LOG_LINES == 200
    assert schemas["get_logs"]["last_minutes"]["maximum"] == contracts.MAX_MINUTES
    assert schemas["get_metrics"]["window"]["minimum"] == 1
    assert schemas["get_events"]["last_minutes"]["maximum"] == contracts.MAX_MINUTES


def test_no_definition_carries_strict_or_a_cache_marker() -> None:
    """0027 §14.2 amendment: strict is not adopted; 0026 §2: no marker on the tools."""

    def keys(value):
        if isinstance(value, dict):
            for k, v in value.items():
                yield k
                yield from keys(v)
        elif isinstance(value, list):
            for v in value:
                yield from keys(v)

    for d in tool_definitions():
        assert "strict" not in d and "cache_control" not in d
    assert "strict" not in set(keys(R.build_request([P.incident_message(context())])["tools"]))


def test_descriptions_are_read_only_bounded_and_leak_nothing() -> None:
    for name, text in TOOL_DESCRIPTIONS.items():
        assert text.startswith("Read-only. "), name
        for word in ("fault", "inject", "seed", "harm", "remediat", "safe range", "oracle"):
            assert word not in text.lower(), (name, word)
        for secret in ground_truth_strings():
            assert secret not in text, (name, secret)
    assert str(contracts.MAX_LOG_LINES) in TOOL_DESCRIPTIONS["get_logs"]
    assert str(contracts.MAX_EVENTS) in TOOL_DESCRIPTIONS["get_events"]
    assert str(contracts.MAX_METRIC_POINTS) in TOOL_DESCRIPTIONS["get_metrics"]
    assert str(contracts.MAX_REVISIONS) in TOOL_DESCRIPTIONS["get_rollout_history"]


def test_definitions_are_handed_out_as_copies() -> None:
    first = tool_definitions()
    first[0]["description"] = "changed"
    first[2]["input_schema"]["properties"]["max_lines"]["maximum"] = 10_000
    assert tool_definitions()[0]["description"] == TOOL_DESCRIPTIONS["get_pods"]
    assert tool_definitions()[2]["input_schema"]["properties"]["max_lines"]["maximum"] == 200


# --- ToolContext: SafeOps owns the context, the model supplies arguments ------------------------


@pytest.mark.parametrize(
    "name,args",
    [
        ("get_pods", {"namespace": "testbed", "kubectl": "admin"}),
        ("get_pods", {"namespace": "testbed", "not_before": "1970-01-01T00:00:00Z"}),
        ("get_pods", {"namespace": "testbed", "topology": {}}),
        ("get_logs", {"service": "orders", "last_minutes": 5, "severity": "info", "ctx": None}),
        ("get_pods", {"namespace": "kube-system"}),  # outside the incident's scope
        ("get_logs", {"service": "etcd", "last_minutes": 5, "severity": "info", "max_lines": 9}),
        (
            "get_logs",
            {"service": "orders", "last_minutes": 5, "severity": "info", "max_lines": 999},
        ),
        ("get_deployment", {"namespace": "testbed", "name": "../../etc"}),
        ("get_pods", ["testbed"]),
    ],
)
def test_model_arguments_cannot_reach_or_override_the_context(name, args) -> None:
    ctx, reader = ctx_for(lambda a: {"items": []})
    result = dispatch(name, ctx, args)
    assert result["status"] == "error" and result["error"]["kind"] == "invalid_argument"
    assert reader.calls == []  # refused before any read
    assert ctx.namespace == "testbed" and ctx.topology is TOOLS_TOPOLOGY


def test_dispatch_runs_a_known_tool_and_refuses_an_unknown_name() -> None:
    ctx, reader = ctx_for(lambda a: {"items": []})
    assert dispatch("get_pods", ctx, {"namespace": "testbed"})["status"] == "ok"
    assert reader.calls and all(c[0] == "read" for c in reader.calls)
    with pytest.raises(KeyError, match="reject it before dispatch"):
        dispatch("kubectl_delete", ctx, {})


def test_the_run_context_binds_the_run_topology_without_reloading(monkeypatch) -> None:
    """0025's Milestone 9 obligation: the tools get the run's bound topology, by identity,
    and config/topology.yaml is never read again."""
    import safeops.tools.reader
    import safeops.topology

    bound = load_topology()  # the run's own object, read once before the run
    assert bound is not TOPOLOGY
    loads: list = []
    monkeypatch.setattr(safeops.topology, "load_topology", lambda *a, **k: loads.append(a))
    monkeypatch.setattr(safeops.topology, "load_topology_condition", lambda *a: loads.append(a))
    # Offline: no reader kubeconfig exists on a clean checkout, so the client is a fake that
    # records how for_run built it (the real constructor refuses a missing credential).
    built: list = []

    def reader(cfg, phase):
        built.append(phase)
        return FakeReader(lambda a: {})

    monkeypatch.setattr(safeops.tools.reader, "Kubectl", reader)
    ctx = ToolContext.for_run(bound, datetime(2026, 11, 30, 18, 0, tzinfo=UTC))
    assert ctx.topology is bound and loads == []
    assert built == [Phase.READER] and ctx.namespace == "testbed"


# --- the request and its hashes ----------------------------------------------------------------


def request(ctx=None) -> dict:
    return R.build_request([P.incident_message(ctx or context())])


def test_the_frozen_request_fields() -> None:
    r = request()
    assert set(r) == {
        "model",
        "max_tokens",
        "thinking",
        "output_config",
        "tool_choice",
        "system",
        "cache_control",
        "tools",
        "messages",
    }
    assert r["model"] == "claude-sonnet-5-5" and r["max_tokens"] == 128_000
    assert r["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert r["output_config"] == {"effort": "high"}
    assert r["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    with pytest.raises(ValueError):
        R.build_request([])


def test_every_request_of_an_investigation_is_identical_but_its_messages() -> None:
    """0027 §10, §13 test 9; §11: messages only grow."""
    first = request()
    turn = {"role": "assistant", "content": [{"type": "text", "text": "x"}]}
    later = R.build_request([*first["messages"], turn])
    assert {k: v for k, v in first.items() if k != "messages"} == {
        k: v for k, v in later.items() if k != "messages"
    }
    assert later["messages"][: len(first["messages"])] == first["messages"]
    assert later["messages"][-1] is turn  # replayed as given, never rebuilt


def test_prompt_hash_is_the_system_prompt_alone() -> None:
    expected = "sha256:" + hashlib.sha256(P.SYSTEM_PROMPT.encode("utf-8")).hexdigest()
    assert R.prompt_hash() == expected == PROMPT_HASH
    a = R.request_provenance(request(context()))
    b = R.request_provenance(request(context(service="payment", symptom="other")))
    assert a == b  # 0026 §1 test: another incident, the same frozen prompt and tools
    assert a["prompt_hash"] == PROMPT_HASH  # what provenance records is the prompt's alone
    assert R.prompt_hash(P.SYSTEM_PROMPT + " ") != PROMPT_HASH
    assert R.prompt_hash(P.SYSTEM_PROMPT.replace("15", "16")) != PROMPT_HASH


def test_tool_schema_hash_is_taken_over_the_tools_actually_sent() -> None:
    """The 0027 §14.2 regression guard: the recorded hash is the digest of this request's own
    `tools` array, minus cache_control, by 0026 §1's canonical JSON."""
    r = request()
    canonical = json.dumps(r["tools"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    expected = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert R.request_provenance(r)["tool_schema_hash"] == expected == TOOL_SCHEMA_HASH
    assert r["tools"] == tool_definitions()


@pytest.mark.parametrize(
    "change",
    [
        lambda t: t[0].update(description=t[0]["description"] + "."),
        lambda t: t[2]["input_schema"]["properties"]["max_lines"].update(maximum=201),
        lambda t: t[0].update(strict=True),
        lambda t: t.reverse(),
        lambda t: t.pop(),
    ],
    ids=["description", "bound", "strict", "order", "tool removed"],
)
def test_any_change_to_the_sent_tools_changes_the_hash(change) -> None:
    tools = tool_definitions()
    change(tools)
    r = R.build_request([P.incident_message(context())], tools=tools)
    assert R.request_provenance(r)["tool_schema_hash"] != TOOL_SCHEMA_HASH


def test_a_cache_marker_is_outside_the_tool_hash() -> None:
    tools = tool_definitions()
    tools[-1]["cache_control"] = {"type": "ephemeral", "ttl": "5m"}
    assert R.tool_schema_hash(tools) == TOOL_SCHEMA_HASH


def test_caching_changes_neither_hash() -> None:
    """0026 §5 test 1."""
    r = request()
    uncached = copy.deepcopy(r)
    del uncached["cache_control"], uncached["system"][0]["cache_control"]
    assert R.prompt_hash(uncached["system"][0]["text"]) == PROMPT_HASH
    assert R.tool_schema_hash(uncached["tools"]) == TOOL_SCHEMA_HASH


# --- the cache request -------------------------------------------------------------------------


def _markers(value, path=()):
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "cache_control":
                yield path, v
            else:
                yield from _markers(v, (*path, k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _markers(v, (*path, i))


def test_exactly_two_breakpoints_where_0026_puts_them() -> None:
    r = request()
    found = sorted(_markers(r), key=lambda m: len(m[0]))  # every cache_control in the request
    assert found == [((), R.CACHE_CONTROL), (("system", 0), R.CACHE_CONTROL)]
    assert R.CACHE_CONTROL == {"type": "ephemeral", "ttl": "5m"}
    assert len(r["system"]) == 1 and r["system"][0]["text"] == P.SYSTEM_PROMPT


def test_the_incident_is_after_the_explicit_breakpoint() -> None:
    """Prefix order is tools, system, messages: the breakpoint at the end of the system
    block covers the tools and the prompt; the incident is the first message, outside it."""
    r = request()
    incident = P.incident_text(context())
    assert incident not in r["system"][0]["text"]
    assert r["messages"][0]["content"][0]["text"] == incident
    assert not list(_markers(r["messages"])) and not list(_markers(r["tools"]))


def test_the_recorded_cache_policy_is_the_requests() -> None:
    r = request()
    assert (
        R.request_provenance(r)["cache_policy"]
        == R.CACHE_POLICY
        == {
            "enabled": True,
            "strategy": "system-explicit-plus-automatic-v1",
            "ttl": "5m",
        }
    )
    for broken in (
        lambda x: x.pop("cache_control"),
        lambda x: x["system"][0].pop("cache_control"),
        lambda x: x["cache_control"].update(ttl="1h"),
        lambda x: x["system"][0]["cache_control"].update(ttl="1h"),
    ):
        bad = copy.deepcopy(r)
        broken(bad)
        with pytest.raises(ValueError, match="cache policy"):
            R.request_provenance(bad)


def test_the_adapter_provenance_fills_a_version_3_record(tmp_path) -> None:
    """The provenance read off a real request satisfies version 3's adapter rule for a record
    with provider attempts."""
    from tests.test_m5_records import UNIT, _check, _records, _runner, _set
    from tests.test_m9a_records import after_tool, call, with_calls

    _runner(tmp_path).run(UNIT)
    (rec,) = _records(tmp_path)
    for key, value in R.request_provenance(request()).items():
        rec = _set(rec, ("provenance", key), value)
    assert rec["provenance"]["model_parameters"] == R.model_parameters()
    _check(with_calls(rec, after_tool(call(0))))
