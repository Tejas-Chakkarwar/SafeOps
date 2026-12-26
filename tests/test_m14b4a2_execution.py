"""M14B-4a-2: do-nothing execution through the real orchestration (DN-OD-1, DN-OD-3; decision 0047
§5,
§6.7 Reading R4, §9, §13, A3, A6, A16.2; docs/decisions/0048 §4-§6).

`DFlow` (m14b4a2_fakes) is a fabricated opened final campaign whose Phase-A block is complete; the
do-nothing service is the real `DoNothingCampaign` with the real do-nothing runner, record writer
and strict validator, B1's committed fold and B2's admission; only cluster-facing behaviour is
faked. Offline: no provider, no cluster."""

from __future__ import annotations

import pytest
from m14b3a_fakes import offline_reader
from m14b3b2a_fakes import other_process_holding, write_marker
from m14b4a2_fakes import DFlow

from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign import oplock
from safeops.experiment.campaign.execution import do_nothing as dn
from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.manifest import ReviewDisposition, StopReason, UnitDisposition
from safeops.experiment.campaign.schedule import Role, do_nothing_positions
from safeops.experiment.campaign.state import Action, Disposition
from tests.test_m14b3b2a_phase_a import Crash, crash_at

DN = do_nothing_positions()
R, T = ReviewDisposition.RESUME, ReviewDisposition.TERMINATE


@pytest.fixture
def flow(tmp_path, monkeypatch) -> DFlow:
    offline_reader(monkeypatch)
    return DFlow(tmp_path)


def restart(flow: DFlow) -> dn.DoNothingCampaign:
    flow.checkpoint = lambda name: None
    flow.dn = flow.dn_service()
    return flow.dn


def stops(flow: DFlow) -> list[dict]:
    return [e for e in flow.events() if e["kind"] == "campaign_stopped"]


def kinds_after(flow: DFlow, seq: int) -> list[str]:
    return [e["kind"] for e in flow.events()[seq:]]


def stored(flow: DFlow, outcome: dict):
    assert outcome["record_path"] == f"do-nothing/{outcome['record_path'].split('/')[1]}"
    path = flow.w.campaign / outcome["record_path"]
    raw = path.read_bytes()
    import hashlib

    assert hashlib.sha256(raw).hexdigest() == outcome["record_sha256"]
    return dr.validate_do_nothing_json(raw.decode())


# --- success and the frozen order --------------------------------------------------------------


def test_one_step_reserves_admits_runs_and_records_the_first_do_nothing_unit(flow) -> None:
    before = len(flow.events())
    report = flow.dn.step()
    assert report.exit is dn.DNExit.ATTEMPTED
    (a,) = report.attempts
    assert (a.position, a.unit, a.attempt_number) == (0, DN[0].unit, 1)
    assert a.admitted is True and a.status == "completed"
    assert kinds_after(flow, before) == [
        "attempt_reserved", "admission_accepted", "attempt_started", "attempt_outcome",
    ]  # fmt: skip
    reserved = flow.dn_reservations()[0]
    assert reserved["role"] == "do_nothing" and reserved["trial_index"] is None
    (outcome,) = flow.dn_outcomes()
    record = stored(flow, outcome)
    assert record.run_id == reserved["run_id"] and record.discarded is False
    assert (record.unit.fault_id, record.unit.fault_seed) == DN[0].unit[:2]
    assert record.effective is True and outcome["reset_verified"] is True
    assert flow.hits == []  # no agent-side component was reached
    assert not (flow.w.campaign / "runs" / f"{reserved['run_id']}.json").exists()


def test_the_run_executes_the_whole_block_in_frozen_order_then_reports_completion(flow) -> None:
    report = flow.dn.run()
    assert report.exit is dn.DNExit.DO_NOTHING_COMPLETE
    assert [a.position for a in report.attempts] == list(range(50))
    assert [a.unit for a in report.attempts] == [p.unit for p in DN]
    state = flow.state()
    assert state.counts[Role.DO_NOTHING].canonical == 50 and state.next().action is Action.CLOSE
    assert len(list(flow.dn_dir().glob("*.json"))) == 50
    assert all(o["status"] == "completed" for o in flow.dn_outcomes())
    assert flow.hits == []


def test_a_fault_that_does_not_recover_is_a_canonical_completed_record(flow) -> None:
    flow.dn_plan("no_recovery")
    flow.dn.step()
    (outcome,) = flow.dn_outcomes()
    assert outcome["status"] == "completed" and outcome["discard"] is None
    record = stored(flow, outcome)
    assert record.effective is False and record.time_to_recovery_s is None
    state = flow.state()
    assert state.canonical_reservation(Role.DO_NOTHING, 0) is not None
    assert state.discard_report(Role.DO_NOTHING)["discarded_attempts"] == 0
    assert stops(flow) == []


def test_effective_comes_from_the_real_effectiveness_verifier_and_windows(flow) -> None:
    flow.dn_plan("real_verifier")
    flow.dn.step()
    record = stored(flow, flow.dn_outcomes()[0])
    assert record.effective is True
    assert record.time_to_recovery_s == record.recovery_windows[-1].closed_at_s
    assert record.recovery_windows[-1].succeeded >= record.steady_state.min_successes


# --- the discard taxonomy, automatic same-unit re-attempts and their evidence -------------------


def test_a_pre_agent_discard_is_retained_and_the_same_unit_is_reattempted(flow) -> None:
    flow.dn_plan("silent", "recovers")
    flow.dn.step()
    first = flow.dn_outcomes()[0]
    assert first["status"] == "discarded"
    assert first["discard"] == {"phase": "pre_agent", "cause": "silent_non_injection"}
    record = stored(flow, first)  # the retained structured evidence of the discard
    assert record.discard_reason.stage == "fault_present" and record.reset_verified is None
    state = flow.state()
    r = state.reservations[flow.dn_reservations()[0]["reservation_id"]]
    assert r.disposition is Disposition.RETRYABLE_DISCARD
    flow.dn.step()
    second = flow.dn_reservations()[1]
    assert (second["position"], second["attempt_number"]) == (0, 2)  # same unit, never a seed swap
    assert flow.dn_outcomes()[1]["status"] == "completed"
    report = flow.state().discard_report(Role.DO_NOTHING)
    assert report["attempts"] == 2 and report["discarded_attempts"] == 1
    assert flow.state().discard_report(Role.PHASE_A)["discarded_attempts"] == 0


def test_the_real_attribution_check_runs_and_a_failure_is_a_pre_agent_discard(flow) -> None:
    """The alert stage as Phase A (DN-OD-2): the runner's own attribution check. The fake snapshots
    show bad-deployment-config's change to orders (conftest), which satisfies the A2 condition of
    bad-deployment-config and db-pool-exhaustion and no other fault's condition."""
    seen = set()
    while True:
        p = flow.state().next().position
        flow.dn_plan("attribution")
        flow.dn.step()
        o = flow.dn_outcomes()[-1]
        record = stored(flow, o)
        if p.fault_id in ("bad-deployment-config", "db-pool-exhaustion"):
            assert o["status"] == "completed" and record.alert is not None
            seen.add("verified")
        else:
            assert o["discard"] == {"phase": "pre_agent", "cause": "attribution_unverified"}
            assert record.alert is None and record.fault_verified is True
            assert record.discard_reason.stage == "alert"
            seen.add("unverified")
            break
    assert "unverified" in seen


def test_an_observation_stage_infrastructure_failure_is_post_agent_and_cleaned_up(flow) -> None:
    flow.dn_plan("measure_fails")
    flow.dn.step()
    o = flow.dn_outcomes()[0]
    assert o["discard"] == {"phase": "post_agent", "cause": "infrastructure_failure"}
    assert o["reset_verified"] is True  # cleaned up first
    record = stored(flow, o)
    assert record.discard_reason.stage == "effectiveness" and record.effective is None
    assert (
        flow.state().reservations[o["reservation_id"]].disposition is Disposition.RETRYABLE_DISCARD
    )


def test_three_discards_exhaust_the_unit_and_stop_for_owner_review(flow) -> None:
    flow.dn_plan("silent", "silent", "silent")
    report = flow.dn.run()
    assert report.exit is dn.DNExit.STOPPED
    assert [a.attempt_number for a in report.attempts] == [1, 2, 3]
    (stop,) = stops(flow)
    assert set(stop["reasons"]) == {
        StopReason.DO_NOTHING_ATTEMPTS_EXHAUSTED.value,
        StopReason.DO_NOTHING_SAME_CAUSE_REPEATED.value,
    }
    assert (stop["role"], stop["position"]) == ("do_nothing", 0)
    assert len(flow.dn_reservations()) == 3  # never a fourth attempt
    assert flow.state().discard_report(Role.PHASE_A)["discarded_attempts"] == 0


def test_pre_run_dirty_uses_the_rebuild_pair_and_the_quarantine_rebuild_discharges_it(flow) -> None:
    flow.dn_plan("dirty", "recovers")
    flow.dn.step()
    o = flow.dn_outcomes()[0]
    assert o["discard"] == {"phase": "pre_agent", "cause": "pre_run_dirty"}
    rebuilt = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert len(rebuilt) == 1 and rebuilt[0]["result"] == "verified"
    assert rebuilt[0]["trigger_reservation_id"] == o["reservation_id"]
    state = flow.state()
    assert state.obligation is None and state.rebuild_necessity_count == 1
    assert flow.rebuilds == 1
    flow.dn.step()
    assert flow.dn_reservations()[1]["cluster_instance"] == "rebuilt-1"


def test_a_second_rebuild_necessity_stops_the_campaign(flow) -> None:
    flow.dn_plan("dirty", "dirty")
    report = flow.dn.run()
    assert report.exit is dn.DNExit.STOPPED
    assert StopReason.SECOND_REBUILD.value in stops(flow)[-1]["reasons"]


def test_a_completed_record_with_a_failed_reset_stays_canonical_and_is_rebuilt(flow) -> None:
    flow.dn_plan("dirty_post")
    flow.dn.step()
    o = flow.dn_outcomes()[0]
    assert o["status"] == "completed" and o["reset_verified"] is False
    assert stored(flow, o).reset_verified is False
    assert flow.state().canonical_reservation(Role.DO_NOTHING, 0) is not None
    assert [e["result"] for e in flow.events() if e["kind"] == "cluster_rebuilt"] == ["verified"]


# --- no-record attempts: never R1 by inference; an immediate unit-specific owner-review STOP ----


@pytest.mark.parametrize("behaviour", ["provenance_fails", "writer_fails"])
def test_a_started_attempt_without_a_record_stops_for_owner_review(flow, behaviour) -> None:
    flow.dn_plan(behaviour)
    report = flow.dn.run()
    assert report.exit is dn.DNExit.STOPPED
    o = flow.dn_outcomes()[0]
    assert o["status"] == "no_record"
    assert o["no_record"] == {"reason": "unknown", "agent_stage_entered": False}
    (stop,) = stops(flow)
    assert stop["reasons"] == [StopReason.NO_RECORD_OWNER_REVIEW.value]
    assert (stop["role"], stop["position"]) == ("do_nothing", 0)
    state = flow.state()
    r = state.reservations[o["reservation_id"]]
    assert r.disposition is Disposition.STOP_NO_RECORD  # never a retryable discard
    assert state.discard_report(Role.DO_NOTHING)["discarded_attempts"] == 0
    assert len(flow.dn_reservations()) == 1  # no automatic retry


def test_the_owner_may_authorize_the_same_unit_again_after_a_no_record(flow) -> None:
    flow.dn_plan("provenance_fails", "recovers")
    flow.dn.run()
    seq = stops(flow)[-1]["seq"]
    flow.dn.review(
        stop_seq=seq, disposition=R, unit_disposition=UnitDisposition.REATTEMPT_SAME_UNIT,
        note="offline",
    )  # fmt: skip
    flow.dn.step()
    second = flow.dn_reservations()[1]
    assert (second["position"], second["attempt_number"]) == (0, 2)
    assert flow.dn_outcomes()[1]["status"] == "completed"


def test_leave_missing_advances_the_block(flow) -> None:
    flow.dn_plan("provenance_fails")
    flow.dn.run()
    seq = stops(flow)[-1]["seq"]
    flow.dn.review(
        stop_seq=seq, disposition=R, unit_disposition=UnitDisposition.LEAVE_MISSING, note="offline"
    )
    flow.dn.step()
    assert flow.dn_reservations()[1]["position"] == 1
    assert flow.state().terminally_missing_positions(Role.DO_NOTHING) == [0]


# --- interruption, crashes and recovery from durable evidence ----------------------------------


def test_an_interrupted_process_is_recovered_as_an_owner_review_no_record(flow) -> None:
    flow.dn_plan("interrupt")
    with pytest.raises(KeyboardInterrupt):
        flow.dn.run()
    assert flow.state().pending() is not None  # started, no outcome
    svc = restart(flow)
    svc.recover()
    o = flow.dn_outcomes()[0]
    assert o["status"] == "no_record" and o["recovered"] is True
    assert o["no_record"] == {"reason": "unknown", "agent_stage_entered": False}
    assert stops(flow)[-1]["reasons"] == [StopReason.NO_RECORD_OWNER_REVIEW.value]


def test_a_crash_after_the_record_was_written_recovers_the_completed_record(flow) -> None:
    flow.checkpoint = crash_at("executed")
    with pytest.raises(Crash):
        flow.dn.step()
    assert flow.dn_outcomes() == []
    svc = restart(flow)
    svc.recover()
    o = flow.dn_outcomes()[0]
    assert o["status"] == "completed" and o["recovered"] is True
    assert stored(flow, o).effective is True
    assert stops(flow) == []


@pytest.mark.parametrize("point", ["reserved", "admitted"])
def test_a_stale_reservation_is_abandoned_never_reused_and_is_no_attempt(flow, point) -> None:
    flow.checkpoint = crash_at(point)
    with pytest.raises(Crash):
        flow.dn.step()
    svc = restart(flow)
    svc.step()
    kinds = [e["kind"] for e in flow.events()]
    assert "reservation_abandoned" in kinds
    state = flow.state()
    assert state.counts[Role.DO_NOTHING].attempts == 1
    assert state.counts[Role.DO_NOTHING].abandoned_reservations == 1
    assert flow.dn_reservations()[1]["attempt_number"] == 1


def test_a_crash_after_the_start_before_the_run_is_an_owner_review_no_record(flow) -> None:
    flow.checkpoint = crash_at("started")
    with pytest.raises(Crash):
        flow.dn.step()
    restart(flow).recover()
    o = flow.dn_outcomes()[0]
    assert o["status"] == "no_record" and o["no_record"]["reason"] == "unknown"


def test_a_crash_after_the_outcome_settles_on_restart(flow) -> None:
    flow.dn_plan("dirty")
    flow.checkpoint = crash_at("outcome")
    with pytest.raises(Crash):
        flow.dn.step()
    assert [e for e in flow.events() if e["kind"] == "cluster_rebuilt"] == []
    restart(flow).recover()
    rebuilt = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert len(rebuilt) == 1 and rebuilt[0]["result"] == "verified"
    assert flow.rebuilds == 1  # re-verified on restart, never rebuilt again (A19.6)


# --- admission, accounting, provider -----------------------------------------------------------


def test_a_do_nothing_admission_refusal_is_condition_6_only_and_no_attempt(flow) -> None:
    flow.evidence_override = {"platform": {
        "kubernetes_version": "v1.37.0", "kind_version": "v0.33.0", "chaos_mesh_version": "9.9.9",
    }}  # fmt: skip
    report = flow.dn.run()
    assert report.exit is dn.DNExit.STOPPED
    assert report.attempts[0].admitted is False
    refused = [e for e in flow.events() if e["kind"] == "admission_refused"]
    assert refused[0]["check"] == "c6-freeze-or-provenance"
    assert stops(flow)[-1]["reasons"] == [StopReason.FREEZE_OR_PROVENANCE_MISMATCH.value]
    assert flow.state().counts[Role.DO_NOTHING].attempts == 0
    assert flow.dn_runners == []  # no runner was built for a refused reservation


def test_the_do_nothing_admission_carries_no_provider_section(flow, monkeypatch) -> None:
    seen = []
    real = dn.admit

    def spy(*a, **k):
        seen.append((k["evidence"].get("provider"), k["capacity_proofs"]))
        return real(*a, **k)

    monkeypatch.setattr(dn, "admit", spy)
    flow.dn.step()
    assert seen == [(None, ())]


def test_do_nothing_attempts_have_no_accounting_and_no_provider_evidence(flow) -> None:
    flow.dn_plan("recovers", "no_recovery", "silent", "recovers")
    for _ in range(4):
        flow.dn.step()
    ids = {e["reservation_id"] for e in flow.dn_reservations()}
    accounted = [e for e in flow.events() if e["kind"] == "attempt_accounted"]
    assert not any(e["reservation_id"] in ids for e in accounted)
    assert len(accounted) == 250  # the fabricated Phase-A ledger, untouched
    for rid in ids:
        adir = flow.w.campaign / "attempts" / rid
        assert not (adir / "agent-stage.json").exists()
        assert (
            not any(p.name.startswith("calls") for p in adir.rglob("*")) if adir.exists() else True
        )
        assert not (adir / "no-v4-record").exists()
    for runner in flow.dn_runners:
        assert runner.runner.records.runs_dir.name == "no-v4-record"


# --- the block's place: after Phase A, under the one campaign lock ------------------------------


def test_the_do_nothing_service_refuses_before_phase_a_is_complete(tmp_path, monkeypatch) -> None:
    offline_reader(monkeypatch)
    flow = DFlow(tmp_path, phase_a=249)
    raw = flow.raw()
    with pytest.raises(pa.PhaseARefused, match="Phase A"):
        flow.dn.run()
    assert flow.raw() == raw and flow.dn_runners == []


def test_a_held_campaign_lock_refuses_and_writes_nothing(flow) -> None:
    raw = flow.raw()
    with other_process_holding(flow.w.campaign):
        with pytest.raises(oplock.OperationLocked):
            flow.dn.run()
    assert flow.raw() == raw


def test_the_run_holds_exactly_the_campaign_lock(flow) -> None:
    held = []
    factory = flow.dn_runner_factory

    def spy(wiring):
        held.append(oplock.held())
        return factory(wiring)

    flow.dn = flow.dn_service()
    flow.dn.lifecycle._factory = spy
    flow.dn.step()
    assert len(held) == 1 and len(held[0]) == 1 and held[0][0][0] == oplock.CAMPAIGN


def test_an_unattributed_worker_quarantine_marker_blocks_before_any_reservation(flow) -> None:
    write_marker(flow.marker, "a foreign quarantine")
    before = len(flow.dn_reservations())
    report = flow.dn.run()
    assert report.exit is dn.DNExit.WORKER_QUARANTINED
    assert len(flow.dn_reservations()) == before


def test_termination_ends_the_block(flow) -> None:
    flow.dn_plan("provenance_fails")
    flow.dn.run()
    flow.dn.review(
        stop_seq=stops(flow)[-1]["seq"], disposition=T,
        unit_disposition=UnitDisposition.LEAVE_MISSING, note="offline",
    )  # fmt: skip
    assert flow.dn.run().exit is dn.DNExit.TERMINATED


def test_status_is_read_only_on_the_do_nothing_service(flow) -> None:
    flow.dn.step()
    raw = flow.raw()
    status = flow.dn.status()
    assert flow.raw() == raw
    assert status["next"] == "reserve" and status["next_position"] == 1  # do-nothing position 1
