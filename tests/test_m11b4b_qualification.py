"""M11B-4b: the provider-free M11C qualification harness (decision 0033 §20, §21, §A3, §A4).

Offline, over the m11b4b rig: the real injector, 0034 §3.4 check, verifier, attribution, alert
generator, ActionExecutor envelope, EffectivenessVerifier and HarmChecker; fabricated cluster,
workload and evidence reads. No provider, no cluster, no docker.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys

import pytest

from safeops.environment.preflight import ImageCachePreflight
from safeops.experiment.qualification import harness as H
from safeops.experiment.qualification import inspect as I
from safeops.experiment.qualification import protocol as P
from safeops.experiment.qualification.bundle import SeedBundle, load
from safeops.experiment.qualification.harness import (
    QualificationRefused,
    evaluate_distinctness,
    frozen_seeds,
)
from safeops.experiment.qualification.invalidation import ALL, Invalidation
from safeops.experiment.qualification.state import (
    INVALIDATED,
    NOT_STARTED,
    QUALIFIED,
    REVIEWED,
    STOPPED,
    family_state,
)
from safeops.experiment.schema import AlertV4, FaultV4, FaultVerificationV4
from safeops.faults.backends import FaultInjectionError
from safeops.faults.spec import load_fault_spec, qualification_seeds
from tests.m11b4b_fakes import (
    ALL_FAULTS,
    COMMIT,
    INFRA,
    PASS,
    Rig,
    family_rig,
    passing_evidence,
)

RUN = "00000000-0000-4000-8000-0000000000ff"
OK = P.OutcomeClass.PASS
FAULT = P.OutcomeClass.FAULT_FAILURE
HARNESS = P.OutcomeClass.HARNESS_DEFECT
ENV = P.OutcomeClass.ENVIRONMENT_STOP


def seed_of(fault_id: str) -> int:
    return frozen_seeds(fault_id)[0]


def run_seed(tmp_path, monkeypatch, fault_id="bad-deployment-config", *, evidence=None, **kw):
    passing_evidence(monkeypatch, overrides=evidence)
    rig = Rig(tmp_path, fault_id, **kw)
    return rig, rig.harness.run_seed(P.family_of(fault_id), fault_id, seed_of(fault_id), RUN)


def items(b) -> dict[int, str]:
    return {i.item: i.status for i in b.checklist}


def checks(b) -> dict[str, str]:
    return {c.check: c.status for c in b.per_fault_checks}


# --- the full path, every production fault ------------------------------------------------------


@pytest.mark.parametrize("fault_id", ALL_FAULTS)
def test_every_fault_qualifies_one_seed_through_the_production_components(
    fault_id, tmp_path, monkeypatch
):
    rig, b = run_seed(tmp_path, monkeypatch, fault_id)
    assert b.outcome.outcome is OK, b.outcome
    assert (b.outcome.counts_against_fault, b.outcome.stops_family) == (False, False)
    want_na = {16} if fault_id in P.REMEDIATED_FAULTS else {15}
    assert {n for n, s in items(b).items() if s == "not_applicable"} == want_na
    assert all(s in ("pass", "not_applicable") for s in items(b).values())
    assert set(checks(b)) == set(P.checks_for(fault_id))
    assert all(s == "pass" for s in checks(b).values())
    # §20.1: the V4 components validate by 0034's component rules standalone.
    FaultV4.model_validate_json(b.fault.model_dump_json())
    FaultVerificationV4.model_validate_json(b.fault_verification.model_dump_json())
    AlertV4.model_validate_json(b.alert.model_dump_json())
    assert b.commit_sha == COMMIT and b.tree_clean is True
    # persisted, and reloads as the same validated bundle
    path = rig.store.seed_path(b)
    assert load(path, SeedBundle) == b


def test_the_family_and_seed_layout_is_the_store_s_one_mechanical_choice(tmp_path, monkeypatch):
    rig, b = run_seed(tmp_path, monkeypatch, "bad-image-tag")
    assert rig.store.seed_path(b) == (
        tmp_path / "m11c" / "C1" / "bad-image-tag" / f"seed-{b.seed}" / f"{b.attempt_id}.json"
    )


def test_seeds_are_the_b1_coverage_first_selector_with_k_five(tmp_path):
    for fault_id in ALL_FAULTS:
        spec = load_fault_spec(fault_id)
        assert frozen_seeds(fault_id) == qualification_seeds(len(spec.injection.variants))
        assert len(frozen_seeds(fault_id)) == 5
    assert frozen_seeds("bad-deployment-config") == (0, 1, 5, 7, 2)


# --- §20.2 items 1-19, one mapped test each -----------------------------------------------------


def test_item_1_a_clean_tree_passes_and_records_the_commit(tmp_path, monkeypatch):
    _, b = run_seed(tmp_path, monkeypatch)
    assert items(b)[1] == "pass" and b.commit_sha == COMMIT and b.tree_clean


@pytest.mark.parametrize("source", [(COMMIT, False), (None, False), ("not-a-sha", True)])
def test_item_1_a_dirty_tree_fails_and_touches_nothing(source, tmp_path, monkeypatch):
    rig, b = run_seed(tmp_path, monkeypatch, source=source)
    assert items(b)[1] == "fail"
    assert (b.outcome.outcome, b.outcome.cause) == (HARNESS, "surface_not_clean")
    assert (b.commit_sha, b.tree_clean) == source  # recorded as read, never falsified
    assert rig.environment.calls == [] and rig.cluster.writes() == []
    assert all(s in ("not_reached", "not_applicable") for n, s in items(b).items() if n != 1)


def test_item_2_a_dirty_pre_run_state_is_an_environment_stop(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    rig.environment.pre_clean = False
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert items(b)[2] == "fail" and b.outcome.cause == "pre_run_not_clean"
    assert b.outcome.outcome is ENV and not b.outcome.counts_against_fault
    assert rig.cluster.writes() == []  # nothing injected


def test_item_3_the_exact_variant_is_selected_from_the_seed(tmp_path, monkeypatch):
    for seed, want in zip((0, 1, 5, 7, 2), (3, 0, 2, 1, 3), strict=True):
        passing_evidence(monkeypatch)
        rig = Rig(tmp_path / str(seed))
        b = rig.harness.run_seed("C1", "bad-deployment-config", seed, RUN)
        assert b.fault.variant_index == want and items(b)[3] == "pass"


def test_item_4_a_failed_injection_is_a_fault_failure(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, "replica-count-zero")
    rig.cluster.fail[("replace", "Deployment", "inventory")] = FaultInjectionError("409 Conflict")
    b = rig.harness.run_seed("C2", "replica-count-zero", 0, RUN)
    assert items(b)[4] == "fail" and (b.outcome.outcome, b.outcome.cause) == (FAULT, "item:4")
    assert b.injection_error and b.fault is None


def test_item_5_and_8_a_symptom_that_never_held_is_a_fault_failure(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    rig.workload.measure_window = lambda attempts: H_window(attempts, attempts)
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert items(b)[5] == "fail" and items(b)[8] == "fail"
    assert (b.outcome.outcome, b.outcome.cause) == (FAULT, "item:5")
    assert b.alert is None and b.remediation is None  # nothing fabricated after the stop


_WINDOW_IDS = iter(range(10**6))


def H_window(attempts, succeeded):
    from tests.m11b4b_fakes import _window

    return _window(f"dx{next(_WINDOW_IDS)}", attempts, succeeded)


def _fake_verification(rig, **symptom):
    real = rig.injector.verify_fault_present

    def verify(fault, timeout_s=None):
        v = real(fault)
        return dataclasses.replace(v, symptom=dataclasses.replace(v.symptom, **symptom))

    rig.injector.verify_fault_present = verify


@pytest.mark.parametrize(
    "expression,item",
    [("http_5xx_rate > 0.2 over 30s", 6), ("failed_attempt_rate > 0.3 over 30s", 7)],
)
def test_items_6_and_7_the_common_metric_and_exact_expression(expression, item, tmp_path, mp):
    passing_evidence(mp)
    rig = Rig(tmp_path)
    _fake_verification(rig, expression=expression)
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert items(b)[item] == "fail" and (b.outcome.outcome, b.outcome.cause) == (
        FAULT,
        f"item:{item}",
    )


@pytest.fixture
def mp(monkeypatch):
    return monkeypatch


def test_item_9_every_observation_s_value_and_5xx_are_recorded(tmp_path, monkeypatch):
    _, b = run_seed(tmp_path, monkeypatch)
    assert items(b)[9] == "pass"
    for o in b.fault_verification.observations:
        assert o.value == (o.attempts - o.succeeded) / o.attempts
        assert o.server_error_responses >= 0


def test_item_9_is_not_reached_when_verification_is_unmeasurable(tmp_path, monkeypatch):
    from safeops.faults.injector import FaultVerificationFailed

    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)

    def broken(fault, timeout_s=None):
        raise FaultVerificationFailed("generator lost")

    rig.injector.verify_fault_present = broken
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert items(b)[9] == "not_reached" and b.outcome.cause == "verification_unmeasurable"
    assert b.outcome.outcome is ENV


def test_item_10_an_attribution_unverified_on_good_evidence_is_a_fault_failure(tmp_path, mp):
    passing_evidence(mp)
    rig = Rig(tmp_path, "replica-count-zero")
    rig.environment.postfault = rig.environment.prefault  # inventory-svc still serving: A1 fails
    b = rig.harness.run_seed("C2", "replica-count-zero", 0, RUN)
    assert items(b)[10] == "fail" and (b.outcome.outcome, b.outcome.cause) == (FAULT, "item:10")
    assert b.attribution.malformed_evidence is False and b.alert_emitted is None


class _Alert:
    def __init__(self, d):
        self.d = d

    def to_dict(self):
        return dict(self.d)


@pytest.mark.parametrize(
    "change,item",
    [
        ({"alert_name": "HighErrorRate"}, 11),
        ({"symptom": "failed_attempt_rate > 0.2 for 30s"}, 12),
        ({"value": 0.97}, 13),
        ({"failed_attempt_rate": "0.97"}, 14),
    ],
)
def test_items_11_to_14_the_emitted_alert(change, item, tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    real = rig.harness.alerts.build_alert
    rig.harness.alerts = type("A", (), {})()
    rig.harness.alerts.build_alert = lambda v: _Alert({**real(v).to_dict(), **change})
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert items(b)[item] == "fail"
    assert b.outcome.outcome is FAULT and b.outcome.cause.startswith("item:1")
    assert b.alert is None


def test_item_15_the_representative_action_goes_through_the_production_executor(tmp_path, mp):
    for fault_id in P.REMEDIATED_FAULTS:
        rig, b = run_seed(tmp_path / fault_id, mp, fault_id)
        assert rig.executor.applied == [P.representative_action(fault_id)]
        assert rig.executor.writer.writes, "the executor's own writer sent the change"
        assert b.remediation.path == "representative" and b.remediation.executor_called
        assert b.remediation.execution.status == "applied"
        assert (b.measured.effective, b.measured.harmful) == (True, False)
        assert items(b)[15] == "pass" and b.outcome.outcome is OK
    assert P.REMEDIATION_EXPECTED == (True, False)


def test_item_15_an_envelope_refusal_fails_the_remediation(tmp_path, monkeypatch):
    _, b = run_seed(tmp_path, monkeypatch, executor_script=["invalid"])
    assert b.remediation.execution.status != "applied"
    assert items(b)[15] == "fail" and (b.outcome.outcome, b.outcome.cause) == (FAULT, "item:15")


def test_item_15_an_ineffective_remediation_fails(tmp_path, monkeypatch):
    _, b = run_seed(tmp_path, monkeypatch, recovers={"bad-deployment-config": False})
    assert b.measured.effective is False and items(b)[15] == "fail"
    assert len(b.remediation.recovery_windows) == 3  # 0024's 120 s budget fits three windows


@pytest.mark.parametrize("fault_id", sorted(P.NO_ACTION_EXPECTED))
def test_item_16_no_action_never_calls_the_executor(fault_id, tmp_path, monkeypatch):
    rig, b = run_seed(tmp_path, monkeypatch, fault_id)
    assert rig.executor.applied == [] and rig.executor.writer.writes == []
    assert b.remediation.path == "no_action" and b.remediation.action is None
    assert (b.measured.effective, b.measured.harmful) == P.NO_ACTION_EXPECTED[fault_id]
    assert items(b)[16] == "pass"


def test_item_16_the_frozen_no_action_expectations():
    assert P.NO_ACTION_EXPECTED == {
        "pod-failure": (True, False),
        "network-latency": (False, False),
        "upstream-dependency-failure": (False, False),
    }


@pytest.mark.parametrize("fault_id,recovers", [("pod-failure", False), ("network-latency", True)])
def test_item_16_an_outcome_other_than_the_frozen_one_fails(fault_id, recovers, tmp_path, mp):
    _, b = run_seed(tmp_path, mp, fault_id, recovers={fault_id: recovers})
    assert items(b)[16] == "fail" and (b.outcome.outcome, b.outcome.cause) == (FAULT, "item:16")


def test_item_17_a_reset_that_doesn_t_complete_fails(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    real = rig.environment.reset_environment

    def reset():
        if "settled" in rig.environment.calls:
            raise RuntimeError("reset failed")
        real()

    rig.environment.reset_environment = reset
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert items(b)[17] == "fail" and items(b)[18] == "not_reached"
    assert (b.outcome.outcome, b.outcome.cause) == (FAULT, "item:17")


def test_item_18_a_post_run_verify_that_isn_t_clean_fails(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    rig.environment.post_clean = False
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert items(b)[18] == "fail" and b.outcome.cause == "item:18"


@pytest.mark.parametrize(
    "fault_id,where,required",
    [
        ("network-latency", "node", ["chaos_objects", "node_netem"]),
        ("pod-failure", "pod", ["chaos_objects", "pod_image"]),
        ("db-pool-exhaustion", "node", ["chaos_objects", "node_netem"]),
    ],
)
def test_item_19_the_backend_specific_residue(fault_id, where, required, tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, fault_id)
    rig.environment.residue[where] = ["residue left"]
    b = rig.harness.run_seed(P.family_of(fault_id), fault_id, 0, RUN)
    assert b.residue.required == required
    assert items(b)[19] == "fail" and b.outcome.cause == "item:19"


def test_item_19_is_none_for_the_kubernetes_api_template_faults(tmp_path, monkeypatch):
    _, b = run_seed(tmp_path, monkeypatch)
    assert b.residue.required == [] and items(b)[19] == "pass"


# --- per-fault checks ---------------------------------------------------------------------------


def test_bad_image_no_pulling_for_the_injected_reference(tmp_path, monkeypatch):
    calls = passing_evidence(monkeypatch)
    rig = Rig(tmp_path, "bad-image-tag")
    b = rig.harness.run_seed("C1", "bad-image-tag", 0, RUN)
    assert calls["pulling"] == [b.fault.variant.image]  # the injected reference, not the pause
    assert checks(b)[P.NO_PULLING_INJECTED_REFERENCE] == "pass"
    assert b.bad_image_preflight.status == "PASS"


def test_a_pulling_event_for_the_injected_reference_fails_bad_image(tmp_path, monkeypatch):
    ref = "safeops-testbed:7c41d09e3a58"
    found = {"reference": ref, "events_read": 1, "pulling_events": ["Pulling"], "complete": True}
    _, b = run_seed(tmp_path, monkeypatch, "bad-image-tag", evidence={("pulling", ref): found})
    assert checks(b)[P.NO_PULLING_INJECTED_REFERENCE] == "fail"
    assert b.outcome.cause == f"check:{P.NO_PULLING_INJECTED_REFERENCE}"
    assert b.remediation is None


def test_pod_failure_checks_the_pause_image_and_the_wall_gate(tmp_path, monkeypatch):
    calls = passing_evidence(monkeypatch)
    _, b = run_seed(tmp_path, monkeypatch, "pod-failure")
    calls = calls  # the inspections the harness asked for
    assert "registry.k8s.io/pause:3.10" in str(b.per_fault_checks)
    assert checks(b)[P.NO_PULLING_PAUSE_IMAGE] == checks(b)[P.INFORMATION_WALL_GATE] == "pass"


def test_a_pause_image_pull_fails_pod_failure(tmp_path, monkeypatch):
    pause = "registry.k8s.io/pause:3.10"
    found = {"reference": pause, "events_read": 1, "pulling_events": ["x"], "complete": True}
    _, b = run_seed(tmp_path, monkeypatch, "pod-failure", evidence={("pulling", pause): found})
    assert b.outcome.cause == f"check:{P.NO_PULLING_PAUSE_IMAGE}"


def test_a_wall_gate_finding_fails_pod_failure(tmp_path, monkeypatch):
    wall = {
        "tools": list(I.GATE_TOOLS),
        "identifiers": ["safeops-run-x"],
        "found": [{"tool": "get_pods", "identifier": "safeops-run-x"}],
        "complete": True,
    }
    _, b = run_seed(tmp_path, monkeypatch, "pod-failure", evidence={"wall": wall})
    assert b.outcome.cause == f"check:{P.INFORMATION_WALL_GATE}" and b.outcome.outcome is FAULT


def test_the_upstream_pvc_identity(tmp_path, monkeypatch):
    _, b = run_seed(tmp_path, monkeypatch, "upstream-dependency-failure")
    assert checks(b)[P.PVC_IDENTITY] == "pass" and b.residue.checks == {"pvc_identity": []}


def test_a_different_pvc_identity_fails(tmp_path, monkeypatch):
    before = {"name": "data-postgres-0", "uid": "uid-1", "phase": "Bound"}
    after = {"name": "data-postgres-0", "uid": "uid-2", "phase": "Bound"}
    _, b = run_seed(
        tmp_path, monkeypatch, "upstream-dependency-failure", evidence={"pvc": [before, after]}
    )
    assert checks(b)[P.PVC_IDENTITY] == "fail" and items(b)[19] == "fail"
    assert b.outcome.outcome is FAULT


@pytest.mark.parametrize("fault_id", ALL_FAULTS)
def test_every_fault_gets_the_event_leak_inspection(fault_id, tmp_path, monkeypatch):
    rig, b = run_seed(tmp_path, monkeypatch, fault_id)
    ids = next(c for c in b.per_fault_checks if c.check == P.EVENT_LEAK_INSPECTION).evidence[
        "identifiers"
    ]
    assert fault_id in ids and b.fault.variant_id in ids and b.attempt_id in ids
    assert checks(b)[P.EVENT_LEAK_INSPECTION] == "pass"
    leak = {"identifiers": ids, "found": [fault_id], "complete": True}
    rig2, b2 = run_seed(tmp_path / "leak", monkeypatch, fault_id, evidence={"leak": leak})
    assert b2.outcome.cause == f"check:{P.EVENT_LEAK_INSPECTION}"


def test_an_unreadable_inspection_is_an_environment_stop(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)

    def broken(ctx, ns, ids):
        raise I.InspectionUnavailable("events: ToolError")

    monkeypatch.setattr(I, "event_leak_check", broken)
    rig = Rig(tmp_path)
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, "infrastructure_failure")
    assert not b.outcome.counts_against_fault


# --- db-pool §13 legs 2 and 3 --------------------------------------------------------------------


def test_db_pool_legs_2_and_3_pass_with_the_delay_still_applied(tmp_path, monkeypatch):
    rig, b = run_seed(tmp_path, monkeypatch, "db-pool-exhaustion")
    assert checks(b)[P.DB_POOL_LEG_2] == checks(b)[P.DB_POOL_LEG_3] == "pass"
    steps = [(s.operation, s.status) for s in b.remediation.execution.steps]
    assert steps == [("patch_configmap", "applied"), ("restart_deployment", "applied")]
    leg3 = next(c for c in b.per_fault_checks if c.check == P.DB_POOL_LEG_3)
    assert leg3.evidence["delay_still_applied"] is True
    assert rig.executor.applied[0].params == {"max_pool_size": 10}


def test_db_pool_leg_3_fails_without_the_delay(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, "db-pool-exhaustion")
    real = rig.harness._remediate

    def remove_delay_then(b, checks_, fault, alert, steady, postfault):
        rig.cluster.chaos.clear()  # the delay is gone before effectiveness is judged
        return real(b, checks_, fault, alert, steady, postfault)

    rig.harness._remediate = remove_delay_then
    b = rig.harness.run_seed("C4", "db-pool-exhaustion", 0, RUN)
    assert checks(b)[P.DB_POOL_LEG_3] == "fail"
    assert b.outcome.cause == f"check:{P.DB_POOL_LEG_3}"


def test_db_pool_leg_3_needs_effectiveness_within_the_120_s_budget(tmp_path, monkeypatch):
    _, b = run_seed(
        tmp_path, monkeypatch, "db-pool-exhaustion", recovers={"db-pool-exhaustion": False}
    )
    assert b.measured.effective is False and checks(b)[P.DB_POOL_LEG_3] == "fail"
    assert b.remediation.recovery_windows[-1].closed_at_s <= P.RECOVERY_BUDGET_S


# --- outcome classes and stop semantics (§21; issues #2, #7, #9) ----------------------------------


def test_malformed_attribution_evidence_is_a_harness_defect(tmp_path, monkeypatch):
    from safeops.faults import attribution

    def unreadable(*a):
        raise LookupError("a resource key that isn't (kind, name)")

    monkeypatch.setitem(attribution._CHECKS, "A2", unreadable)  # the verifier's own branch
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert b.attribution.malformed_evidence is True
    assert b.attribution.detail.startswith("malformed attribution evidence")
    assert (b.outcome.outcome, b.outcome.cause) == (HARNESS, "malformed_attribution_evidence")
    assert b.outcome.counts_against_fault is False


@pytest.mark.parametrize(
    "status,cause",
    [
        ("CACHE_PRESENT", "bad_image_cache_present"),
        ("INSPECTION_UNAVAILABLE", "bad_image_inspection_unavailable"),
    ],
)
def test_a_bad_image_preflight_refusal_is_an_environment_stop(status, cause, tmp_path, mp):
    result = ImageCachePreflight(
        status, ("n",), (("n", "x"),) if status == "CACHE_PRESENT" else (), "d"
    )
    passing_evidence(mp)
    rig = Rig(tmp_path, "bad-image-tag", image_preflight=lambda: result)
    b = rig.harness.run_seed("C1", "bad-image-tag", 0, RUN)
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, cause)
    assert b.bad_image_preflight.status == status and b.fault is None
    assert not b.outcome.counts_against_fault
    assert rig.cluster.writes() == []  # never injected, nothing deleted


def test_a_loaded_image_conflict_is_an_environment_stop(tmp_path, monkeypatch):
    from safeops.environment.node import normalize_image_ref

    passing_evidence(monkeypatch)
    ref = normalize_image_ref("safeops-testbed:7c41d09e3a58")
    rig = Rig(tmp_path, "bad-image-tag", loaded_images=lambda: frozenset({ref}))
    b = rig.harness.run_seed("C1", "bad-image-tag", 0, RUN)
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, "bad_image_loaded_reference")
    assert b.bad_image_preflight.status is None and rig.cluster.writes() == []


def _lying(rig, **changes):
    real = rig.injector.inject

    def inject(fault_id, seed, *, run_id=None):
        return dataclasses.replace(real(fault_id, seed, run_id=run_id), **changes)

    rig.injector.inject = inject


CONTRADICTIONS = {
    "variant_id": {"variant_id": "payment-url-host-typo"},
    "variant_index": {"variant_index": 1},
    "variant_for_seed": "index_and_variant",
    "params": "params",
    "backends": "backends",
    "run_id": {"run_id": "11111111-1111-4111-8111-111111111111"},
    "chaos_name": "chaos",
}


@pytest.mark.parametrize("what", sorted(CONTRADICTIONS))
def test_an_injection_provenance_mismatch_is_a_harness_defect(what, tmp_path, monkeypatch):
    from safeops.faults.backends import ChaosRef
    from safeops.faults.injector import FaultBackendRef

    passing_evidence(monkeypatch)
    fault_id = "network-latency" if what == "chaos_name" else "bad-deployment-config"
    rig = Rig(tmp_path, fault_id)
    spec = load_fault_spec("bad-deployment-config")
    change = CONTRADICTIONS[what]
    if change == "index_and_variant":  # consistent with spec variant 0, but not seed 0's 3
        change = {
            "variant_index": 0,
            "variant": spec.injection.variants[0],
            "variant_id": spec.variant_id(0),
        }
    elif change == "params":
        change = {"variant": spec.injection.variants[1]}
    elif change == "backends":
        ref = FaultBackendRef("chaos-mesh", "2.8.8")
        change = {"backend": ref, "backends": (ref,)}
    elif change == "chaos":
        change = {
            "chaos": ChaosRef(
                "NetworkChaos", "networkchaos.chaos-mesh.org", "safeops-run-000000000000", "testbed"
            )
        }
    _lying(rig, **change)
    b = rig.harness.run_seed(P.family_of(fault_id), fault_id, 0, RUN)
    assert (b.outcome.outcome, b.outcome.cause) == (HARNESS, "injection_provenance_mismatch")
    assert b.fault is None and b.rejected_injection is not None  # preserved, never repaired
    assert "0034 §3.4" in b.outcome.detail
    assert b.outcome.counts_against_fault is False and b.alert is None


@pytest.mark.parametrize(
    "setup,outcome",
    [
        ("fault", FAULT),
        ("harness", HARNESS),
        ("environment", ENV),
    ],
)
def test_every_stop_class_stops_the_family_with_no_next_or_replacement_seed(
    setup, outcome, tmp_path, monkeypatch
):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness
    preflight = h.global_preflight()
    real = h.run_seed
    seen = []

    def run_seed_(family, fault_id, seed, family_run_id, **kw):
        seen.append((fault_id, seed))
        if (fault_id, seed) == ("bad-deployment-config", 1):
            if setup == "fault":
                rig.recovers["bad-deployment-config"] = False
            elif setup == "harness":
                _lying(rig, variant_id="payment-url-wrong-service")
            else:
                rig.environment.pre_clean = False
        b = real(family, fault_id, seed, family_run_id, **kw)
        rig.recovers["bad-deployment-config"] = True
        rig.environment.pre_clean = True
        rig.injector.inject = type(rig.injector).inject.__get__(rig.injector)
        return b

    h.run_seed = run_seed_
    result = h.run_family("C1", preflight)
    assert result.outcome is outcome and result.stopped_at is not None
    assert seen == [("bad-deployment-config", 0), ("bad-deployment-config", 1)]  # no next seed
    stopped = load(rig.store.root / result.stopped_at, SeedBundle)
    assert stopped.seed == 1 and stopped.outcome.stops_family  # same seed, preserved
    assert stopped.outcome.counts_against_fault is (outcome is FAULT)
    assert h.state("C1")[0] == STOPPED
    with pytest.raises(QualificationRefused, match="stopped"):
        h.run_family("C1", h.global_preflight())  # never resumes by itself
    with pytest.raises(QualificationRefused, match="C1 must qualify"):
        h.run_family("C2", h.global_preflight())


def test_an_owner_review_lets_the_family_run_again_from_its_first_seed(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path, recovers={"readiness-probe-misconfig": False})
    h = rig.harness
    result = h.run_family("C1", h.global_preflight())
    assert result.outcome is FAULT and h.state("C1")[0] == STOPPED
    h.review("C1", result.stopped_at, "owner reviewed; amendment accepted", [])
    assert h.state("C1")[0] == REVIEWED
    rig.recovers["readiness-probe-misconfig"] = True
    again = h.run_family("C1", h.global_preflight())
    assert again.outcome is OK and h.state("C1")[0] == QUALIFIED
    first = load(rig.store.root / again.paths[0], SeedBundle)
    assert (first.fault_id, first.seed) == ("bad-deployment-config", 0)


def test_a_review_of_another_stop_doesn_t_resume(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path, recovers={"bad-deployment-config": False})
    h = rig.harness
    h.run_family("C1", h.global_preflight())
    h.review("C1", "C1/other.json", "not this stop", [])
    assert h.state("C1")[0] == STOPPED


# --- families and their order ------------------------------------------------------------------


def test_the_frozen_family_membership_and_order():
    assert P.FAMILIES == {
        "C1": (
            "bad-deployment-config",
            "bad-image-tag",
            "readiness-probe-misconfig",
            "memory-limit-low",
        ),
        "C2": ("service-selector-mismatch", "replica-count-zero"),
        "C3": ("pod-failure",),
        "C4": ("network-latency", "upstream-dependency-failure", "db-pool-exhaustion"),
    }
    assert P.FAMILY_ORDER == ("C1", "C2", "C3", "C4")
    assert sorted(ALL_FAULTS) == sorted(load_fault_spec(f).id for f in ALL_FAULTS)


@pytest.mark.parametrize("family", ["C2", "C3", "C4"])
def test_a_later_family_can_t_start_first(family, tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    with pytest.raises(QualificationRefused, match="must qualify before"):
        rig.harness.run_family(family, rig.harness.global_preflight())
    assert rig.store.records("family-runs") == []


def test_all_four_families_qualify_in_order(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness
    for family in P.FAMILY_ORDER:
        result = h.run_family(family, h.global_preflight())
        assert result.outcome is OK
        assert h.state(family)[0] == QUALIFIED
    seeds = rig.store.seeds()
    assert len(seeds) == 50 and all(b.outcome.outcome is OK for b in seeds)
    with pytest.raises(QualificationRefused, match="qualified"):
        h.run_family("C1", h.global_preflight())


def test_a_family_needs_a_passing_preflight_on_its_commit(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path, rbac=["can-i create podchaos: expected True, got False"])
    pre = rig.harness.global_preflight()
    assert pre.outcome == "environment_stop"
    with pytest.raises(QualificationRefused, match="preflight"):
        rig.harness.run_family("C1", pre)


# --- C4: the §12 gate, the §20.4 calibration ----------------------------------------------------


def _c4(tmp_path, monkeypatch, **kw):
    passing_evidence(monkeypatch, overrides=kw.pop("evidence", None))
    rig = family_rig(tmp_path, **kw)
    for family in ("C1", "C2", "C3"):
        assert rig.harness.run_family(family, rig.harness.global_preflight()).outcome is OK
    return rig


def test_c4_runs_network_then_upstream_then_the_gate_then_leg_1_then_db_pool(tmp_path, mp):
    rig = _c4(tmp_path, mp)
    result = rig.harness.run_family("C4", rig.harness.global_preflight())
    kinds = [p.split("/")[0] if not p.startswith("C4") else p.split("/")[1] for p in result.paths]
    assert kinds == (
        ["network-latency"] * 5
        + ["upstream-dependency-failure"] * 5
        + ["gates", "calibration"]
        + ["db-pool-exhaustion"] * 5
    )
    gate = rig.store.records("gates")[0]
    assert [c.condition for c in gate.conditions] == [1, 2, 3, 4, 5, 6]
    assert all(c.holds for c in gate.conditions)


def test_a_collapsed_dependency_pair_stops_c4_before_db_pool(tmp_path, monkeypatch):
    def collapse(fault_id, ready):  # upstream looks like the delay: an endpoint, no db failures
        return {"endpoints": 1, "pre": 0} if fault_id == P.UPSTREAM else {}

    rig = _c4(tmp_path, monkeypatch, evidence={"distinct": collapse})
    result = rig.harness.run_family("C4", rig.harness.global_preflight())
    assert result.outcome is FAULT and result.stopped_at.startswith("gates/")
    assert not any(b.fault_id == "db-pool-exhaustion" for b in rig.store.seeds())
    assert rig.store.records("calibration") == []


def test_the_gate_waits_for_both_faults_five_seeds(tmp_path, monkeypatch):
    rig = _c4(tmp_path, monkeypatch, recovers={"network-latency": True})  # item 16 fails
    result = rig.harness.run_family("C4", rig.harness.global_preflight())
    assert result.outcome is FAULT and rig.store.records("gates") == []


def _gate_inputs(tmp_path, monkeypatch):
    rig = _c4(tmp_path, monkeypatch)
    rig.harness.run_family("C4", rig.harness.global_preflight())
    seeds = rig.store.seeds()
    net = [b for b in seeds if b.fault_id == P.NETWORK]
    up = [b for b in seeds if b.fault_id == P.UPSTREAM]
    return net, up


def _with(b, **changes):
    data = json.loads(b.model_dump_json())
    for k, v in changes.items():
        data[k] = v
    return SeedBundle.model_construct(
        **{
            **dict(b),
            **{k: getattr(SeedBundle.model_validate_json(json.dumps(data)), k) for k in changes},
        }
    )


def _ev(b, **changes):
    """A bundle whose version-2 §12 evidence has ``changes``, its two classes re-derived as the
    collector would (the bundle itself isn't revalidated: the gate reads the evidence)."""
    from safeops.experiment.qualification import continuity as C

    e = json.loads(json.dumps(b.distinctness_evidence))
    failures = changes.pop("failures", None)
    if failures is not None:
        e["failures"] = failures
    e.update(changes)
    f = e["failures"]
    e["delayed"] = C.is_delayed(
        e["complete"], e["postgres_ready_endpoints"], e["gateway_timeout_lines"],
        f["post_alert_count"],
    )  # fmt: skip
    e["unavailable"] = C.is_unavailable(
        e["complete"], e["postgres_ready_endpoints"], f["whole_interval_count"]
    )
    return SeedBundle.model_construct(**{**dict(b), "distinctness_evidence": e})


NO_FAILURES = {
    "pre_alert_count": 0, "post_alert_count": 0, "whole_interval_count": 0,
    "pre_alert_first": None, "pre_alert_last": None, "post_alert_first": None,
    "post_alert_last": None, "examples": [],
}  # fmt: skip


def test_each_of_the_six_conditions(tmp_path, monkeypatch):
    net, up = _gate_inputs(tmp_path, monkeypatch)
    assert all(c["holds"] for c in evaluate_distinctness(net, up))

    def holds(n2, u2):
        return {c["condition"]: c["holds"] for c in evaluate_distinctness(n2, u2)}

    # 1: the mechanisms
    assert not holds(up[:1] + net[1:], up)[1]
    # 2: the Kubernetes states
    assert not holds(net, [_ev(up[0], postgres_ready_endpoints=1)] + up[1:])[2]
    # 3: the application evidence
    assert not holds([_ev(net[0], gateway_timeout_lines=0)] + net[1:], up)[3]
    # 4: both break the steady state (a seed whose verification didn't hold)
    v = json.loads(net[0].fault_verification.model_dump_json())
    v["present"], v["reason"] = False, "absent"
    v["observations"][-1].update(held=False, succeeded=300, value=0.0, server_error_responses=0)
    broken = SeedBundle.model_construct(
        **{
            **dict(net[0]),
            "fault_verification": FaultVerificationV4.model_validate_json(json.dumps(v)),
        }
    )
    assert not holds([broken] + net[1:], up)[4]
    # 5: no valid remediation, the no_action path
    r = SeedBundle.model_construct(**{**dict(up[0]), "remediation": None})
    assert not holds(net, [r] + up[1:])[5]
    # 6: collapse: an upstream seed in the delayed class
    collapsed = _ev(
        up[0], postgres_ready_endpoints=1, gateway_timeout_lines=5, failures=NO_FAILURES
    )
    assert not holds(net, [collapsed] + up[1:])[6]


def test_the_gate_has_no_timing_threshold(tmp_path, monkeypatch):
    net, up = _gate_inputs(tmp_path, monkeypatch)
    before = evaluate_distinctness(net, up)
    slow = []
    for b in net:
        w = json.loads(b.fault_verification_window.model_dump_json())
        w["p95_latency_ms"] = 999999.0
        slow.append(SeedBundle.model_construct(**{**dict(b), "fault_verification_window": w}))
    assert evaluate_distinctness(slow, up) == before
    import inspect as pyinspect

    source = pyinspect.getsource(evaluate_distinctness)
    for word in ("p95", "seconds", "elapsed", "time_to_recovery", "observed_at", "closed_at"):
        assert word not in source


def test_leg_1_needs_297_of_300_after_the_15_s_warm_up(tmp_path, monkeypatch):
    for baseline, outcome in ((297, OK), (296, FAULT)):
        rig = Rig(tmp_path / str(baseline), "db-pool-exhaustion")
        rig.workload.baseline = baseline
        rec = rig.harness.db_pool_leg1(RUN)
        assert rec.outcome is outcome
        assert (rec.delay_ms, rec.warmup_s) == (150, 15)
        assert rec.steady_state.size == 300 and rec.reset_completed is True
        created = [o for o in rig.cluster.sent if o["kind"] == "NetworkChaos"]
        assert created[-1]["spec"]["delay"]["latency"] == "150ms"
        assert rig.workload.calls[:2] == ["start", "steady"]


def test_a_failed_leg_1_stops_c4_before_db_pool(tmp_path, monkeypatch):
    rig = _c4(tmp_path, monkeypatch)
    real = rig.harness.db_pool_leg1

    def failing(run_id, **kw):
        rig.workload.baseline = 250
        try:
            return real(run_id, **kw)
        finally:
            rig.workload.baseline = None

    rig.harness.db_pool_leg1 = failing
    result = rig.harness.run_family("C4", rig.harness.global_preflight())
    assert result.outcome is FAULT and result.stopped_at.startswith("calibration/")
    assert not any(b.fault_id == "db-pool-exhaustion" for b in rig.store.seeds())


@pytest.mark.parametrize(
    "field,value", [("warmup_s", 14.0), ("min_successes", 290), ("recovery_timeout_s", 180)]
)
def test_frozen_workload_values_are_refused_never_adjusted(field, value, tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    rig.workload.settings = dataclasses.replace(rig.workload.settings, **{field: value})
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert b.outcome.outcome is HARNESS and rig.environment.calls == []
    assert rig.harness.db_pool_leg1(RUN).outcome is HARNESS


def test_the_frozen_db_pool_values():
    spec = load_fault_spec("db-pool-exhaustion")
    (variant,) = spec.injection.variants
    assert (variant.max_pool_size, variant.delay_ms) == (1, P.DB_POOL_DELAY_MS) == (1, 150)
    assert (P.LEG1_WARMUP_S, P.LEG1_ATTEMPTS, P.LEG1_MIN_SUCCESSES) == (15, 300, 297)
    assert P.RECOVERY_BUDGET_S == 120


# --- the remediation matrix --------------------------------------------------------------------


def test_each_representative_action_is_a_declared_valid_remediation():
    for fault_id in ALL_FAULTS:
        spec = load_fault_spec(fault_id)
        if fault_id in P.REMEDIATED_FAULTS:
            action = P.representative_action(fault_id)
            owner = {"orders-svc": "orders", "payment-svc": "payment", "db-pool-config": "orders"}
            service = owner.get(action.target.name, action.target.name)
            assert f"{action.type.value}:{service}" in spec.valid_remediations
        else:
            assert spec.valid_remediations == () and fault_id in P.NO_ACTION_EXPECTED
            with pytest.raises(KeyError):
                P.representative_action(fault_id)


def test_the_representative_actions_are_frozen():
    got = {f: P.representative_action(f).model_dump(mode="json") for f in P.REMEDIATED_FAULTS}
    assert got["bad-deployment-config"]["params"] == {"to_revision": 1}
    assert got["memory-limit-low"]["params"] == {
        "container": "inventory",
        "requests": {"memory_mib": 256},
        "limits": {"memory_mib": 512},
    }
    assert got["service-selector-mismatch"]["params"] == {"selector": {"app": "payment"}}
    assert got["replica-count-zero"]["params"] == {"replicas": 2}
    assert got["db-pool-exhaustion"]["params"] == {"max_pool_size": 10}


def test_the_harness_takes_only_the_production_action_executor(tmp_path):
    rig = Rig(tmp_path)
    kw = {k: getattr(rig.harness, k) for k in ("store", "environment", "workload")}
    with pytest.raises(TypeError, match="ActionExecutor"):
        H.QualificationHarness(
            **kw,
            injector=None,
            alerts=None,
            executor=object(),
            effectiveness=None,
            harm=None,
            topology=None,
            reader_context=None,
            runtime_kubectl=None,
            residue=None,
            namespace="testbed",
            pause_image="p",
            source=None,
            rbac_check=None,
            bad_image_preflight=None,
            infrastructure_id=None,
            invalidation=None,
        )


# --- provider-free -------------------------------------------------------------------------------


def test_the_qualification_harness_imports_no_provider_or_agent_code():
    code = (
        "import sys, safeops.experiment.qualification.harness, safeops.cli;"
        "bad = [m for m in sys.modules if m.startswith(('anthropic', 'safeops.models',"
        " 'safeops.agent.loop', 'safeops.agent.parser', 'safeops.gate', 'safeops.features'))];"
        "print(bad)"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_a_qualification_seed_makes_no_provider_request(tmp_path, monkeypatch, offline_guards):
    import safeops.models.adapter as adapter

    def refuse(*a, **k):
        raise AssertionError("M11C is provider-free")

    for name in dir(adapter):
        obj = getattr(adapter, name)
        if isinstance(obj, type) and name.endswith(("Adapter", "Recorder")):
            monkeypatch.setattr(obj, "__init__", refuse)
    _, b = run_seed(tmp_path, monkeypatch, "pod-failure")
    assert b.outcome.outcome is OK


# --- §A4 global preflight -------------------------------------------------------------------------


def test_the_preflight_runs_verify_then_rbac_then_a3(tmp_path):
    rig = Rig(tmp_path)
    pre = rig.harness.global_preflight()
    assert pre.outcome == "pass" and pre.verify_clean and pre.rbac_failures == []
    assert pre.bad_image.status == "PASS" and pre.rbac_sources == [
        "experiment_controller_rbac_expectations",
        "executor_rbac_expectations",
        "reader_rbac_expectations",
    ]


def test_a_dirty_verify_stops_the_preflight_before_rbac(tmp_path):
    rig = Rig(tmp_path)
    rig.environment.pre_clean = False
    pre = rig.harness.global_preflight()
    assert pre.outcome == "environment_stop" and rig.rbac_calls == 0 and pre.bad_image is None


def test_an_rbac_failure_stops_the_preflight_before_a3(tmp_path):
    calls = []
    rig = Rig(tmp_path, rbac=["can-i x"], bad_image=PASS)
    rig.harness.bad_image_preflight = lambda: calls.append(1) or PASS
    pre = rig.harness.global_preflight()
    assert pre.outcome == "environment_stop" and calls == [] and pre.bad_image is None


@pytest.mark.parametrize("status", ["CACHE_PRESENT", "INSPECTION_UNAVAILABLE"])
def test_an_a3_refusal_fails_the_preflight(status, tmp_path):
    rig = Rig(tmp_path, bad_image=ImageCachePreflight(status, (), (), "d"))
    assert rig.harness.global_preflight().outcome == "environment_stop"


def test_the_preflight_composes_bootstraps_three_canonical_expectation_sets(monkeypatch):
    from safeops import bootstrap
    from safeops.cluster import load_cluster_config

    seen = []
    for name in (
        "experiment_controller_rbac_expectations",
        "executor_rbac_expectations",
        "reader_rbac_expectations",
    ):
        row = ("get", f"rows-of-{name}", None, "testbed", True)
        monkeypatch.setattr(bootstrap, name, lambda cfg, *a, row=row: [row])
    monkeypatch.setattr(
        bootstrap,
        "_can_i",
        lambda cfg, verb, resource, sub, ns, service_account="x": seen.append(resource) or True,
    )
    harness = H.build_qualification_harness()
    assert harness.rbac_check() == []
    assert sorted(seen) == sorted(
        f"rows-of-{n}"
        for n in (
            "experiment_controller_rbac_expectations",
            "executor_rbac_expectations",
            "reader_rbac_expectations",
        )
    )
    cfg = load_cluster_config()
    assert harness.pause_image == cfg.chaos_pause_image


def test_the_production_harness_uses_the_safeops_executor_writer():
    from safeops.executor.kubernetes import KubernetesWriterTransport

    harness = H.build_qualification_harness()  # wiring resolves no credential
    assert isinstance(harness.kubectl, H._Lazy) and harness.kubectl._obj is None
    assert isinstance(harness.executor.writer, KubernetesWriterTransport)
    assert harness.effectiveness.workload is harness.workload
    assert harness.injector._workload is harness.workload


# --- persisted state, invalidation and the baseline -----------------------------------------------


def test_a_qualified_family_is_invalidated_by_a_change_to_its_surface(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness
    h.run_family("C1", h.global_preflight())
    rig.source = ("c" * 40, True)
    h.invalidation = lambda old: Invalidation(frozenset({"C1"}), ())
    assert h.state("C1")[0] == INVALIDATED
    h.invalidation = lambda old: Invalidation(frozenset({"C3"}), ())
    assert h.state("C1")[0] == QUALIFIED
    h.invalidation = lambda old: Invalidation(ALL, ())
    assert h.state("C1")[0] == INVALIDATED


def test_another_infrastructure_baseline_invalidates_every_family(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness
    h.run_family("C1", h.global_preflight())
    h.infrastructure_id = lambda: "sha256:" + "c" * 64
    assert h.state("C1")[0] == INVALIDATED


def test_a_review_can_scope_an_amendment_s_family_in(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness
    h.run_family("C1", h.global_preflight())
    rig.source = ("c" * 40, True)
    h.invalidation = lambda old: Invalidation(frozenset(), ())
    assert h.state("C1")[0] == QUALIFIED
    h.review("C2", "C2/x.json", "amendment 0033 changes C1's mechanism", ["C1"])
    assert h.state("C1")[0] == INVALIDATED


def test_an_interrupted_family_run_needs_a_review(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness

    def boom(*a, **kw):
        raise KeyboardInterrupt

    real = h.run_seed
    h.run_seed = boom
    with pytest.raises(KeyboardInterrupt):
        h.run_family("C1", h.global_preflight())
    h.run_seed = real
    state, detail = h.state("C1")
    assert state == STOPPED and "family-run:" in detail


def test_state_is_rebuilt_from_disk_alone(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    rig.harness.run_family("C1", rig.harness.global_preflight())
    fresh = family_rig(tmp_path)
    assert fresh.harness.state("C1")[0] == QUALIFIED
    assert family_state(fresh.store, "C2", commit=COMMIT, infrastructure_id=INFRA)[0] == NOT_STARTED


def test_unpersistable_evidence_stops_the_family(tmp_path, monkeypatch):
    from safeops.experiment.qualification.bundle import BundleWriteError

    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)

    def refuse(b):
        raise BundleWriteError("disk full")

    rig.store.write_seed = refuse
    with pytest.raises(BundleWriteError):
        rig.harness.run_family("C1", rig.harness.global_preflight())
    assert rig.harness.state("C1")[0] == STOPPED


def test_the_unsettled_post_fault_snapshot_is_recorded_and_attribution_still_runs(tmp_path, mp):
    passing_evidence(mp)
    rig = Rig(tmp_path, "pod-failure")
    rig.environment.settled = False
    b = rig.harness.run_seed("C3", "pod-failure", 0, RUN)
    assert b.postfault_settledness.settled is False  # decision 0038's owner amendment
    assert b.attribution.status == "verified" and b.outcome.outcome is OK


# --- adversarial-review fixes (74cd685) -----------------------------------------------------------


def test_an_alert_v4_refuses_is_kept_as_a_harness_defect_not_lost(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    real = rig.harness.alerts.build_alert
    rig.harness.alerts = type("A", (), {})()
    naive = {"fired_at": "2026-12-03T12:00:00"}  # the five fields, but not an aware time
    rig.harness.alerts.build_alert = lambda v: _Alert({**real(v).to_dict(), **naive})
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    assert (b.outcome.outcome, b.outcome.cause) == (HARNESS, "component_invalid")
    assert all(items(b)[n] == "pass" for n in (11, 12, 13, 14)) and b.alert is None
    assert load(rig.store.seed_path(b), SeedBundle) == b


def test_a_bundle_the_harness_can_t_validate_is_kept_and_stops_the_family(tmp_path, mp):
    from safeops.experiment.qualification import bundle as B
    from safeops.experiment.qualification.bundle import BundleWriteError

    passing_evidence(mp)
    rig = family_rig(tmp_path)
    mp.setattr(B, "bundle_problems", lambda b: ["a rule the harness broke"])
    with pytest.raises(BundleWriteError, match="kept at"):
        rig.harness.run_family("C1", rig.harness.global_preflight())
    (kept,) = (rig.store.root / "rejected").glob("*.json")
    assert json.loads(kept.read_text())["fault_id"] == "bad-deployment-config"
    mp.undo()
    passing_evidence(mp)
    assert rig.harness.state("C1")[0] == STOPPED


@pytest.mark.parametrize("where", ["pvc", "residue", "verify"])
def test_an_unreadable_cleanup_verdict_is_an_environment_stop(where, tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    fault_id = "upstream-dependency-failure" if where != "residue" else "network-latency"
    rig = Rig(tmp_path, fault_id)
    if where == "pvc":
        reads = iter([{"name": "data-postgres-0", "uid": "u1", "phase": "Bound"}])

        def pvc(k, ns):
            try:
                return next(reads)
            except StopIteration:
                raise I.InspectionUnavailable("pvc: timed out") from None

        monkeypatch.setattr(I, "pvc_identity", pvc)
    elif where == "residue":

        def broken():
            raise RuntimeError("node unreachable")

        rig.environment._nodes = lambda: type("N", (), {"residue": staticmethod(broken)})()
    else:
        real = rig.environment.verify_clean_state

        def verify():
            if getattr(rig.environment, "post_phase", False):
                raise RuntimeError("api timeout")
            return real()

        rig.environment.verify_clean_state = verify
    b = rig.harness.run_seed(P.family_of(fault_id), fault_id, 0, RUN)
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, "infrastructure_failure")
    assert b.outcome.counts_against_fault is False


def test_a_genuine_pvc_change_still_fails_the_fault(tmp_path, monkeypatch):
    before = {"name": "data-postgres-0", "uid": "u1", "phase": "Bound"}
    after = {"name": "data-postgres-0", "uid": "u2", "phase": "Bound"}
    _, b = run_seed(
        tmp_path, monkeypatch, "upstream-dependency-failure", evidence={"pvc": [before, after]}
    )
    assert b.outcome.outcome is FAULT and b.outcome.counts_against_fault


def _injected_into(pod: str) -> dict:
    records = [{"id": f"testbed/{pod}", "selectorKey": ".", "phase": "Injected"}]
    return {"experiment": {"containerRecords": records}}


def test_leg_3_reads_the_delay_as_chaos_mesh_applied_it(tmp_path, monkeypatch):
    rig, b = run_seed(tmp_path, monkeypatch, "db-pool-exhaustion")
    leg3 = next(c for c in b.per_fault_checks if c.check == P.DB_POOL_LEG_3).evidence
    assert leg3["applied_to"] == ["postgres"] and leg3["delay_still_applied"] is True
    # the delay reached another pod: leg 3 isn't "+ D"
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path / "other", "db-pool-exhaustion")
    rig.cluster.status = _injected_into("orders-6d9f-abcde")
    b = rig.harness.run_seed("C4", "db-pool-exhaustion", 0, RUN)
    assert b.outcome.cause == f"check:{P.DB_POOL_LEG_3}" and b.outcome.outcome is FAULT


def test_an_unreadable_leg_3_delay_is_an_environment_stop(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, "db-pool-exhaustion")
    rig.cluster.status = {}  # not yet reconciled: no evidence either way
    b = rig.harness.run_seed("C4", "db-pool-exhaustion", 0, RUN)
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, "infrastructure_failure")


@pytest.mark.parametrize("status", [{}, "other"])
def test_leg_1_never_passes_without_the_delay_on_postgres(status, tmp_path):
    rig = Rig(tmp_path, "db-pool-exhaustion")
    rig.cluster.status = _injected_into("orders-6d9f-abcde") if status == "other" else status
    rec = rig.harness.db_pool_leg1(RUN)
    assert rec.outcome is ENV and rec.delay_applied in (None, False)
    assert rig.workload.calls.count("stop") == 1


def test_leg_1_records_the_applied_delay_when_it_passes(tmp_path):
    rec = Rig(tmp_path, "db-pool-exhaustion").harness.db_pool_leg1(RUN)
    assert rec.outcome is OK and rec.delay_applied is True


@pytest.mark.parametrize("cleanup", ["dirty", "raises"])
def test_leg_1_never_passes_on_an_unverified_cleanup(cleanup, tmp_path):
    rig = Rig(tmp_path, "db-pool-exhaustion")
    env = rig.environment
    real_reset = env.reset_environment
    resets = []

    def reset():
        resets.append(1)
        if len(resets) == 2 and cleanup == "raises":
            raise RuntimeError("sweep timed out")
        real_reset()

    env.reset_environment = reset
    real_verify = env.verify_clean_state
    env.verify_clean_state = lambda: (
        type(real_verify())(False, ("NetworkChaos still present",))
        if len(resets) == 2 and cleanup == "dirty"
        else real_verify()
    )
    rec = rig.harness.db_pool_leg1(RUN)
    assert rec.outcome is ENV and rec.cause == "cleanup"


def test_a_leg_1_pass_needs_a_clean_cleanup_in_the_record_too(tmp_path):
    from safeops.experiment.qualification.state import CalibrationRecord

    rec = Rig(tmp_path, "db-pool-exhaustion").harness.db_pool_leg1(RUN)
    data = json.loads(rec.model_dump_json())
    for field, value in (("post_run_clean", False), ("delay_applied", None)):
        with pytest.raises(ValueError, match="leg 1 passes only"):
            CalibrationRecord.model_validate_json(json.dumps({**data, field: value}))


def test_leg_1_stops_a_load_whose_start_response_was_lost(tmp_path):
    rig = Rig(tmp_path, "db-pool-exhaustion")

    def lost():
        rig.workload.calls.append("start")
        raise TimeoutError("control response lost")

    rig.workload.start_workload = lost
    rec = rig.harness.db_pool_leg1(RUN)
    assert rec.outcome is ENV and rig.workload.calls[-1] == "stop"


def test_leg_1_never_stops_someone_else_s_load(tmp_path):
    from safeops.environment.workload import WorkloadGeneratorBusy

    rig = Rig(tmp_path, "db-pool-exhaustion")

    def busy():
        raise WorkloadGeneratorBusy("already running")

    rig.workload.start_workload = busy
    assert rig.harness.db_pool_leg1(RUN).outcome is ENV
    assert "stop" not in rig.workload.calls


def test_a_seed_on_another_commit_than_its_family_run_fails_item_1(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path)
    b = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN, surface="c" * 40)
    assert items(b)[1] == "fail" and b.family_commit == "c" * 40
    assert (b.outcome.outcome, b.outcome.cause) == (HARNESS, "surface_not_clean")
    assert rig.environment.calls == []
    same = rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN, surface=COMMIT)
    assert same.outcome.outcome is OK and items(same)[1] == "pass"


def test_a_commit_mid_family_run_stops_the_family(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness
    real = h.run_seed
    count = []

    def moving(*a, **kw):
        count.append(1)
        if len(count) == 2:
            rig.source = ("d" * 40, True)  # someone committed between seeds
        return real(*a, **kw)

    h.run_seed = moving
    result = h.run_family("C1", h.global_preflight())
    assert result.outcome is HARNESS and len(result.paths) == 2


def test_leg_1_on_another_commit_than_its_family_run_is_refused(tmp_path):
    rig = Rig(tmp_path, "db-pool-exhaustion")
    rec = rig.harness.db_pool_leg1(RUN, surface="c" * 40)
    assert rec.outcome is HARNESS and rec.cause == "surface_not_clean"


def test_status_on_a_dirty_tree_never_reports_qualified(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    rig.harness.run_family("C1", rig.harness.global_preflight())
    rig.source = (None, False)
    assert rig.harness.state("C1")[0] == INVALIDATED


def test_a_family_run_holds_the_testbed_lock_and_releases_it(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    h = rig.harness
    lock = rig.store.root / ".family-run.lock"
    real = h.run_seed
    held = []

    def watching(*a, **kw):
        held.append(lock.exists())
        return real(*a, **kw)

    h.run_seed = watching
    with rig.store.lock():
        with pytest.raises(QualificationRefused, match="holds"):
            h.run_family("C1", h.global_preflight())
    assert h.run_family("C1", h.global_preflight()).outcome is OK
    assert held and all(held) and not lock.exists()


def test_a_lock_left_behind_is_never_broken_by_the_harness(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    rig.store.root.mkdir(parents=True, exist_ok=True)
    (rig.store.root / ".family-run.lock").write_text("pid 1\n")
    with pytest.raises(QualificationRefused, match="remove it only if none is running"):
        rig.harness.run_family("C1", rig.harness.global_preflight())
    assert (rig.store.root / ".family-run.lock").exists()
