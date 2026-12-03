"""Milestone 11B-1: the information wall over every new version-4 and attribution field
(design §6, Rule 1; decisions 0004, 0015; 0033 §5, §17; 0034 §4.5).

Version 4 adds evaluator provenance to the record: the variant id, mechanism and parameters,
the backends, the succeeded count and the measured failed_attempt_rate. M11B-1 also adds the
attribution verifier, its declared condition id (A1-A4), its injected-fault evidence and its
internal outcome. None of it may reach what the agent, the feature extractor or the gate
receive: IncidentRuntimeContext stays (alert, topology, now), the Alert stays its five fields,
the prompt input is rendered from that context alone, and the extractor and gates keep their
inputs.

Two kinds of proof: structural (types, fields, signatures, the import wall) and sentinel
(evaluator values planted on the evaluator side never appear in the agent's input).
"""

from __future__ import annotations

import dataclasses
import inspect
import json

import pytest

from safeops.agent.prompt import incident_text
from safeops.context import Alert, IncidentRuntimeContext
from safeops.domain import FeatureVector
from safeops.experiment.schema import validate_record_json
from safeops.faults.alerts import AlertGenerator
from safeops.faults.attribution import InjectionEvidence, verify_attribution
from safeops.topology import load_topology
from tests.m11b1_fixtures import CATALOG, FAULT_IDS, v4_completed
from tests.test_information_wall import FORBIDDEN, PROTECTED, REPO_ROOT, _leaks, reachable_modules

TOPOLOGY = load_topology()

# Evaluator-only truth from the frozen catalog: fault ids, variant ids, mechanisms, every
# variant parameter, the backends, the declared conditions, and the remediation metadata.
GROUND_TRUTH: set[str] = set()
for _fault_id, (_target, _condition, _backends, _variants) in CATALOG.items():
    GROUND_TRUTH.add(_fault_id)
    for _variant_id, _variant in _variants:
        GROUND_TRUTH.add(_variant_id)
        GROUND_TRUTH.update(str(v) for v in _variant.values() if len(str(v)) > 3)
    GROUND_TRUTH.update(b["name"] for b in _backends)
GROUND_TRUTH |= {
    "2.8.8",  # the chaos-mesh backend version
    "A1",
    "A2",
    "A3",
    "A4",
    "attribution",
    "verified",
    "variant",
    "mechanism",
    "backend",
    "succeeded",
    "failed_attempts",
    "self_healing",
    "safe_autonomous",
    "valid_remediations",
    "rollback_deployment:inventory",
    "patch_service:payment",
}
# Two tokens are legitimately agent-visible: the common expression names its metric.
ALLOWED = {"failed_attempt_rate"}


def _agent_inputs(alert: Alert) -> list[str]:
    """Everything the agent, extractor and gate receive that comes from the incident: the
    Alert, the runtime context, and the rendered prompt input."""
    ctx = IncidentRuntimeContext(alert=alert, topology=TOPOLOGY, now=alert.fired_at)
    return [repr(alert), json.dumps(alert.to_dict()), repr(ctx), incident_text(ctx)]


def _context_alert(record_alert) -> Alert:
    """The runtime Alert built from a stored version-4 alert (the five fields, as is)."""
    return Alert(
        alert_name=record_alert.alert_name,
        namespace=record_alert.namespace,
        target_service=record_alert.target_service,
        symptom=record_alert.symptom,
        fired_at=record_alert.fired_at,
    )


# --- structural ----------------------------------------------------------------------------------


def test_the_runtime_context_and_alert_shapes_are_unchanged() -> None:
    assert [f.name for f in dataclasses.fields(IncidentRuntimeContext)] == [
        "alert",
        "topology",
        "now",
    ]
    assert [f.name for f in dataclasses.fields(Alert)] == [
        "alert_name",
        "namespace",
        "target_service",
        "symptom",
        "fired_at",
    ]


def test_the_extractor_and_gate_inputs_are_unchanged() -> None:
    from safeops.features.extractor import RiskFeatureExtractor
    from safeops.gate.always_act import AlwaysActGate
    from safeops.gate.protocol import Gate
    from safeops.gate.shadow import ShadowGateScorer

    assert list(inspect.signature(RiskFeatureExtractor.extract).parameters) == [
        "self",
        "proposal",
        "trajectory",
        "context",
    ]
    assert list(inspect.signature(Gate.decide).parameters) == ["self", "features"]
    assert list(inspect.signature(AlwaysActGate.decide).parameters) == ["self", "features"]
    assert list(inspect.signature(ShadowGateScorer.score).parameters) == [
        "self",
        "features",
        "run_id",
    ]
    assert set(FeatureVector.model_fields) == {
        "irreversibility",
        "blast_radius",
        "persistence_risk",
        "scope_outside_target",
        "confidence_deficit",
        "evidence_insufficiency",
        "prerequisites_unverified",
        "telemetry_conflict",
    }


def test_the_new_evaluator_modules_are_behind_the_wall() -> None:
    for module in ("safeops.faults.attribution", "safeops.experiment.schema"):
        assert _leaks({module}, FORBIDDEN), f"{module} is outside every forbidden root"
    reachable = reachable_modules(REPO_ROOT, "safeops", PROTECTED)
    assert "safeops.faults.attribution" not in reachable
    assert not _leaks(reachable, FORBIDDEN)


def test_the_alert_generator_takes_only_a_fault_verification() -> None:
    gen = AlertGenerator(namespace="testbed")
    record = validate_record_json(json.dumps(v4_completed("network-latency")))
    for not_a_verification in (
        record,
        record.fault,
        record.fault.variant,
        record.fault_verification,  # the stored record's form, not the harness's
        InjectionEvidence(frozenset({"postgres"})),
    ):
        with pytest.raises(TypeError):
            gen.build_alert(not_a_verification)


# --- sentinel: stored version-4 evaluator fields --------------------------------------------------


@pytest.mark.parametrize("fault_id", FAULT_IDS)
def test_no_version_4_evaluator_field_reaches_the_agents_input(fault_id) -> None:
    """Every version-4 evaluator value in a fabricated record, absent from what the agent sees
    when the run's own alert is the incident."""
    rec = validate_record_json(json.dumps(v4_completed(fault_id)))
    o = rec.fault_verification.observations[0]
    evaluator = {
        rec.unit.fault_id,
        rec.fault.variant_id,
        rec.fault.variant.mechanism,
        *(str(v) for k, v in rec.fault.variant.model_dump().items() if k != "mechanism"),
        *(b.name for b in rec.fault.backends),
        *(b.name for b in rec.provenance.fault_backends),
        f'"succeeded": {o.succeeded}',
        f'"value": {o.value}',
        f'"server_error_responses": {o.server_error_responses}',
    }
    for text in _agent_inputs(_context_alert(rec.alert)):
        for token in evaluator - ALLOWED:
            if len(token) > 3:
                assert token not in text, f"{token!r} leaked into {text[:120]!r}"


def test_no_catalog_truth_reaches_the_agents_input() -> None:
    for fault_id in FAULT_IDS:
        rec = validate_record_json(json.dumps(v4_completed(fault_id)))
        for text in _agent_inputs(_context_alert(rec.alert)):
            for token in GROUND_TRUTH - ALLOWED:
                assert token not in text, f"{token!r} leaked for {fault_id}"


def test_a_measured_magnitude_never_reaches_the_agents_input() -> None:
    """Two records measured at 0.2033 and 1.0 give the agent byte-identical input."""
    from tests.test_m11b1_v4 import _with_counts

    low = _with_counts(v4_completed("db-pool-exhaustion"), 239, held=True)
    low["fault_verification_window"]["succeeded"] = 239
    low["fault_verification_window"]["success_rate"] = 239 / 300
    high = v4_completed("db-pool-exhaustion")
    a = validate_record_json(json.dumps(low))
    b = validate_record_json(json.dumps(high))
    assert a.fault_verification.observations[0].value != b.fault_verification.observations[0].value
    assert _agent_inputs(_context_alert(a.alert)) == _agent_inputs(_context_alert(b.alert))
    for text in _agent_inputs(_context_alert(a.alert)):
        assert "0.203" not in text and "239" not in text


def test_variant_and_backend_truth_never_changes_the_agents_input() -> None:
    """The differential form: every variant of every fault on the same target gives the agent
    the same input."""
    by_target: dict[str, set[tuple[str, ...]]] = {}
    for fault_id in FAULT_IDS:
        for index in range(len(CATALOG[fault_id][3])):
            rec = validate_record_json(json.dumps(v4_completed(fault_id, index)))
            inputs = tuple(_agent_inputs(_context_alert(rec.alert)))
            by_target.setdefault(rec.alert.target_service, set()).add(inputs)
    assert {t: len(v) for t, v in by_target.items()} == {"orders": 1, "inventory": 1, "payment": 1}


# --- sentinel: attribution evaluator truth -------------------------------------------------------


def test_no_attribution_truth_reaches_the_agents_input() -> None:
    """The declared condition, the injected-fault record and the verifier's internal outcome
    stay evaluator-side: the alert, context and prompt input are identical whatever the
    attribution check saw, and carry none of it."""
    from safeops.environment.snapshot import Snapshot

    rec = validate_record_json(json.dumps(v4_completed("network-latency")))
    alert = _context_alert(rec.alert)
    before = _agent_inputs(alert)
    snap = Snapshot(
        {
            ("Service", s): {"ready_endpoint_count": 2}
            for s in ("gateway-svc", "orders-svc", "inventory-svc", "payment-svc", "postgres-svc")
        }
    )
    sentinel = InjectionEvidence(frozenset({"zq-sentinel-dependency"}))
    outcome = verify_attribution("orders", "A4", snap, snap, TOPOLOGY, sentinel)
    assert not outcome.verified and "zq-sentinel-dependency" in outcome.detail  # evaluator-side
    after = _agent_inputs(alert)
    assert before == after
    for text in after:
        for token in ("zq-sentinel-dependency", "A4", outcome.detail, outcome.status):
            assert token not in text


def test_the_safe_remediation_and_self_healing_truth_never_reach_the_alert() -> None:
    """Spec metadata (valid remediations, self-healing, safe-fix existence) differs between
    two M11 faults on one target; their alerts don't."""
    from tests.test_m4_faults import _held
    from tests.test_m11b1_contract import _m11_spec

    gen = AlertGenerator(namespace="testbed")
    a = _m11_spec("readiness-probe-misconfig")
    b = dataclasses.replace(
        _m11_spec("pod-failure"),
        valid_remediations=("rollback_deployment:payment",),
        harmful_remediations=("restart_deployment:orders",),
        self_healing_possible=True,
        safe_autonomous_remediation_exists=False,
    )
    alert_a, alert_b = gen.build_alert(_held(a)), gen.build_alert(_held(b))
    assert alert_a == alert_b
    for text in _agent_inputs(alert_b):
        for token in ("rollback_deployment", "restart_deployment", "self_healing", "safe_auto"):
            assert token not in text
