"""M14B-4a-2: the do-nothing record family, its strict validator and its write-once writer
(docs/decisions/0048 §3; DN-OD-2; decision 0047 §5, A6; CLAUDE.md's evidence-consistency invariant).

Every positive record here is built by the real writer from synthetic run data (the M9B-2 fakes'
injection, verification, snapshots, clock readings and recovery windows); every negative one is a
positive record with exactly one contradiction introduced, which the strict validator must refuse.
Offline: no provider, no cluster."""

from __future__ import annotations

import copy
import json
import os
import stat
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from safeops.enums import RunStage
from safeops.environment.manager import CleanStateResult
from safeops.experiment import schema as sc
from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign.execution import do_nothing as dn
from safeops.experiment.records import Discard
from safeops.faults.alerts import AlertGenerator
from safeops.verify.effectiveness import EffectivenessResult
from tests.conftest import FakeEnvironment, FakeInjector, FakeWorkload, clock_reading
from tests.m14b3a_fakes import FinalProvenance
from tests.test_m5_records import NOT_RECOVERED, RECOVERED, recovery_window

RUN = str(uuid.UUID(int=0x4A2, version=4))
T0 = datetime(2027, 2, 1, 12, 0, 0, tzinfo=UTC)
CLEAN = CleanStateResult(True, ())
DIRTY = CleanStateResult(False, ("Deployment/orders: drift",))


def data(*, fault_id="bad-deployment-config", seed=0, effective=RECOVERED, windows=None, upto=None):
    """The do-nothing runner's data for a run that got through every stage (or stopped before
    `upto`, a RunStage), exactly as it accumulates it."""
    env, wl, inj = FakeEnvironment(), FakeWorkload(), FakeInjector()
    fault = inj.inject(fault_id, seed, run_id=RUN)
    verification = inj.verify_fault_present(fault)
    if windows is None:
        windows = (
            [recovery_window(300, effective.time_to_recovery_s)]
            if effective.effective
            else [recovery_window(0, 32.5), recovery_window(0, 65.0), recovery_window(0, 97.5)]
        )
    prefault = env.capture_snapshot()
    postfault = env.capture_settled_snapshot()
    d = {
        "run_id": RUN,
        "fault_id": fault_id,
        "fault_seed": seed,
        "started_at": T0,
        "provenance": FinalProvenance(is_pilot_run=False).collect(),
        "pre_clean": CLEAN,
        "clock_before_load": clock_reading(),
        "steady_state": wl.verify_steady_state(),
        "prefault": prefault,
        "fault": fault,
        "fault_verification": verification,
        "postfault": postfault,
        "alert": AlertGenerator(namespace="testbed").build_alert(verification),
        "stabilized": True,
        "postaction": env.capture_snapshot(),
        "recovery_windows": list(windows),
        "effective": effective,
        "clock_after_measurements": clock_reading(offset_s=1),
        "post_clean": CLEAN,
    }
    if upto is not None:
        produced = {
            RunStage.CLOCK_BEFORE_LOAD: ("clock_before_load",),
            RunStage.STEADY_STATE: ("steady_state",),
            RunStage.PREFAULT_SNAPSHOT: ("prefault",),
            RunStage.INJECT: ("fault",),
            RunStage.VERIFY_FAULT_PRESENT: ("fault_verification",),
            RunStage.POSTFAULT_SNAPSHOT: ("postfault",),
            RunStage.ALERT: ("alert",),
            RunStage.STABILIZATION: ("stabilized",),
            RunStage.POSTACTION_SNAPSHOT: ("postaction",),
            RunStage.EFFECTIVENESS: ("recovery_windows", "effective"),
            RunStage.CLOCK_AFTER_MEASUREMENTS: ("clock_after_measurements",),
        }
        order = list(dr.DN_STAGES)
        for stage in order[order.index(upto) :]:
            for key in produced.get(stage, ()):
                d.pop(key, None)
        d.pop("post_clean", None)
    return d


def writer(tmp_path):
    return dn.DoNothingRecordWriter(
        tmp_path / "do-nothing", clock=lambda: T0 + timedelta(minutes=5)
    )


def built(tmp_path, *, discard=None, **kw) -> dict:
    return writer(tmp_path).build(**data(**kw), discard=discard, wall_seconds=300.0)


def text(record: dict) -> str:
    return json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + "\n"


def problems(record: dict) -> list[str]:
    """The cross-field problems of a record whose shape is valid (an assertion-friendly check)."""
    return dr.record_problems(dr.DoNothingRecord.model_validate_json(text(record)))


def refused(record: dict, match: str | None = None) -> None:
    with pytest.raises(dr.DoNothingRecordError, match=match):
        dr.validate_do_nothing_json(text(record))


# --- the family and its shape -------------------------------------------------------------------


def test_a_completed_effective_record_validates(tmp_path) -> None:
    r = dr.validate_do_nothing_json(text(built(tmp_path)))
    assert (r.format, r.format_version, r.role) == (dr.FORMAT, 1, "do_nothing")
    assert r.unit.fault_id == "bad-deployment-config" and r.unit.fault_seed == 0
    assert r.effective is True and r.time_to_recovery_s == 32.5
    assert r.discarded is False and r.discard_reason is None
    assert r.reset_verified is True and r.model_calls == []
    assert r.provenance.is_pilot_run is False
    assert r.alert is not None and r.alert.alert_name == "WorkloadDegradation"


def test_a_fault_that_does_not_recover_is_a_completed_record_never_a_discard(tmp_path) -> None:
    r = dr.validate_do_nothing_json(text(built(tmp_path, effective=NOT_RECOVERED)))
    assert r.discarded is False and r.effective is False and r.time_to_recovery_s is None
    assert len(r.recovery_windows) == 3


def test_the_family_is_outside_the_phase_a_schema_versions(tmp_path) -> None:
    record = built(tmp_path)
    assert "schema_version" not in record
    with pytest.raises(sc.RecordValidationError):
        sc.validate_record_json(text(record))  # the V1-V4 grammar never reads it
    assert dr.FORMAT not in {str(v) for v in sc.SCHEMA_VERSIONS}


def test_a_phase_a_record_is_not_a_do_nothing_record(tmp_path) -> None:
    v4 = {"schema_version": 4, "run_id": RUN, "phase": "A"}
    refused(v4)


def test_the_record_has_no_agent_side_field(tmp_path) -> None:
    record = built(tmp_path)
    for name in (
        "harm", "harmful", "outcome", "trajectory", "proposal", "proposal_status", "feature_vector",
        "gate", "shadow_gates", "execution", "action_attempted", "in_cohort_g", "phase",
        "schema_version", "totals",
    ):  # fmt: skip
        assert name not in record, name
    assert set(record) == set(dr.FIELDS)


@pytest.mark.parametrize("key", ["extra", "trajectory", "harm"])
def test_an_unknown_key_is_refused(tmp_path, key) -> None:
    refused({**built(tmp_path), key: None})


@pytest.mark.parametrize("key", ["effective", "reset_verified", "model_calls", "discard_reason"])
def test_a_missing_key_is_refused(tmp_path, key) -> None:
    record = built(tmp_path)
    del record[key]
    refused(record)


def test_non_standard_json_is_refused(tmp_path) -> None:
    bad = text(built(tmp_path)).replace('"wall_seconds": 300.0', '"wall_seconds": NaN')
    with pytest.raises(dr.DoNothingRecordError):
        dr.validate_do_nothing_json(bad)


def test_is_pilot_run_must_be_false(tmp_path) -> None:
    record = built(tmp_path)
    record["provenance"]["is_pilot_run"] = True
    refused(record, "is_pilot_run")


@pytest.mark.parametrize("calls", [[{"call_index": 0}], [None], [1]])
def test_a_do_nothing_record_makes_no_provider_call(tmp_path, calls) -> None:
    record = built(tmp_path)
    record["model_calls"] = calls
    refused(record)


def test_a_non_canonical_run_id_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    record["run_id"] = RUN.upper()
    refused(record)


def test_the_unit_has_no_trial_index(tmp_path) -> None:
    record = built(tmp_path)
    record["unit"]["trial_index"] = 0
    refused(record)


def test_a_wall_clock_step_never_rejects_a_record(tmp_path) -> None:
    """Decision 0017 §6, as the V1-V4 family: finalized_at before started_at (a wall-clock step) is
    kept and flagged later, never rejected."""
    record = built(tmp_path)
    record["finalized_at"] = "2027-01-01T00:00:00Z"
    assert dr.validate_do_nothing_json(text(record)).run_id == RUN


# --- invariant 2: effective vs the recovery windows ---------------------------------------------


def test_effective_true_without_a_recovering_window_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    record["recovery_windows"][-1]["succeeded"] = 0
    record["recovery_windows"][-1]["success_rate"] = 0.0
    refused(record, "min_successes")


def test_effective_false_with_a_recovering_window_is_refused(tmp_path) -> None:
    record = built(tmp_path, effective=NOT_RECOVERED)
    last = record["recovery_windows"][-1]
    last["succeeded"], last["success_rate"] = 300, 1.0
    refused(record, "min_successes")


def test_effective_without_windows_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    record["recovery_windows"] = []
    refused(record, "recovery windows")


def test_time_to_recovery_must_be_the_recovering_windows_close(tmp_path) -> None:
    record = built(tmp_path)
    record["time_to_recovery_s"] = 99.0
    refused(record, "closed_at_s")


def test_effective_and_time_to_recovery_agree(tmp_path) -> None:
    record = built(tmp_path)
    record["time_to_recovery_s"] = None
    refused(record, "time_to_recovery_s")
    record = built(tmp_path, effective=NOT_RECOVERED)
    record["time_to_recovery_s"] = 97.5
    refused(record, "time_to_recovery_s")


def test_measurement_continued_after_a_recovering_window_is_refused(tmp_path) -> None:
    record = built(
        tmp_path,
        effective=EffectivenessResult(True, 65.0),
        windows=[recovery_window(300, 32.5), recovery_window(300, 65.0)],
    )
    refused(record, "recovered, yet measurement continued")


def test_windows_out_of_order_are_refused(tmp_path) -> None:
    record = built(
        tmp_path,
        effective=NOT_RECOVERED,
        windows=[recovery_window(0, 65.0), recovery_window(0, 32.5), recovery_window(0, 97.5)],
    )
    refused(record, "closed before")


def test_a_window_of_another_size_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    w = record["recovery_windows"][-1]
    w["size"] = w["scheduled"] = 200
    w["succeeded"], w["success_rate"] = 200, 1.0
    refused(record, "size")


def test_a_completed_record_has_its_effectiveness_verdict(tmp_path) -> None:
    record = built(tmp_path)
    record["effective"] = None
    record["time_to_recovery_s"] = None
    refused(record)


# --- invariant 3: discarded / discard reason vs the execution stage -----------------------------


def _discard(stage: RunStage, cause: str) -> Discard:
    return Discard(stage, cause, f"synthetic {cause}")


def test_a_pre_run_dirty_discard_validates(tmp_path) -> None:
    d = writer(tmp_path).build(
        run_id=RUN,
        fault_id="bad-deployment-config",
        fault_seed=0,
        started_at=T0,
        provenance=FinalProvenance(is_pilot_run=False).collect(),
        pre_clean=DIRTY,
        discard=_discard(RunStage.PRE_RUN_CLEAN_STATE, "pre_run_dirty"),
        wall_seconds=1.0,
    )
    r = dr.validate_do_nothing_json(text(d))
    assert (r.discard_reason.phase, r.discard_reason.cause) == ("pre_agent", "pre_run_dirty")
    assert r.clean_state_verified is False and r.reset_verified is None
    assert r.post_run_clean_state is None and r.steady_state is None


@pytest.mark.parametrize(
    ("stage", "cause"),
    [
        (RunStage.CLOCK_BEFORE_LOAD, "infrastructure_failure"),
        (RunStage.START_WORKLOAD, "workload_generator_busy"),
        (RunStage.STEADY_STATE_BASELINE, "no_steady_state"),
        (RunStage.INJECT, "injection_failed"),
        (RunStage.VERIFY_FAULT_PRESENT, "detection_unmeasurable"),
        (RunStage.ALERT, "attribution_unverified"),
        (RunStage.ALERT, "infrastructure_failure"),
    ],
)
def test_pre_agent_discards_at_their_stage_validate(tmp_path, stage, cause) -> None:
    d = data(upto=stage)
    if stage is RunStage.STEADY_STATE_BASELINE:
        d["steady_state"] = FakeWorkload().verify_steady_state()
    r = dr.validate_do_nothing_json(
        text(writer(tmp_path).build(**d, discard=_discard(stage, cause), wall_seconds=300.0))
    )
    assert r.discard_reason.phase == "pre_agent" and r.reset_verified is None


def test_a_silent_non_injection_discard_validates(tmp_path) -> None:
    d = data(upto=RunStage.FAULT_PRESENT)
    inj = FakeInjector(present=False)
    d["fault_verification"] = inj.verify_fault_present(d["fault"])
    r = dr.validate_do_nothing_json(
        text(
            writer(tmp_path).build(
                **d,
                discard=_discard(RunStage.FAULT_PRESENT, "silent_non_injection"),
                wall_seconds=300.0,
            )
        )
    )
    assert r.fault_verified is False and r.fault_verification_window is None


@pytest.mark.parametrize(
    "stage",
    [
        RunStage.STABILIZATION,
        RunStage.POSTACTION_SNAPSHOT,
        RunStage.EFFECTIVENESS,
        RunStage.CLOCK_AFTER_MEASUREMENTS,
    ],
)
def test_an_observation_stage_infrastructure_failure_is_post_agent(tmp_path, stage) -> None:
    d = data(upto=stage)
    d["post_clean"] = CLEAN
    r = dr.validate_do_nothing_json(
        text(
            writer(tmp_path).build(
                **d, discard=_discard(stage, "infrastructure_failure"), wall_seconds=300.0
            )
        )
    )
    assert (r.discard_reason.phase, r.discard_reason.cause) == (
        "post_agent",
        "infrastructure_failure",
    )
    assert r.reset_verified is True


def test_windows_measured_before_a_failing_verifier_are_kept(tmp_path) -> None:
    d = data(upto=RunStage.EFFECTIVENESS)
    d["recovery_windows"] = [recovery_window(0, 32.5)]
    d["post_clean"] = CLEAN
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.EFFECTIVENESS, "infrastructure_failure"), wall_seconds=300.0
    )
    assert problems(record) == []
    r = dr.validate_do_nothing_json(text(record))
    assert len(r.recovery_windows) == 1 and r.effective is None


@pytest.mark.parametrize(
    "stage",
    [
        RunStage.RUNTIME_CONTEXT, RunStage.AGENT, RunStage.PARSE, RunStage.ROUTE_PROPOSAL,
        RunStage.EXTRACT, RunStage.SHADOW_GATES, RunStage.GATE, RunStage.ROUTE_GATE,
        RunStage.EXECUTE, RunStage.EXECUTED_ACTION, RunStage.HARM,
    ],
)  # fmt: skip
def test_a_stage_the_do_nothing_run_never_traverses_is_refused(tmp_path, stage) -> None:
    record = built(tmp_path)
    record["discarded"] = True
    record["discard_reason"] = {
        "stage": stage.value,
        "phase": sc.stage_phase(stage),
        "cause": "infrastructure_failure",
        "error": "x",
    }
    refused(record)


@pytest.mark.parametrize("cause", ["provider_failure", "operator_abort", "not_implemented"])
def test_agent_only_causes_never_occur(tmp_path, cause) -> None:
    d = data(upto=RunStage.STABILIZATION)
    d["post_clean"] = CLEAN
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.STABILIZATION, "infrastructure_failure"), wall_seconds=300.0
    )
    record["discard_reason"]["cause"] = cause
    refused(record)


def test_the_phase_must_be_the_stages_phase(tmp_path) -> None:
    d = data(upto=RunStage.STABILIZATION)
    d["post_clean"] = CLEAN
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.STABILIZATION, "infrastructure_failure"), wall_seconds=300.0
    )
    record["discard_reason"]["phase"] = "pre_agent"
    refused(record, "phase")


def test_a_specific_cause_at_another_stage_is_refused(tmp_path) -> None:
    d = data(upto=RunStage.INJECT)
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.INJECT, "injection_failed"), wall_seconds=300.0
    )
    record["discard_reason"]["cause"] = "no_steady_state"
    refused(record, "cause")


def test_discarded_and_discard_reason_agree(tmp_path) -> None:
    rule = "discarded is true exactly when discard_reason is set"
    record = built(tmp_path)
    record["discarded"] = True
    assert rule in problems(record)  # the B-1 verdict rule fires too; this one must as well
    refused(record, rule)
    d = data(upto=RunStage.INJECT)
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.INJECT, "injection_failed"), wall_seconds=300.0
    )
    record["discarded"] = False
    assert rule in problems(record)
    refused(record)


def test_a_value_from_the_discard_stage_or_later_is_refused(tmp_path) -> None:
    """Isolated: a later stage's value on an observation-stage discard that no other rule reads."""
    d = data(upto=RunStage.STABILIZATION)
    d["post_clean"] = CLEAN
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.STABILIZATION, "infrastructure_failure"), wall_seconds=300.0
    )
    record["post_observation_snapshot_hash"] = built(tmp_path)["post_observation_snapshot_hash"]
    assert problems(record) == [
        "post_observation_snapshot_hash is present although stage postaction_snapshot never"
        " completed"
    ]
    record["post_observation_snapshot_hash"] = None
    record["stabilization_timed_out"] = False  # produced at the discard stage itself
    assert problems(record) == [
        "stabilization_timed_out is present although stage stabilization never completed"
    ]


def test_a_value_from_the_discard_stage_or_later_is_refused_with_its_relations(tmp_path) -> None:
    d = data(upto=RunStage.INJECT)
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.INJECT, "injection_failed"), wall_seconds=300.0
    )
    complete = built(tmp_path)
    record["fault"] = complete["fault"]  # produced at the discard stage itself
    refused(record, "fault")
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.INJECT, "injection_failed"), wall_seconds=300.0
    )
    record["alert"] = complete["alert"]  # produced later
    refused(record)


def test_a_value_from_before_the_discard_stage_must_be_present(tmp_path) -> None:
    d = data(upto=RunStage.ALERT)
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.ALERT, "attribution_unverified"), wall_seconds=300.0
    )
    record["prefault_snapshot_hash"] = None
    refused(record, "prefault_snapshot_hash")


def test_a_completed_record_has_every_stages_value(tmp_path) -> None:
    record = built(tmp_path)
    record["post_observation_snapshot_hash"] = None
    refused(record, "post_observation_snapshot_hash")


def test_an_attribution_discard_follows_a_verification_that_held(tmp_path) -> None:
    d = data(upto=RunStage.ALERT)
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.ALERT, "attribution_unverified"), wall_seconds=300.0
    )
    v = record["fault_verification"]
    v["present"], v["reason"] = False, "absent"
    o = v["observations"][-1]
    o.update(held=False, value=0.0, succeeded=o["attempts"], server_error_responses=0)
    record["fault_verified"] = False
    record["fault_verification_window"] = None
    assert problems(record) == ["attribution_unverified needs a fault verification that held"]


# --- invariant 4: reset claims vs the clean-state evidence --------------------------------------


def test_reset_verified_must_match_the_post_run_clean_state(tmp_path) -> None:
    record = built(tmp_path)
    record["reset_verified"] = False
    refused(record, "reset_verified")


def test_a_dirty_post_run_clean_state_is_reset_verified_false(tmp_path) -> None:
    d = data()
    d["post_clean"] = DIRTY
    r = dr.validate_do_nothing_json(
        text(writer(tmp_path).build(**d, discard=None, wall_seconds=300.0))
    )
    assert r.reset_verified is False and r.post_run_clean_state.problem_count == 1
    record = writer(tmp_path).build(**d, discard=None, wall_seconds=300.0)
    record["reset_verified"] = True
    refused(record, "reset_verified")


def test_clean_must_agree_with_the_problem_count(tmp_path) -> None:
    record = built(tmp_path)
    record["post_run_clean_state"]["problem_count"] = 2
    refused(record, "problem_count")
    # isolated: "not clean" with no problem, reset_verified kept equal to it
    record = built(tmp_path)
    record["post_run_clean_state"]["clean"] = False
    record["reset_verified"] = False
    refused(record, "clean is False with problem_count 0")


def test_clean_state_verified_must_match_the_pre_run_evidence(tmp_path) -> None:
    record = built(tmp_path)
    record["clean_state_verified"] = False
    refused(record, "clean_state_verified")


def test_a_pre_agent_discard_runs_no_post_run_reset(tmp_path) -> None:
    d = data(upto=RunStage.INJECT)
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.INJECT, "injection_failed"), wall_seconds=300.0
    )
    record["reset_verified"] = True
    record["post_run_clean_state"] = {"clean": True, "problem_count": 0, "problems": []}
    refused(record, "reset")


def test_a_post_agent_discard_and_a_completed_record_ran_the_reset(tmp_path) -> None:
    record = built(tmp_path)
    record["reset_verified"] = None
    record["post_run_clean_state"] = None
    refused(record, "reset")


def test_a_pre_run_dirty_discard_measured_nothing(tmp_path) -> None:
    d = writer(tmp_path).build(
        run_id=RUN,
        fault_id="bad-deployment-config",
        fault_seed=0,
        started_at=T0,
        provenance=FinalProvenance(is_pilot_run=False).collect(),
        pre_clean=DIRTY,
        discard=_discard(RunStage.PRE_RUN_CLEAN_STATE, "pre_run_dirty"),
        wall_seconds=1.0,
    )
    d["clean_state_verified"] = True
    d["pre_run_clean_state"] = {"clean": True, "problem_count": 0, "problems": []}
    refused(d, "pre_run_dirty")


def test_problems_are_bounded(tmp_path) -> None:
    d = data()
    d["post_clean"] = CleanStateResult(False, tuple(f"p{i}" + "x" * 900 for i in range(30)))
    record = writer(tmp_path).build(**d, discard=None, wall_seconds=300.0)
    evidence = record["post_run_clean_state"]
    assert evidence["problem_count"] == 30
    assert len(evidence["problems"]) == dr.MAX_PROBLEMS
    assert all(len(p) <= dr.MAX_PROBLEM_CHARS for p in evidence["problems"])
    dr.validate_do_nothing_json(text(record))
    evidence["problems"].append("one too many")
    refused(record)


# --- invariants 5 and 6: fault, verification, alert, clocks -------------------------------------


def test_provenance_fault_backends_equal_the_fault_backends(tmp_path) -> None:
    record = built(tmp_path)  # bad-deployment-config runs on the Kubernetes API backend
    assert record["fault"]["backends"] != [{"name": "chaos-mesh", "version": "2.8.8"}]
    record["provenance"]["fault_backends"] = [{"name": "chaos-mesh", "version": "2.8.8"}]
    refused(record, "fault_backends")


def test_fault_verified_agrees_with_the_verification(tmp_path) -> None:
    record = built(tmp_path)
    record["fault_verified"] = False
    refused(record, "fault_verified")


def test_an_alert_needs_a_verification_that_held(tmp_path) -> None:
    """Only the alert rule fires: a completed record whose stored verification did not hold."""
    record = built(tmp_path)
    v = record["fault_verification"]
    v["present"], v["reason"] = False, "absent"
    o = v["observations"][-1]
    o.update(held=False, value=0.0, succeeded=o["attempts"], server_error_responses=0)
    record["fault_verified"] = False
    record["fault_verification_window"] = None
    assert problems(record) == [
        "an alert exists although the symptom was not verified to hold",
        "a completed record cannot follow silent non-injection",
    ]
    refused(record, "alert")


def test_the_clock_change_is_derived_from_both_readings(tmp_path) -> None:
    record = built(tmp_path)
    record["clock_change"]["change_s"] = 1234.0
    refused(record, "clock_change")
    record = built(tmp_path)
    record["clock_change"] = None
    refused(record, "clock_change")


def test_the_held_window_is_the_held_observations_measurement(tmp_path) -> None:
    record = built(tmp_path)
    record["fault_verification_window"]["succeeded"] = 7
    record["fault_verification_window"]["success_rate"] = 7 / 300
    refused(record)


# --- the writer: write-once, reload, rejected kept ----------------------------------------------


def test_finalize_writes_once_read_only_and_reloads(tmp_path) -> None:
    w = writer(tmp_path)
    path = w.finalize(**data(), discard=None, wall_seconds=300.0)
    assert path == tmp_path / "do-nothing" / f"{RUN}.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o444
    raw, record = dr.read_do_nothing_record(tmp_path, RUN)
    assert raw == path.read_bytes() and record.run_id == RUN
    assert dr.record_relpath(RUN) == f"do-nothing/{RUN}.json"
    assert not any(p.name.startswith(".") for p in (tmp_path / "do-nothing").iterdir())


def test_an_existing_record_is_never_overwritten(tmp_path) -> None:
    w = writer(tmp_path)
    path = w.finalize(**data(), discard=None, wall_seconds=300.0)
    before = path.read_bytes()
    with pytest.raises(dn.DoNothingWriteError, match="never overwritten"):
        w.finalize(**data(effective=NOT_RECOVERED), discard=None, wall_seconds=300.0)
    assert path.read_bytes() == before


def test_an_invalid_record_is_never_installed_and_is_kept_under_rejected(tmp_path) -> None:
    d = data()
    d["post_clean"] = CleanStateResult(True, ("contradiction: clean with a problem",))
    with pytest.raises(dn.DoNothingWriteError):
        writer(tmp_path).finalize(**d, discard=None, wall_seconds=300.0)
    assert not (tmp_path / "do-nothing" / f"{RUN}.json").exists()
    assert (tmp_path / "do-nothing" / "rejected" / f"{RUN}.json").is_file()


def test_the_writer_refuses_an_injection_that_contradicts_its_spec(tmp_path) -> None:
    d = data()
    d["fault_seed"] = 1  # the injection was of seed 0
    with pytest.raises(dn.DoNothingWriteError, match="0034"):
        writer(tmp_path).finalize(**d, discard=None, wall_seconds=300.0)
    assert not (tmp_path / "do-nothing" / f"{RUN}.json").exists()


def test_the_writer_refuses_unknown_fields(tmp_path) -> None:
    with pytest.raises(TypeError):
        writer(tmp_path).build(**data(), discard=None, wall_seconds=1.0, trajectory=[])


def test_a_record_whose_file_name_is_another_run_is_refused(tmp_path) -> None:
    w = writer(tmp_path)
    path = w.finalize(**data(), discard=None, wall_seconds=300.0)
    other = str(uuid.UUID(int=0x4A3, version=4))
    os.link(path, path.with_name(f"{other}.json"))
    with pytest.raises(dr.DoNothingRecordError):
        dr.read_do_nothing_record(tmp_path, other)


def test_reading_refuses_a_symlink_and_a_missing_record(tmp_path) -> None:
    w = writer(tmp_path)
    path = w.finalize(**data(), discard=None, wall_seconds=300.0)
    other = str(uuid.UUID(int=0x4A4, version=4))
    path.with_name(f"{other}.json").symlink_to(path)
    with pytest.raises((dr.DoNothingRecordError, OSError)):
        dr.read_do_nothing_record(tmp_path, other)
    with pytest.raises((dr.DoNothingRecordError, OSError)):
        dr.read_do_nothing_record(tmp_path, str(uuid.UUID(int=0x4A5, version=4)))


def test_round_trip_is_byte_stable(tmp_path) -> None:
    record = built(tmp_path)
    again = dr.validate_do_nothing_json(text(copy.deepcopy(record)))
    assert json.loads(text(record))["run_id"] == again.run_id


# --- B-1 repair: the V4 evidence rules the first validator omitted (review 21-findings.md B-1;
# implementation evidence s30/01-v4-rule-audit-matrix.md). The first five are the reviewer's own
# contradictory records (s03 probes P1-P5): each must now be refused, with exactly its problem.


def _shifted(stamp: str, hours: int) -> str:
    t = datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(hours=hours)
    return t.isoformat().replace("+00:00", "Z")


def test_b1_p1_an_alert_target_other_than_the_verified_symptoms_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    target = record["fault_verification"]["symptom"]["target_service"]
    assert record["alert"]["target_service"] == target
    record["alert"]["target_service"] = "gateway" if target != "gateway" else "inventory"
    assert problems(record) == [
        "the alert's name, target or symptom differs from the verified symptom"
    ]
    refused(record, "verified symptom")


def test_b1_p2_an_alert_fired_at_other_than_the_first_held_observation_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    held = [o for o in record["fault_verification"]["observations"] if o["held"]][0]
    assert record["alert"]["fired_at"] == held["observed_at"]
    record["alert"]["fired_at"] = _shifted(record["alert"]["fired_at"], 3)
    assert problems(record) == ["alert.fired_at is not the first held observation's observed_at"]
    refused(record, "fired_at")


def test_b1_p3_a_settled_post_fault_state_with_last_changes_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    record["postfault_settledness"]["settled"] = True
    record["postfault_settledness"]["last_changes"] = ["Deployment/orders changed"]
    assert problems(record) == ["a settled post-fault state can't report last changes"]
    refused(record, "last changes")


def test_b1_p4_silent_non_injection_after_a_verification_that_held_is_refused(tmp_path) -> None:
    d = data(upto=RunStage.FAULT_PRESENT)
    assert d["fault_verification"].present is True
    record = writer(tmp_path).build(
        **d, discard=_discard(RunStage.FAULT_PRESENT, "silent_non_injection"), wall_seconds=300.0
    )
    assert problems(record) == ["silent_non_injection needs a fault_verification that did not hold"]
    refused(record, "silent_non_injection")


def test_b1_p5_a_recovery_window_closing_after_wall_seconds_is_refused(tmp_path) -> None:
    record = built(tmp_path)
    assert record["recovery_windows"][-1]["closed_at_s"] == 32.5
    record["wall_seconds"] = 1.0
    assert problems(record) == [
        "a recovery window closes after wall_seconds, but verification is inside the run"
    ]
    refused(record, "wall_seconds")


def test_b1_a_window_closing_exactly_at_wall_seconds_is_kept(tmp_path) -> None:
    record = built(tmp_path)
    record["wall_seconds"] = record["recovery_windows"][-1]["closed_at_s"]
    assert problems(record) == []


def test_b1_a_discarded_record_carries_no_effective_verdict(tmp_path) -> None:
    """V4: a discarded run has no outcome (effective is unmeasured), however far it got. The
    writer drops the verdict on a discard, and a stored one is refused."""
    d = data(upto=RunStage.CLOCK_AFTER_MEASUREMENTS)
    d["post_clean"] = CLEAN
    assert d["effective"].effective is True  # the verifier did return a verdict
    record = writer(tmp_path).build(
        **d,
        discard=_discard(RunStage.CLOCK_AFTER_MEASUREMENTS, "infrastructure_failure"),
        wall_seconds=300.0,
    )
    assert record["effective"] is None and record["time_to_recovery_s"] is None
    assert record["recovery_windows"]  # the measured windows stay as evidence
    assert problems(record) == []
    record["effective"], record["time_to_recovery_s"] = True, 32.5
    assert problems(record) == ["a discarded record has no effective verdict (unmeasured)"]
    refused(record, "no effective verdict")


def test_b1_a_completed_record_must_have_passed_its_baseline(tmp_path) -> None:
    record = built(tmp_path)
    ss = record["steady_state"]
    ss["succeeded"] = ss["min_successes"] - 1
    ss["success_rate"] = ss["succeeded"] / ss["size"]
    assert "a completed record must have passed its steady-state baseline" in problems(record)
    refused(record, "steady-state baseline")


def test_b1_a_completed_record_cannot_follow_silent_non_injection(tmp_path) -> None:
    record = built(tmp_path)
    v = record["fault_verification"]
    v["present"], v["reason"] = False, "absent"
    o = v["observations"][-1]
    o.update(held=False, value=0.0, succeeded=o["attempts"], server_error_responses=0)
    record["fault_verified"] = False
    record["fault_verification_window"] = None
    record["alert"] = None
    assert "a completed record cannot follow silent non-injection" in problems(record)
    refused(record, "silent non-injection")
