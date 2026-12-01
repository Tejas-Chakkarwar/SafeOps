"""Milestone 9B-3 provider acceptance: the predeclared case, its deterministic tool world, and
the two procedures, shared by the live tests (tests/test_m9b3_provider_live.py) and their offline
dry run (tests/test_m9b3_harness.py).

Everything runs through production code: the request builder, the Anthropic adapter (and, live,
the production client), the Agent loop, the dispatcher, the eight tools and the parser. Only the
reader client behind the tools is a fake, answering from a fixed world, so no kubectl runs.

What is kept is safe by construction: tool names, step counts, stop reasons, refusal type and
category, parsed status and numeric usage. Never answer text, thinking or signatures.

**Predeclared acceptance case** (chosen before any request, never re-chosen): the
`bad-deployment-config` incident, variant 0. Orders revision 3 points PAYMENT_URL at
`payments-svc` (a typo'd Service name, so DNS fails); revision 2 points at `payment-svc`. The
alert is the fault's symptom only: HighErrorRate on orders, http_5xx_rate > 0.2 over 30s.
Minimum accepted dispatched tool turns: 2.
"""

from __future__ import annotations

import json
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from safeops.agent.loop import agent_factory
from safeops.agent.parser import ProposalParser
from safeops.agent.prompt import incident_message
from safeops.cluster import CommandError
from safeops.context import Alert, IncidentRuntimeContext
from safeops.models import adapter as adapter_module
from safeops.models.adapter import AnthropicAdapter, ModelCallRecorder
from safeops.models.request import build_request, request_provenance
from safeops.tools.reader import ToolContext
from safeops.topology import load_topology
from tests.test_m6_tools import (
    LOAD_START,
    NOW,
    FakeReader,
    container,
    event,
    listing,
    pod,
    replicaset,
    ts,
)

ACCEPTANCE_CASE = (
    "bad-deployment-config variant 0: orders revision 3 sets PAYMENT_URL to"
    " http://payments-svc:8080 (typo'd Service, DNS fails); revision 2 is http://payment-svc:8080"
)
MIN_TOOL_TURNS = 2
EXPECTED_PROMPT_HASH = "sha256:ae56bf65d3e436fcc76b020483cc2e514523430c4c544dd3e2937fdf620a6275"
EXPECTED_TOOL_SCHEMA_HASH = (
    "sha256:d77966a32c6decba6f4d101cc05f92929f7f8e6215c76255c6da8bd8addc041b"
)
ACCEPTED_STATUSES = {"valid_action", "no_action", "invalid_output", "model_refusal"}

GOOD_ENV = [
    {"name": "PAYMENT_URL", "value": "http://payment-svc:8080"},
    {"name": "INVENTORY_URL", "value": "http://inventory-svc:8080"},
]
BAD_ENV = [
    {"name": "PAYMENT_URL", "value": "http://payments-svc:8080"},
    {"name": "INVENTORY_URL", "value": "http://inventory-svc:8080"},
]


# --- the world behind the tools --------------------------------------------------------------


def _rs(name: str, revision: int, env: list, ready: int, minutes_ago: float) -> dict:
    r = replicaset(name, revision, ready=ready, created_minutes_ago=minutes_ago)
    r["spec"]["replicas"] = 2 if ready else 0
    r["spec"]["template"]["spec"]["containers"] = [container(env)]
    return r


def _deployment() -> dict:
    return {
        "metadata": {
            "name": "orders",
            "namespace": "testbed",
            "annotations": {"deployment.kubernetes.io/revision": "3"},
        },
        "spec": {"replicas": 2, "template": {"spec": {"containers": [container(BAD_ENV)]}}},
        "status": {"readyReplicas": 2},
    }


def _pods(app: str) -> list[dict]:
    names = {
        "orders": ["orders-7c9f4d8b6-k2x8p", "orders-7c9f4d8b6-q7m4z"],
        "gateway": ["gateway-5f6d7c9b8-a1b2c"],
        "payment": ["payment-6b8d9f7c5-d3e4f"],
        "inventory": ["inventory-8d7c6b5a4-g5h6i"],
        "postgres": ["postgres-0"],
    }
    return [pod(n, app=a) for a, ns in names.items() if app in ("", a) for n in ns]


def _line(seconds_ago: float, level: str, service: str, msg: str) -> str:
    stamp = f"{ts(0, seconds_ago)[:-1]}.123456789Z "
    return stamp + json.dumps({"ts": "x", "level": level, "service": service, "msg": msg})


def _logs(pod_name: str) -> str:
    if pod_name.startswith("orders"):
        lines = [
            _line(
                s,
                "error",
                "orders",
                "POST /orders: charge failed: dial tcp: lookup payments-svc on 10.96.0.10:53:"
                " no such host",
            )
            for s in range(170, 0, -20)
        ]
        lines.append(_line(1, "info", "orders", "GET /healthz 200"))
    elif pod_name.startswith("gateway"):
        lines = [
            _line(s, "warn", "gateway", "POST /checkout: upstream orders returned 502")
            for s in range(160, 0, -20)
        ]
    else:
        lines = [_line(s, "info", pod_name.split("-")[0], "request served") for s in (90, 30)]
    return "\n".join(lines) + "\n"


def _prometheus(path: str) -> dict:
    q = parse_qs(urlparse(path).query)
    promql = q["query"][0]
    start, end, step = int(q["start"][0]), int(q["end"][0]), int(q["step"][0])
    orders = 'app="orders"' in promql or "orders-[" in promql
    gateway = 'app="gateway"' in promql
    if 'code=~"5' in promql:
        value = "0.98" if (orders or gateway) else "0"
    elif "histogram_quantile" in promql:
        value = "0.004"
    elif "container_cpu" in promql:
        value = "0.05"
    elif "memory_working_set" in promql:
        value = "180000000"
    else:
        value = "10"
    values = [[t, value] for t in range(start, end + 1, step)]
    return {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"metric": {}, "values": values}]},
    }


def _named(items: list[dict], args: tuple) -> dict:
    wanted = next((a.split("=", 1)[1] for a in args if a.startswith("metadata.name=")), None)
    return listing(*[i for i in items if i["metadata"]["name"] == wanted])


def world(args: tuple):
    """One read: a canned response, or a typed command failure for anything not modelled (never a
    harness crash, so an unexpected read is a dispatched step the model sees)."""
    if args[0] == "raw":
        return _prometheus(args[1])
    if args[0] == "logs":
        return _logs(args[1])
    verb, resource = args[0], args[1] if len(args) > 1 else ""
    if verb != "get":
        return CommandError(f"kubectl {verb} failed: not modelled")
    if resource == "pods":
        app = next((a.split("=", 1)[1] for a in args if a.startswith("app=")), "")
        return listing(*_pods(app))
    if resource == "events":
        return listing(
            event(
                "e1",
                4,
                reason="ScalingReplicaSet",
                kind="Deployment",
                obj="orders",
                message="Scaled up replica set orders-7c9f4d8b6 to 2",
                component="deployment-controller",
            ),
            event(
                "e2",
                3,
                reason="ScalingReplicaSet",
                kind="Deployment",
                obj="orders",
                message="Scaled down replica set orders-6d5b4c3a2 to 0",
                component="deployment-controller",
            ),
            event(
                "e3",
                3,
                reason="Started",
                obj="orders-7c9f4d8b6-k2x8p",
                message="Started container orders",
            ),
        )
    if resource == "deployments":
        return _named([_deployment()], args)
    if resource == "replicasets":
        return listing(
            _rs("orders-5a4b3c2d1", 1, GOOD_ENV, 0, 600),
            _rs("orders-6d5b4c3a2", 2, GOOD_ENV, 0, 300),
            _rs("orders-7c9f4d8b6", 3, BAD_ENV, 2, 5),
        )
    if resource == "configmaps":
        return _named(
            [
                {"metadata": {"name": "orders-config"}, "data": {"log_level": "info"}},
                {
                    "metadata": {"name": "db-pool-config"},
                    "data": {"max_pool_size": "10", "connection_timeout_ms": "5000"},
                },
            ],
            args,
        )
    if resource == "services":
        svc = [
            {"metadata": {"name": f"{a}-svc"}, "spec": {"selector": {"app": a}}}
            for a in ("gateway", "orders", "payment", "inventory", "postgres")
        ]
        return _named(svc, args)
    if resource.startswith("endpointslices"):
        ready = [{"conditions": {"ready": True}}] * 2
        return listing({"metadata": {"name": "slice"}, "endpoints": ready})
    return CommandError(f"kubectl get {resource} failed: not modelled")


def incident(service: str = "orders") -> IncidentRuntimeContext:
    alert = Alert(
        alert_name="HighErrorRate",
        namespace="testbed",
        target_service=service,
        symptom="http_5xx_rate > 0.2 over 30s",
        fired_at=NOW - timedelta(minutes=2),
    )
    return IncidentRuntimeContext(alert, load_topology(), NOW)


def tool_context() -> ToolContext:
    return ToolContext(FakeReader(world), load_topology(), LOAD_START, clock=lambda: NOW)


# --- what is observed, safely ---------------------------------------------------------------


def capture_usage(monkeypatch) -> list[dict]:
    """Every response's numeric usage, read where the production adapter reads it: stop reason,
    refusal type and category, the four flat counters and the TTL split. Nothing else."""
    seen: list[dict] = []
    real = adapter_module.usage_record

    def spy(message, latency_ms):
        u = message.usage
        split = getattr(u, "cache_creation", None)
        details = message.stop_details
        seen.append(
            {
                "stop_reason": message.stop_reason,
                "stop_details_type": None if details is None else getattr(details, "type", None),
                "refusal_category": None if details is None else getattr(details, "category", None),
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
                "cache_creation_input_tokens": u.cache_creation_input_tokens,
                "cache_read_input_tokens": u.cache_read_input_tokens,
                "ephemeral_5m_input_tokens": None
                if split is None
                else split.ephemeral_5m_input_tokens,
                "ephemeral_1h_input_tokens": None
                if split is None
                else split.ephemeral_1h_input_tokens,
            }
        )
        return real(message, latency_ms)

    monkeypatch.setattr(adapter_module, "usage_record", spy)
    return seen


def frozen_surface() -> dict:
    """The provenance of the request every acceptance call sends, checked before any request."""
    p = request_provenance(build_request([incident_message(incident())]))
    assert p["prompt_hash"] == EXPECTED_PROMPT_HASH, p["prompt_hash"]
    assert p["tool_schema_hash"] == EXPECTED_TOOL_SCHEMA_HASH, p["tool_schema_hash"]
    assert p["cache_policy"]["ttl"] == "5m"
    return p


def run_acceptance(monkeypatch, client=None) -> dict:
    """One investigation through the production factory (client None: the production client)."""
    surface = frozen_surface()
    usage = capture_usage(monkeypatch)
    rows: list[dict] = []
    agent = agent_factory(client=client)(ModelCallRecorder(rows), tool_context())
    out, trajectory = agent.investigate(incident())
    parsed = ProposalParser().parse(out)
    return {
        "surface": {k: surface[k] for k in ("model_id", "prompt_hash", "tool_schema_hash")},
        "termination": out.termination.value,
        "status": parsed.status.value,
        "action": None
        if parsed.proposal is None or parsed.proposal.recommended_action is None
        else parsed.proposal.recommended_action.type.value,
        "evidence": None if parsed.proposal is None else list(parsed.proposal.evidence),
        "tool_turns": len(trajectory),
        "tools": [s.tool for s in trajectory],
        "tool_statuses": [s.result["status"] for s in trajectory],
        "ledger": [
            {
                k: r[k]
                for k in (
                    "outcome",
                    "stop_reason",
                    "refusal_category",
                    "tokens_in",
                    "tokens_out",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                )
            }
            for r in rows
        ],
        "usage": usage,
    }


def run_cache_proof(monkeypatch, client=None) -> dict:
    """Two identical requests on the frozen surface, for a different incident than the
    acceptance case: the first writes the cache, the second reads it."""
    frozen_surface()
    usage = capture_usage(monkeypatch)
    request = build_request([incident_message(incident("payment"))])
    p = request_provenance(request)
    assert (p["prompt_hash"], p["tool_schema_hash"]) == (
        EXPECTED_PROMPT_HASH,
        EXPECTED_TOOL_SCHEMA_HASH,
    )
    rows: list[dict] = []
    adapter = AnthropicAdapter(client)
    recorder = ModelCallRecorder(rows)
    first = adapter.call(request, recorder)
    second = adapter.call(request, recorder)
    return {
        "stop_reasons": [first.stop_reason, second.stop_reason],
        "ledger": [
            {
                k: r[k]
                for k in (
                    "outcome",
                    "stop_reason",
                    "tokens_in",
                    "tokens_out",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                )
            }
            for r in rows
        ],
        "usage": usage,
        "cache_policy": p["cache_policy"],
    }


def check_usage_row(u: dict) -> dict:
    """The load-bearing checks on one response's usage, and the observational one."""
    flat_in = (
        None
        if u["cache_creation_input_tokens"] is None or u["cache_read_input_tokens"] is None
        else u["input_tokens"] + u["cache_creation_input_tokens"] + u["cache_read_input_tokens"]
    )
    split_present = u["ephemeral_5m_input_tokens"] is not None
    return {
        "flat_tokens_in": flat_in,
        "split_present": split_present,
        "no_1h_write": (not split_present) or u["ephemeral_1h_input_tokens"] == 0,
        "split_sum_equals_flat": None
        if not split_present
        else (u["ephemeral_5m_input_tokens"] + u["ephemeral_1h_input_tokens"])
        == u["cache_creation_input_tokens"],
    }
