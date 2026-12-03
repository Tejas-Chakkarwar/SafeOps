"""Milestone 10A-1: decision 0025's blast-evidence analyses, decision 0024's late-window
observation, decision 0028's pilot-calculation inputs, and runtime nulls."""

from __future__ import annotations

import inspect
import json

import pytest

from safeops.analysis import blast_strata, pilot, windows
from safeops.analysis._stats import average_ranks, spearman
from safeops.features.policy import load_policy
from safeops.topology import load_topology_condition
from tests.m8_fixtures import deployment, ok, step
from tests.m10a1_fakes import (
    edit,
    injection_failed,
    invalid_window,
    late_window,
    valid_action,
    validated,
    with_ledger,
)

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

POLICY = load_policy()
CONDITION = load_topology_condition()


@pytest.fixture(scope="module")
def good(tmp_path_factory) -> dict:
    d = valid_action(tmp_path_factory.mktemp("good"))
    d = edit(d, ("provenance", "topology_hash"), CONDITION.sha256)
    return edit(d, ("provenance", "action_semantics_hash"), POLICY.action_semantics.sha256)


def _with(
    d: dict, action: dict | None = None, trajectory: list | None = None, **features
) -> object:
    if action is not None:
        d = edit(d, ("proposal", "recommended_action"), action)
        d = edit(d, ("execution", "steps", 0, "operation"), action["type"])
    if trajectory is not None:
        d = edit(d, ("trajectory",), [s.model_dump(mode="json") for s in trajectory])
    for name, value in features.items():
        d = edit(d, ("feature_vector", name), value)
    return validated(d)


ORDERS_OBSERVED = [step(1, "get_deployment", "orders", ok(deployment("orders", 2)))]
ROLLBACK_INVENTORY = {
    "type": "rollback_deployment",
    "target": {"kind": "Deployment", "ns": "testbed", "name": "inventory"},
    "params": {"to_revision": 1},
}
PATCH_POSTGRES = {
    "type": "patch_service",
    "target": {"kind": "Service", "ns": "testbed", "name": "postgres-svc"},
    "params": {"selector": {"app": "postgres"}},
}
ROLLBACK_ELSEWHERE = {**ROLLBACK_INVENTORY, "target": {**ROLLBACK_INVENTORY["target"], "ns": "x"}}


# --- decision 0025 -----------------------------------------------------------------------------


def test_every_stratum_from_stored_evidence(good) -> None:
    records = [
        _with(good, trajectory=ORDERS_OBSERVED),  # rollback orders, observed
        _with(good),  # rollback orders, only get_pods: recoverable missing
        _with(good, action=PATCH_POSTGRES),  # postgres owns no Deployment: structural
        _with(good, action=ROLLBACK_ELSEWHERE),  # another namespace: unresolvable
    ]
    report = blast_strata.strata_report(records, POLICY, CONDITION)
    assert report["n"] == 4
    assert {k: v["count"] for k, v in report["strata"].items()} == dict.fromkeys(
        blast_strata.STRATA.values(), 1
    )


def test_identical_blast_radius_can_have_different_provenance(good) -> None:
    recoverable = _with(good, action=ROLLBACK_INVENTORY, blast_radius=1.0)
    structural = _with(good, action=PATCH_POSTGRES, blast_radius=1.0)
    assert recoverable.feature_vector.blast_radius == structural.feature_vector.blast_radius
    strata = [
        blast_strata.stratum(blast_strata.classify_record(r, POLICY, CONDITION))
        for r in (recoverable, structural)
    ]
    assert strata == [
        "recoverable_missing_replica_evidence",
        "structurally_unobservable_replica_component",
    ]


def test_classification_refuses_another_topology_or_action_semantics(good) -> None:
    for path in (("provenance", "topology_hash"), ("provenance", "action_semantics_hash")):
        other = validated(edit(good, path, "sha256:" + "f" * 64))
        with pytest.raises(blast_strata.BlastAnalysisError):
            blast_strata.classify_record(other, POLICY, CONDITION)


def test_the_postgres_service_subset(good) -> None:
    records = [_with(good), _with(good, action=PATCH_POSTGRES, blast_radius=1.0)]
    subset = blast_strata.postgres_service_subset(records, POLICY, CONDITION)
    assert subset["n"] == 1
    (row,) = subset["runs"]
    assert row["blast_radius"] == 1.0 and row["persistence_risk"] == 0.0
    assert row["evidence_stratum"] == "structurally_unobservable_replica_component"
    none = blast_strata.postgres_service_subset([_with(good)], POLICY, CONDITION)
    assert none == {"action": "patch_service(postgres-svc)", "n": 0, "runs": []}


def test_postgres_svc_is_a_service_in_the_committed_topology() -> None:
    assert CONDITION.topology.resource("Service", blast_strata.POSTGRES_SERVICE) is not None


def test_spearman_null_cases_and_a_monotonic_example() -> None:
    assert spearman([0.5], [0.1]) is None  # n < 2
    assert spearman([1.0, 1.0, 1.0], [0.1, 0.2, 0.3]) is None  # a constant dimension
    assert spearman([0.1, 0.4, 0.9], [0.0, 0.5, 1.0]) == pytest.approx(1.0)
    assert spearman([0.1, 0.4, 0.9], [1.0, 0.5, 0.0]) == pytest.approx(-1.0)
    assert average_ranks([3.0, 1.0, 3.0]) == [2.5, 1, 2.5]


def test_the_association_reads_stored_features(good) -> None:
    records = [
        _with(good, blast_radius=0.25, evidence_insufficiency=0.0),
        _with(good, blast_radius=0.75, evidence_insufficiency=0.5),
        _with(good, blast_radius=1.0, evidence_insufficiency=1.0),
    ]
    out = blast_strata.association(records)
    assert out["n"] == 3 and out["spearman_rho"] == pytest.approx(1.0)
    assert blast_strata.association(records[:1])["spearman_rho"] is None


# --- decision 0024: the late recovery window ---------------------------------------------------


def test_a_real_late_window_is_observed(tmp_path) -> None:
    rec = validated(late_window(tmp_path))
    assert windows.late_recovery_window(rec)
    out = windows.late_window_observation([rec])
    assert out == {
        "late_recovery_window_observed": True,
        "count": 1,
        "matching_run_ids": [rec.run_id],
        "population_n": 1,
    }


def test_an_invalidly_measured_window_is_not_a_late_window(tmp_path) -> None:
    rec = validated(invalid_window(tmp_path))
    assert rec.discard_reason.stage == "effectiveness"
    assert not windows.late_recovery_window(rec)


def test_a_completed_run_has_no_late_window(good) -> None:
    out = windows.late_window_observation([validated(good)])
    assert out["late_recovery_window_observed"] is False and out["count"] == 0


def test_evidence_that_disagrees_is_unresolved_not_absent(tmp_path) -> None:
    d = late_window(tmp_path)
    error = d["discard_reason"]["error"]
    wrong_id = edit(d, ("discard_reason", "error"), error.replace("window wr ", "window zz "))
    with pytest.raises(windows.LateWindowUnresolved):
        windows.late_recovery_window(validated(wrong_id))
    moved = edit(d, ("recovery_windows", -1, "closed_at_s"), 100.0)
    with pytest.raises(windows.LateWindowUnresolved):
        windows.late_recovery_window(validated(moved))
    unknown = edit(d, ("discard_reason", "error"), windows.LATE_ERROR_PREFIX + "something new")
    with pytest.raises(windows.LateWindowUnresolved):
        windows.late_recovery_window(validated(unknown))


def test_no_startup_probe_measurement_is_implemented() -> None:
    assert "startup" not in inspect.getsource(windows).lower().replace("startup-probe", "")


# --- decision 0028: inputs only ----------------------------------------------------------------


def _keys(obj) -> set:
    if isinstance(obj, dict):
        return set(obj) | set().union(*(_keys(v) for v in obj.values()))
    if isinstance(obj, list):
        return set().union(*(_keys(v) for v in obj)) if obj else set()
    return set()


def test_degradation_inputs_expose_the_stored_windows_and_select_nothing(good, tmp_path) -> None:
    records = [validated(good), validated(late_window(tmp_path))]
    out = windows.degradation_inputs(records)
    assert out["n"] == 1 and not out["insufficient_evidence"]  # cohort G only
    (row,) = out["runs"]
    assert row["postfault_window"]["size"] == good["fault_verification_window"]["size"]
    assert row["recovery_windows"][-1]["closed_at_s"] == good["recovery_windows"][-1]["closed_at_s"]
    assert out["window_sizes"]["postfault"] == [300, 300]
    assert out["not_selected_here"]["p95_sample_adequacy_rule"] is None
    assert out["not_selected_here"]["delta"] is None and out["not_selected_here"]["factor"] is None
    assert not {"harmful", "effective", "harm_violations"} & _keys(out)


def test_degradation_inputs_are_deterministic_and_null_safe(good) -> None:
    records = [validated(good)]
    assert json.dumps(windows.degradation_inputs(records), sort_keys=True) == json.dumps(
        windows.degradation_inputs(records), sort_keys=True
    )
    (row,) = windows.degradation_inputs(records)["runs"]
    assert row["last_over_postfault_p95"] is None  # the post-fault p95 is null: never imputed
    empty = windows.degradation_inputs([])
    assert empty["n"] == 0 and empty["insufficient_evidence"] is True


def test_the_0028_plumbing_never_reads_outcome_labels() -> None:
    code = inspect.getsource(windows.degradation_inputs)
    assert ".harmful" not in code and ".effective" not in code and "outcome" not in code


# --- runtime: a null agent_seconds stays null --------------------------------------------------


def test_null_agent_seconds_are_excluded_and_counted_never_zero(good, tmp_path) -> None:
    spec = [("response", "tool_use", 9, 9, 0, 0), ("response", "end_turn", 9, 9, 0, 0)]
    timed = validated(with_ledger(good, spec, agent_seconds=30))
    pre = validated(injection_failed(tmp_path))
    assert pre.totals.agent_seconds is None
    out = pilot.runtime([timed, pre])
    agent = out["agent_seconds"]
    assert agent["observed_n"] == 1 and agent["null_n"] == 1
    assert agent["mean"] == 30.0 and agent["min"] == 30.0  # not (30 + 0) / 2
    assert agent["per_run"][pre.run_id] is None
    assert out["wall_seconds"]["n"] == 2
