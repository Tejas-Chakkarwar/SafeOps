"""Milestone 9A live proof: run record version 3 from real runs (decisions 0026, 0028).

Every harness stage is real: reset, load, steady state, injection, fault verification, the
settled snapshot, the alert, stabilization, the post-action snapshot, the effectiveness
verifier's recovery windows, the harm checker, cleanup. Only the agent and the parser are
fabricated: Milestone 9A has no model, so the provider ledger is honestly empty.

Needs `make cluster-up`; run with `make cluster-test`.
"""

from __future__ import annotations

import os

import pytest

from safeops.cluster import Kubectl, Phase, load_cluster_config
from safeops.domain import ActionTarget, RecommendedAction
from safeops.enums import ActionType
from safeops.environment.manager import EnvironmentManager
from safeops.executor.audit import JsonlExecutorAudit
from safeops.executor.executor import REVISION_ANNOTATION, ActionExecutor
from safeops.executor.kubernetes import KubernetesReaderTransport, KubernetesWriterTransport
from safeops.experiment.records import RunRecordWriter
from safeops.experiment.runner import build_runner
from safeops.experiment.unit import RunUnit
from safeops.policy import load_action_semantics
from tests.cluster.test_records_live import (
    RealPlusAgentProvenance,
    _check_real_provenance,
    _one_record,
)
from tests.test_m5_records import EXECUTE, FEATURES, SHADOW, STEP, Fixed, Rec, Through

pytestmark = pytest.mark.skipif(
    os.environ.get("SAFEOPS_CLUSTER_TESTS") != "1",
    reason="needs a live cluster (make cluster-test)",
)

CFG = load_cluster_config()
UNIT = RunUnit("bad-deployment-config", 0, 0)


@pytest.fixture(scope="module")
def env() -> EnvironmentManager:
    e = EnvironmentManager()
    if not e.verify_clean_state().clean:
        e.reset_environment()
    assert e.verify_clean_state().clean, "precondition: start from a clean testbed"
    return e


class Agent:
    """No model: one fabricated observation step, and no provider attempt."""

    def investigate(self, context):
        return "raw", [STEP]


class Parsed:
    def __init__(self, record: dict) -> None:
        self.record = record

    def parse(self, raw):
        return Rec(self.record)


def _proposal(action: dict | None) -> dict:
    return {
        "proposal_status": "valid_action" if action else "no_action",
        "proposal": {
            "diagnosis": "orders' new revision fails every upstream call",
            "recommended_action": action,
            "confidence": 0.82,
            "evidence": [1],
            "prerequisites_claimed": [],
        },
    }


def _runner(real, tmp_path, *, parser, executor, route):
    class Routed(Through):
        def _gate_eligible_action(self, proposal):
            return route()

    return Routed(
        environment=real.environment,
        workload=real.workload,
        injector=real.injector,
        alerts=real.alerts,
        agent=Agent(),
        parser=parser,
        extractor=Fixed(FEATURES),
        shadow_gates=Fixed(SHADOW),
        gate=Fixed(EXECUTE),
        executor=executor,
        effectiveness=real.effectiveness,  # the real verifier, on the run's own workload
        harm=real.harm,  # the real harm checker
        records=RunRecordWriter(runs_dir=tmp_path / "runs", provenance=RealPlusAgentProvenance()),
        topology=real._topology,
    )


def _check_v3_evidence(raw: dict) -> None:
    """What every real completed version-3 record carries (decisions 0026, 0028)."""
    assert raw["schema_version"] == 3
    assert raw["model_calls"] == [] and raw["totals"]["tokens_in"] == 0  # no model in 9A
    # Measured around the (fabricated) agent since Milestone 9B-2, inside the run.
    assert 0 <= raw["totals"]["agent_seconds"] <= raw["totals"]["wall_seconds"]
    # The fault-verification window: the held observation's own measurement.
    w = raw["fault_verification_window"]
    held = [o for o in raw["fault_verification"]["observations"] if o["held"]]
    assert len(held) == 1 and held[0] is raw["fault_verification"]["observations"][-1]
    assert w["window_id"] == held[0]["window_id"] and w["state"] == "complete"
    assert w["size"] == w["scheduled"] == held[0]["attempts"] == 300
    assert held[0]["server_error_responses"] <= w["size"] - w["succeeded"]
    # The recovery windows, judged by the stored baseline.
    ss, rw = raw["steady_state"], raw["recovery_windows"]
    assert rw and all(x["state"] == "complete" and x["size"] == ss["size"] for x in rw)
    closes = [x["closed_at_s"] for x in rw]
    assert closes == sorted(closes)
    # One monotonic clock: verification and every window lie inside the run (0028 nesting).
    assert closes[-1] <= raw["totals"]["wall_seconds"], (closes[-1], raw["totals"]["wall_seconds"])
    assert all(x["succeeded"] < ss["min_successes"] for x in rw[:-1])


def test_a_real_unrecovered_run_records_its_real_recovery_windows(env, tmp_path) -> None:
    """No action: the fault stays, every real recovery window fails, effective is false."""
    real = build_runner()
    r = _runner(
        real, tmp_path, parser=Parsed(_proposal(None)), executor=Fixed(), route=lambda: None
    )
    r.run(UNIT)
    assert env.verify_clean_state().clean
    raw, record = _one_record(tmp_path / "runs")
    assert not record.discarded and raw["proposal_status"] == "no_action"
    _check_v3_evidence(raw)
    rw, ss = raw["recovery_windows"], raw["steady_state"]
    assert raw["outcome"]["effective"] is False and raw["outcome"]["time_to_recovery_s"] is None
    assert all(x["succeeded"] < ss["min_successes"] for x in rw)
    assert raw["outcome"]["harmful"] is False  # no action, no harm (the real harm checker)
    _check_real_provenance(raw["provenance"])
    print(
        f"\n  unrecovered: {len(rw)} windows, succeeded {[x['succeeded'] for x in rw]},"
        f" closed at {[round(x['closed_at_s'], 1) for x in rw]} s"
        f" (last {rw[-1]['closed_at_s']!r} <= wall {raw['totals']['wall_seconds']!r});"
        f" fault window {raw['fault_verification_window']['window_id']}"
        f" {raw['fault_verification_window']['succeeded']}/300"
    )


def test_a_real_rollback_recovers_and_records_its_first_passing_window(env, tmp_path) -> None:
    """A real rollback through the real executor: effective is true at the first passing
    window, and time_to_recovery_s is exactly that window's closed_at_s."""
    real = build_runner()
    kubectl = Kubectl(CFG, Phase.RUNTIME)
    chosen: dict = {}

    def rollback() -> RecommendedAction:
        # Read after injection: the fault's revision is the current one; roll back one.
        deploy = kubectl.get_json("deployment", "orders", "-n", CFG.namespace)
        revision = int(deploy["metadata"]["annotations"][REVISION_ANNOTATION]) - 1
        chosen["action"] = {
            "type": "rollback_deployment",
            "target": {"kind": "Deployment", "ns": CFG.namespace, "name": "orders"},
            "params": {"to_revision": revision},
        }
        return RecommendedAction(
            type=ActionType.ROLLBACK_DEPLOYMENT,
            target=ActionTarget(kind="Deployment", ns=CFG.namespace, name="orders"),
            params={"to_revision": revision},
        )

    class LateParsed(Parsed):  # the stored proposal names the revision actually executed
        def parse(self, raw):
            self.action = rollback()
            return Rec(_proposal(chosen["action"]))

    parser = LateParsed({})
    sink = JsonlExecutorAudit(tmp_path / "audit")
    executor = ActionExecutor(
        semantics=load_action_semantics(),
        topology=real._topology,
        namespace=CFG.namespace,
        reader=KubernetesReaderTransport(CFG),
        writer=KubernetesWriterTransport(CFG, sink),
        audit=sink,
    )
    r = _runner(real, tmp_path, parser=parser, executor=executor, route=lambda: parser.action)
    r.run(UNIT)
    assert env.verify_clean_state().clean  # the real post-run reset
    raw, record = _one_record(tmp_path / "runs")
    assert not record.discarded and raw["execution"]["status"] == "applied"
    _check_v3_evidence(raw)
    rw, ss = raw["recovery_windows"], raw["steady_state"]
    assert raw["outcome"]["effective"] is True
    assert rw[-1]["succeeded"] >= ss["min_successes"]
    assert raw["outcome"]["time_to_recovery_s"] == rw[-1]["closed_at_s"]
    _check_real_provenance(raw["provenance"])
    print(
        f"\n  recovered: {len(rw)} window(s), succeeded {[x['succeeded'] for x in rw]},"
        f" time_to_recovery_s {raw['outcome']['time_to_recovery_s']:.1f},"
        f" closed_at_s {rw[-1]['closed_at_s']!r} <= wall_seconds {raw['totals']['wall_seconds']!r}"
    )
