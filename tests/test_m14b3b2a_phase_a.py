"""M14B-3b-2a: the Phase-A library orchestration, attempt lifecycle, STOP/review/reconcile, the
runner quarantine under campaign verification, restart reconstruction and the library-level
adverse matrix (decision 0047 §6, §7, §8, §9, §12, §13, §16; A3, A4, A8, A11, A15-A19).

Offline: a fabricated opened final campaign (the B2/B3a/B3b-1 fakes), the production runner over
the in-process SDK transport with fake environment, workload and injector, or a scripted runner
for no-record cases; every cluster reader and every rebuild is fake. No provider, no cluster, no
Docker, no sleep."""

from __future__ import annotations

import inspect
from datetime import timedelta
from pathlib import Path

import pytest
from m14b2_fakes import IMAGES, NOW, credentials, stamp
from m14b3a_fakes import offline_reader
from m14b3b2a_fakes import PFlow, other_process_holding

from safeops.environment.manager import EnvironmentManager
from safeops.experiment.campaign import oplock
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.evidence import CAPACITY_FILENAME
from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.execution import quarantine as qu
from safeops.experiment.campaign.execution import wiring as wi
from safeops.experiment.campaign.execution.rebuild import CampaignRebuild
from safeops.experiment.campaign.manifest import (
    Accounting,
    ReviewDisposition,
    UnitDisposition,
)
from safeops.experiment.campaign.schedule import (
    PRIMARY_DOMAIN,
    Role,
    phase_a_positions,
    schedule_sha256,
)

R, T = ReviewDisposition.RESUME, ReviewDisposition.TERMINATE
LEAVE, AGAIN = UnitDisposition.LEAVE_MISSING, UnitDisposition.REATTEMPT_SAME_UNIT
PLAN = phase_a_positions()
COMMITTED = "ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc"


class Crash(BaseException):
    """A simulated process death at a named point."""


def crash_at(name: str):
    def checkpoint(point: str) -> None:
        if point == name:
            raise Crash(point)

    return checkpoint


@pytest.fixture
def flow(tmp_path, monkeypatch) -> PFlow:
    offline_reader(monkeypatch)
    return PFlow(tmp_path)


def restart(flow: PFlow) -> pa.PhaseACampaign:
    """A new process: a new service, nothing in memory carried over."""
    flow.checkpoint = lambda name: None
    flow.svc = flow.service()
    return flow.svc


def outcomes(flow: PFlow) -> list[dict]:
    return [e for e in flow.events() if e["kind"] == "attempt_outcome"]


def reservations(flow: PFlow) -> list[dict]:
    return [e for e in flow.events() if e["kind"] == "attempt_reserved"]


def stops(flow: PFlow) -> list[dict]:
    return [e for e in flow.events() if e["kind"] == "campaign_stopped"]


def last_stop(flow: PFlow) -> dict:
    return stops(flow)[-1]


def review(flow: PFlow, disposition=R, unit=None, note="offline review"):
    return flow.svc.review(
        stop_seq=last_stop(flow)["seq"], disposition=disposition, unit_disposition=unit, note=note
    )


def reconcile(flow: PFlow, rid: str, amount: str | None = "0.01") -> None:
    result = (
        rc.ReconciliationResult.RECONCILED
        if amount is not None
        else rc.ReconciliationResult.UNRESOLVED
    )
    flow.svc.reconcile(
        rc.Reconciliation(
            attempt_id=rid,
            role=rc.ReconciliationRole.PHASE_A,
            result=result,
            amount_usd=amount,
            source_category="billing_record",
            reference="provider console usage page",
            recorded_at=stamp(flow.wall()),
        )
    )


class Backend:
    """B3b-1's physical rebuild seam over the flow's fake cluster. As BootstrapRebuildBackend runs
    EnvironmentManager.quarantine_and_rebuild, it writes the worker's marker first and removes it
    once the rebuilt cluster is clean (kept on a physical failure or a dirty result)."""

    def __init__(self, flow: PFlow) -> None:
        self.flow = flow
        self.mutations = 0

    def rebuild(self) -> None:
        from m14b3b2a_fakes import write_marker

        self.mutations += 1
        write_marker(self.flow.marker, "M14 campaign rebuild (0047 A19.6)")
        self.flow.physical(None)
        if self.flow.observe_override.get("bootstrap_clean", True):
            self.flow.marker.unlink()

    def observe(self) -> rb.RebuildObservation:
        return self.flow.verifier().observe()


def campaign_rebuild(flow: PFlow, backend=None, **kw) -> CampaignRebuild:
    return CampaignRebuild(
        campaign_dir=flow.w.campaign,
        repo_root=flow.w.root,
        backend=backend or Backend(flow),
        topology_sha256=flow.w.surface["config/topology.yaml"],
        qualification_run_ids=frozenset({flow.qrid}),
        clock=flow.wall,
        **kw,
    )


# --- step 6: the committed schedule, next-position authority and routing -------------------------


def test_the_first_attempt_is_the_committed_schedules_position_0(flow) -> None:
    assert PRIMARY_DOMAIN == "safeops-m14-primary-order-v1"
    assert schedule_sha256(Role.PHASE_A) == COMMITTED
    opened = flow.events()[0]
    assert opened["phase_a_schedule_sha256"] == COMMITTED
    report = flow.svc.step()
    (a,) = report.attempts
    (res,) = reservations(flow)
    assert (res["position"], res["fault_id"], res["fault_seed"], res["trial_index"]) == (
        0,
        *PLAN[0].unit,
    )
    assert res["attempt_number"] == 1 and a.unit == PLAN[0].unit
    assert res["cluster_instance"] == flow.cluster  # the live reader's observation
    import json

    record = json.loads((flow.w.campaign / "runs" / f"{a.run_id}.json").read_text())
    unit = record["unit"]
    assert (unit["fault_id"], unit["fault_seed"], unit["trial_index"]) == PLAN[0].unit


def test_canonical_records_follow_the_committed_order(flow) -> None:
    for _ in range(4):
        flow.svc.step()
    got = [
        (r["position"], (r["fault_id"], r["fault_seed"], r["trial_index"]))
        for r in reservations(flow)
    ]
    assert got == [(p.position, p.unit) for p in PLAN[:4]]
    s = flow.state()
    assert [s.canonical_reservation(Role.PHASE_A, i).run_id for i in range(4)] == [
        r["run_id"] for r in reservations(flow)
    ]
    assert s.next_position(Role.PHASE_A) == PLAN[4]


def test_no_operation_accepts_a_unit_position_run_id_or_override() -> None:
    forbidden = {
        "fault",
        "fault_id",
        "seed",
        "fault_seed",
        "trial",
        "trial_index",
        "position",
        "run_id",
        "reservation_id",
        "is_pilot_run",
        "freeze_sha256",
        "qualification_run_ids",
        "force",
        "override",
        "unit",
        "schedule",
    }
    for name in ("run", "step", "recover", "review", "reconcile", "status", "__init__"):
        params = set(inspect.signature(getattr(pa.PhaseACampaign, name)).parameters)
        assert not params & forbidden, (name, params & forbidden)


def test_a_phase_a_record_routes_to_campaign_runs_with_false(flow) -> None:
    import json

    (a,) = flow.svc.step().attempts
    path = flow.w.campaign / "runs" / f"{a.run_id}.json"
    record = json.loads(path.read_text())
    assert record["provenance"]["is_pilot_run"] is False
    assert record["run_id"] == a.run_id
    (o,) = outcomes(flow)
    assert o["record_path"] == f"runs/{a.run_id}.json" and o["status"] == "completed"
    assert flow.state().canonical_reservation(Role.PHASE_A, 0).run_id == a.run_id


def test_a_pilot_path_runner_is_refused_before_anything_starts(flow) -> None:
    real = flow.runner_factory

    def pilot(wiring):
        r = real(wiring)
        r.records.provenance.is_pilot_run = True
        return r

    flow.runner_factory = pilot
    flow.svc = flow.service()
    with pytest.raises(wi.WiringError, match="final record path"):
        flow.svc.step()
    assert "attempt_started" not in flow.kinds()
    flow.runner_factory = real
    restart(flow).step()  # the stale acceptance is abandoned; admission is evaluated afresh
    assert flow.kinds().count("reservation_abandoned") == 1
    assert flow.state().counts[Role.PHASE_A].attempts == 1


def test_a_runner_routed_to_other_storage_is_refused(flow, tmp_path) -> None:
    real = flow.runner_factory

    def elsewhere(wiring):
        r = real(wiring)
        r.records.runs_dir = tmp_path / "elsewhere"
        return r

    flow.runner_factory = elsewhere
    flow.svc = flow.service()
    with pytest.raises(wi.WiringError, match="own record directory"):
        flow.svc.step()
    assert "attempt_started" not in flow.kinds()


def test_a_runner_whose_quarantine_bypasses_the_campaign_seam_is_refused(flow) -> None:
    real = flow.runner_factory

    def bypass(wiring):
        r = real(wiring)
        r.environment._rebuild = None
        return r

    flow.runner_factory = bypass
    flow.svc = flow.service()
    with pytest.raises(wi.WiringError, match="campaign seam"):
        flow.svc.step()
    assert "attempt_started" not in flow.kinds()


def test_a_forged_record_at_the_reserved_path_is_not_an_outcome(flow) -> None:
    """A pilot record, or another run's, at the reserved path never becomes Phase-A ownership."""
    import json

    (a,) = flow.svc.step().attempts
    good = json.loads((flow.w.campaign / "runs" / f"{a.run_id}.json").read_text())
    flow.plan("pre_agent_no_record")
    nxt_run = []
    real_new_id = flow.new_id

    def spy() -> str:
        value = real_new_id()
        nxt_run.append(value)
        return value

    flow.new_id = spy
    flow.svc = flow.service()

    def forge(point: str) -> None:
        if point == "started":
            forged = dict(good, run_id=nxt_run[1])
            forged["provenance"] = dict(good["provenance"], is_pilot_run=True)
            (flow.w.campaign / "runs" / f"{nxt_run[1]}.json").write_text(json.dumps(forged))

    flow.checkpoint = forge
    flow.svc.step()
    o = outcomes(flow)[-1]
    assert o["status"] == "no_record" and o["record_path"] is None


def test_a_qualification_run_id_is_never_a_phase_a_reservation(flow) -> None:
    ids = iter([flow.qrid, flow.qrid])
    flow.new_id = lambda: next(ids)
    flow.svc = flow.service()
    before = flow.raw()
    with pytest.raises(pa.PhaseARefused, match="qualification run"):
        flow.svc.step()
    assert flow.raw() == before


def test_the_production_runner_routes_quarantine_through_the_campaign_seam(flow) -> None:
    """campaign_runner: B3a's final_runner, with the environment rebuilt from the same bound
    topology and cluster configuration and its rebuild seam set to the attempt's. Construction
    contacts nothing."""
    conditions = wi.ProcessConditions()
    bound = conditions.bound()
    q = qu.QuarantineAttempt(flow.verifier(), reservation_id="x", state=flow.state())
    wiring = pa.PhaseAWiring(
        run_id="00000000-0000-4000-8000-000000000001",
        records_dir=flow.w.campaign / "runs",
        audit_root=flow.tmp / "audit",
        agent_factory=lambda *a: None,
        quarantine=q,
    )
    runner = pa.campaign_runner(conditions, wiring)
    env = runner.environment
    assert isinstance(env, EnvironmentManager) and env._rebuild == q.rebuild and q.env is env
    assert env._topology is bound.condition.topology and env._cfg is bound.cluster
    assert runner.records.provenance.is_pilot_run is False


# --- step 7: the attempt lifecycle, STOP/review, reconciliation ----------------------------------


def test_a_legitimate_pre_agent_discard_is_retried_automatically_on_the_same_unit(flow) -> None:
    flow.plan("attribution", "complete")
    flow.svc.step()
    flow.svc.step()
    a, b = reservations(flow)
    assert (a["position"], a["attempt_number"]) == (0, 1) and (
        b["position"],
        b["attempt_number"],
    ) == (0, 2)
    assert outcomes(flow)[0]["discard"] == {"phase": "pre_agent", "cause": "attribution_unverified"}
    assert flow.state().counts[Role.PHASE_A].discarded_attempts == 1 and not stops(flow)


def test_three_attempts_then_attempts_exhausted_and_only_leave_missing(flow) -> None:
    flow.plan("attribution", "attribution", "attribution")
    report = flow.svc.run()
    assert report.exit is pa.Exit.STOPPED and len(report.attempts) == 3
    assert last_stop(flow)["reasons"] == ["attempts_exhausted", "same_cause_repeated"]
    assert (last_stop(flow)["role"], last_stop(flow)["position"]) == ("phase_a", 0)
    with pytest.raises(pa.PhaseARefused, match="all 3 attempts"):
        review(flow, R, AGAIN)
    with pytest.raises(pa.PhaseARefused, match="unit disposition"):
        review(flow, R, None)
    review(flow, R, LEAVE)
    flow.svc.step()
    assert reservations(flow)[-1]["position"] == 1  # never a fourth attempt, never another seed
    assert flow.state().terminally_missing_positions(Role.PHASE_A) == [0]


def test_a_provider_failure_is_retried_automatically_once_reconciled(flow) -> None:
    flow.plan("provider", "complete")
    flow.svc.step()
    o = outcomes(flow)[0]
    assert o["discard"] == {"phase": "post_agent", "cause": "provider_failure"}
    r = flow.state().reservations[o["reservation_id"]]
    assert r.accounting is Accounting.UNRECONCILED and not stops(flow)  # O1: never a false $0
    reconcile(flow, o["reservation_id"], "0.01")
    flow.svc.step()
    assert [x["attempt_number"] for x in reservations(flow)] == [1, 2]  # automatic, same unit
    assert {x["position"] for x in reservations(flow)} == {0}


def test_a_post_agent_infrastructure_discard_stops_for_review(flow) -> None:
    flow.plan("bad_request")
    report = flow.svc.run()
    assert report.exit is pa.Exit.STOPPED
    assert outcomes(flow)[0]["discard"] == {
        "phase": "post_agent",
        "cause": "infrastructure_failure",
    }
    assert "post_agent_unretryable" in last_stop(flow)["reasons"]


def test_a_post_agent_no_record_stops_and_is_never_retried_automatically(flow) -> None:
    flow.plan("post_agent_no_record")
    report = flow.svc.run()
    assert report.exit is pa.Exit.STOPPED and len(report.attempts) == 1
    (o,) = outcomes(flow)
    assert o["no_record"] == {"reason": "unknown", "agent_stage_entered": True}
    s = flow.state()
    c = s.counts[Role.PHASE_A]
    assert (c.attempts, c.discarded_attempts, c.post_agent_no_record) == (1, 0, 1)
    assert not c.by_cause
    assert last_stop(flow)["reasons"] == ["post_agent_unretryable"]
    assert s.reservations[o["reservation_id"]].accounting is Accounting.UNRECONCILED
    assert flow.svc.run().attempts == ()  # nothing launched while the STOP is unresolved


def test_reattempt_same_unit_after_reconciliation_runs_the_exact_unit_next(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    rid = outcomes(flow)[0]["reservation_id"]
    reconcile(flow, rid, "0.02")
    before = flow.kinds()
    review(flow, R, AGAIN)
    assert flow.kinds() == [*before, "owner_review"]  # the review executes nothing
    s = flow.state()
    assert s.authorized and s.next().position == PLAN[0] and s.next().attempt_number == 2
    flow.svc.step()
    last = reservations(flow)[-1]
    assert (last["position"], last["attempt_number"]) == (0, 2)
    assert s.counts[Role.PHASE_A].attempts == 1  # history kept, never reset


def test_a_non_r1_pre_agent_no_record_stops_with_zero_cost(flow) -> None:
    flow.plan("pre_agent_no_record")
    flow.svc.run()
    (o,) = outcomes(flow)
    assert o["no_record"] == {"reason": "unknown", "agent_stage_entered": False}
    c = flow.state().counts[Role.PHASE_A]
    assert (c.attempts, c.discarded_attempts, c.owner_review_no_record) == (1, 0, 1)
    assert last_stop(flow)["reasons"] == ["no_record_owner_review"]
    r = flow.state().reservations[o["reservation_id"]]
    assert (r.accounting, r.cost_usd) == (Accounting.RECONCILED, "0")


def test_pre_run_dirty_quarantines_rebuilds_verified_and_retries_the_unit(flow) -> None:
    flow.plan("dirty", "complete")
    flow.svc.step()
    s = flow.state()
    assert outcomes(flow)[0]["discard"] == {"phase": "pre_agent", "cause": "pre_run_dirty"}
    (rebuilt,) = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert rebuilt == {**rebuilt, "result": "verified", "cluster_instance": "rebuilt-1"}
    assert rebuilt["trigger_reservation_id"] == outcomes(flow)[0]["reservation_id"]
    assert s.obligation is None and s.rebuild_necessity_count == 1 and flow.rebuilds == 1
    assert s.cluster_instance == "rebuilt-1"
    flow.svc.step()
    assert reservations(flow)[-1]["attempt_number"] == 2


def test_a_failed_runner_quarantine_is_a_failed_rebuild_and_halts(flow) -> None:
    flow.plan("dirty")
    flow.fail_physical = True
    report = flow.svc.run()
    assert report.exit is pa.Exit.STOPPED
    (rebuilt,) = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert rebuilt["result"] == "failed" and rebuilt["cluster_instance"] is None
    assert "quarantine_rebuild_failed" in last_stop(flow)["reasons"]
    s = flow.state()
    assert s.obligation is not None  # a failed rebuild discharges nothing (A16.2)
    with pytest.raises(rb.NoRebuildAuthority):
        campaign_rebuild(flow).run()  # A17.1: never retried before the owner's resume
    review(flow, R)
    assert flow.svc.run().exit is pa.Exit.REBUILD_REQUIRED  # the operator runs `rebuild`
    flow.fail_physical = False
    out = campaign_rebuild(flow).run()
    assert out.result.value == "verified"
    flow.svc.step()
    assert reservations(flow)[-1]["attempt_number"] == 2


def test_quarantine_verification_failure_is_a_failed_rebuild(flow) -> None:
    """The campaign image-lock check at the runner's rebuild (0022 §3 check 1): a running image
    at another digest fails the rebuild, though the physical rebuild itself succeeded."""
    flow.plan("dirty")
    flow.observe_override["images"] = {**IMAGES, next(iter(IMAGES)): "sha256:" + "9" * 64}
    flow.svc.run()
    (rebuilt,) = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert rebuilt["result"] == "failed" and flow.rebuilds == 1


def test_a_completed_run_whose_cleanup_fails_stays_canonical_and_rebuilds(flow) -> None:
    flow.plan("dirty_post", "complete")
    flow.svc.step()
    (o,) = outcomes(flow)
    assert o["status"] == "completed" and o["reset_verified"] is False
    s = flow.state()
    assert s.canonical_reservation(Role.PHASE_A, 0) is not None
    assert [e["result"] for e in flow.events() if e["kind"] == "cluster_rebuilt"] == ["verified"]
    assert s.rebuild_necessity_count == 1 and s.obligation is None


def test_a_second_rebuild_necessity_stops_the_campaign(flow) -> None:
    flow.plan("dirty", "dirty_post")
    flow.svc.run()
    assert "second_rebuild" in last_stop(flow)["reasons"]
    assert flow.state().rebuild_necessity_count == 2


def test_terminate_ends_all_scientific_progression(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    reconcile(flow, outcomes(flow)[0]["reservation_id"], "0.02")
    review(flow, T, LEAVE)
    before = flow.raw()
    assert flow.svc.run().exit is pa.Exit.TERMINATED
    assert restart(flow).run().exit is pa.Exit.TERMINATED  # finality survives restart
    with pytest.raises(rb.NoRebuildAuthority):
        campaign_rebuild(flow).run()
    with pytest.raises(pa.PhaseARefused):
        review(flow, R)
    assert flow.raw() == before


def test_terminate_with_reattempt_is_invalid(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    with pytest.raises(pa.PhaseARefused, match="terminate cannot"):
        review(flow, T, AGAIN)


def test_one_review_resolves_exactly_one_stop(flow) -> None:
    flow.plan("dirty", "dirty_post")
    flow.svc.run()  # a condition-4 STOP
    first = last_stop(flow)
    flow.svc.review(stop_seq=first["seq"], disposition=R, unit_disposition=None, note="ok")
    with pytest.raises(pa.PhaseARefused):
        flow.svc.review(stop_seq=first["seq"], disposition=R, unit_disposition=None, note="again")
    with pytest.raises(pa.PhaseARefused):
        flow.svc.review(stop_seq=10_000, disposition=R, unit_disposition=None, note="future")


def test_an_unreconciled_attempt_blocks_admission_until_reconciled(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    review(flow, R, AGAIN)  # resumed, but the attempt's accounting is still UNRECONCILED
    report = flow.svc.step()
    (a,) = report.attempts
    assert not a.admitted
    assert last_stop(flow)["reasons"] == ["admission_or_budget"]
    assert "[ledger] attempt_unreconciled" in last_stop(flow)["detail"]
    assert flow.state().counts[Role.PHASE_A].attempts == 1  # a refusal is no attempt (A3)


def test_an_unresolved_reconciliation_exhausts_the_cap(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    reconcile(flow, outcomes(flow)[0]["reservation_id"], None)
    review(flow, R, AGAIN)
    (a,) = flow.svc.step().attempts
    assert not a.admitted and last_stop(flow)["reasons"] == ["admission_or_budget"]


def test_a_cost_overrun_stops_once_and_reconciliation_never_duplicates_it(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    rid = outcomes(flow)[0]["reservation_id"]
    reconcile(flow, rid, "0.30")
    overrun = [s for s in stops(flow) if s["reasons"] == ["admission_or_budget"]]
    assert len(overrun) == 1
    with pytest.raises(pa.PhaseARefused):
        reconcile(flow, rid, "0.40")  # final accounting: no second reconciliation or STOP
    assert len([s for s in stops(flow) if s["reasons"] == ["admission_or_budget"]]) == 1


def test_conflicting_reconciliation_evidence_is_refused(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    rid = outcomes(flow)[0]["reservation_id"]
    evidence = flow.w.campaign / rc.CAMPAIGN_RECONCILIATIONS / f"{rid}.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_bytes(b"{}")  # foreign evidence already retained for this attempt
    raw = flow.raw()
    # M14B-3b-2b-2 RV-F1 (owner ruling): corrupt or unverifiable retained evidence is an
    # integrity failure (exit 16), not a plain refusal; nothing is written either way.
    with pytest.raises(rc.RetainedReconciliationUnverifiable):
        reconcile(flow, rid, "0.02")
    assert flow.state().reservations[rid].accounting is Accounting.UNRECONCILED
    assert flow.raw() == raw and evidence.read_bytes() == b"{}"


def test_a_condition_5_refusal_stops_without_an_attempt(flow) -> None:
    from m14b2_fakes import capacity_proof

    (flow.w.campaign / CAPACITY_FILENAME).write_bytes(capacity_proof(amount="59.99"))
    (a,) = flow.svc.step().attempts
    assert not a.admitted and last_stop(flow)["reasons"] == ["admission_or_budget"]
    assert flow.state().counts[Role.PHASE_A].attempts == 0 and flow.servers == []


def test_a_condition_6_refusal_stops_without_an_attempt(flow) -> None:
    flow.evidence_override["source"] = {"commit": "b" * 40, "tree_clean": True}
    (a,) = flow.svc.step().attempts
    assert not a.admitted and last_stop(flow)["reasons"] == ["freeze_or_provenance_mismatch"]
    assert flow.state().counts[Role.PHASE_A].attempts == 0 and flow.runners == []


def test_the_first_phase_a_credential_rule_switches_only_at_the_first_start(flow) -> None:
    flow.hours_left = 20  # valid, but under the first Phase-A 24 hours
    (a,) = flow.svc.step().attempts
    assert not a.admitted
    assert "cluster_credential_under_24_hours" in last_stop(flow)["detail"]
    review(flow, R)
    flow.hours_left = 30
    flow.checkpoint = crash_at("admitted")  # an accepted admission, then the process dies
    with pytest.raises(Crash):
        flow.svc.step()
    flow.hours_left = 20
    restart(flow)
    (b,) = flow.svc.step().attempts  # the stale acceptance never switched the rule
    assert not b.admitted and "cluster_credential_under_24_hours" in last_stop(flow)["detail"]
    review(flow, R)
    flow.hours_left = 30
    flow.svc.step()
    assert flow.state().phase_a_attempt_started
    flow.hours_left = 20
    restart(flow)  # after the first retained attempt_started: valid and unexpired suffices
    (c,) = flow.svc.step().attempts
    assert c.admitted


def test_a_credential_stop_rebuild_through_b3b1_authority(flow) -> None:
    flow.evidence_override["cluster_credentials"] = credentials(hours_left=-1)
    flow.svc.step()
    stop = last_stop(flow)
    assert stop["reasons"] == ["freeze_or_provenance_mismatch"]
    out = campaign_rebuild(flow).run()  # B3b-1: binding consumes the STOP's one-shot authority
    assert out.result.value == "verified"
    assert stop["seq"] in rb.consumed_stops(rb.read_bindings(flow.w.campaign))
    assert flow.svc.run().exit is pa.Exit.STOPPED  # rebuilding never resolves a STOP
    del flow.evidence_override["cluster_credentials"]
    review(flow, R)
    (a,) = flow.svc.step().attempts
    assert a.admitted


def test_n3_a_verified_rebuild_leaves_the_credential_stop_stale_and_unresolved(flow) -> None:
    """N-3 through B3b-1, unchanged: after the verified rebuild the still-unresolved credential
    STOP is in refreshed_stops, authorizes nothing more, and still needs its review. (While any
    STOP is unresolved no attempt runs, so a runner quarantine can never precede that review.)"""
    flow.evidence_override["cluster_credentials"] = credentials(hours_left=-1)
    flow.svc.step()
    cred = last_stop(flow)
    campaign_rebuild(flow).run()
    s = flow.state()
    assert cred["seq"] in rb.refreshed_stops(s) and cred["seq"] in {
        x.seq for x in s.unresolved_stops
    }
    with pytest.raises(rb.NoRebuildAuthority):
        campaign_rebuild(flow).run()  # stale: no second rebuild from the same STOP
    assert flow.svc.run().exit is pa.Exit.STOPPED


def test_an_unconcluded_b3b1_binding_blocks_phase_a(flow) -> None:
    flow.plan("dirty")
    flow.fail_physical = True
    flow.svc.run()
    review(flow, R)
    flow.fail_physical = False
    with pytest.raises(BaseException, match="bound"):
        campaign_rebuild(flow, checkpoint=crash_at("bound")).run()
    assert flow.svc.run().exit is pa.Exit.REBUILD_IN_PROGRESS
    out = campaign_rebuild(flow).run()
    assert out.resumed and out.result.value == "verified"
    assert flow.svc.step().attempts


# --- step 8: pre-qualification refresh --------------------------------------------------------


def test_the_pre_qualification_refresh_uses_verify_bootstrap(tmp_path, monkeypatch) -> None:
    offline_reader(monkeypatch)
    from m14b3a_fakes import QWorld

    qw = QWorld(tmp_path)
    flow = type("F", (), {})()
    flow.cluster, flow.rebuilds = "kind-a", 0
    calls = []
    real = rb.verify_bootstrap

    def spy(*a, **k):
        calls.append(k["freeze_sha256"])
        return real(*a, **k)

    monkeypatch.setattr(rb, "verify_bootstrap", spy)
    topology = qw.w.surface["config/topology.yaml"]
    images = {"value": dict(IMAGES)}
    verifier = qu.Verifier(
        campaign_dir=qw.w.campaign,
        repo_root=qw.w.root,
        topology_sha256=topology,
        instance=lambda: "kind-b",
        images=lambda: images["value"],
        credentials=credentials,
        observed_topology=lambda: topology,
        bootstrap_clean=lambda: True,
        clock=lambda: NOW,
    )
    backend = type("B", (), {"rebuild": lambda self: calls.append("rebuild")})()
    refresh = qu.PreQualificationRefresh(
        campaign_dir=qw.w.campaign, backend=backend, verifier=verifier
    )
    assert refresh.run() == ()
    assert calls == ["rebuild", qw.w.anchor]
    images["value"] = {**IMAGES, next(iter(IMAGES)): "sha256:" + "8" * 64}
    assert "running_image_digest_mismatch" in refresh.run()
    qw.w.manifest.write_bytes(b"")
    with pytest.raises(qu.RefreshRefused):
        refresh.run()  # once the campaign is open, a rebuild is a campaign rebuild (A19.6)


def test_the_runner_quarantine_seam_runs_the_established_rebuild_then_verify_rebuild(
    flow, monkeypatch
) -> None:
    """Production seam: EnvironmentManager.quarantine_and_rebuild -> QuarantineAttempt.rebuild
    -> `_default_rebuild` (bootstrap down/up through the guarded manager._run) -> B3b-1's
    verify_rebuild. The process seam and the clean-state read are faked; nothing is contacted."""
    import subprocess

    import safeops.environment.manager as mgr

    argv = []

    def fake_run(cmd, **kw):
        argv.append(cmd[-1])
        flow.cluster = f"rebuilt-{len(argv)}"
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mgr, "_run", fake_run)
    seen = []
    real = rb.verify_rebuild
    monkeypatch.setattr(rb, "verify_rebuild", lambda *a, **k: seen.append(1) or real(*a, **k))
    bound = wi.ProcessConditions().bound()
    marker = flow.tmp / "state" / "quarantine.json"
    monkeypatch.setattr(EnvironmentManager, "_marker", property(lambda self: marker))
    flow.checkpoint = crash_at("started")  # a real started attempt for the seam to bind
    with pytest.raises(Crash):
        flow.svc.step()
    rid = reservations(flow)[0]["reservation_id"]
    q = qu.QuarantineAttempt(flow.verifier(), reservation_id=rid, state=flow.state())
    env = q.environment(bound)
    monkeypatch.setattr(env, "verify_clean_state", lambda: mgr.CleanStateResult(True, ()))
    env.quarantine_and_rebuild("pre-run dirty")
    assert argv == ["down", "up"] and seen == [1] and q.problems == () and q.instance == "rebuilt-2"
    (binding,) = qu.read_quarantine_bindings(flow.w.campaign, flow.raw())
    assert binding.reservation_id == rid and binding.rebuild_id is not None
    with pytest.raises(mgr.QuarantineFailed, match="already invoked"):
        env.quarantine_and_rebuild("never twice")


# --- step 9: restart reconstruction ----------------------------------------------------------


@pytest.mark.parametrize("point", ["reserved", "admitted"])
def test_restart_after_reservation_or_admission_abandons_it(flow, point) -> None:
    flow.checkpoint = crash_at(point)
    with pytest.raises(Crash):
        flow.svc.step()
    restart(flow).step()
    assert flow.kinds().count("reservation_abandoned") == 1
    r1, r2 = reservations(flow)
    assert (r1["position"], r2["position"], r2["attempt_number"]) == (0, 0, 1)
    assert flow.state().counts[Role.PHASE_A].attempts == 1


def test_restart_after_attempt_started_before_the_agent(flow) -> None:
    flow.checkpoint = crash_at("started")
    with pytest.raises(Crash):
        flow.svc.step()
    restart(flow).recover()
    (o,) = outcomes(flow)
    assert o["recovered"] is True
    assert o["no_record"] == {"reason": "unknown", "agent_stage_entered": False}
    r = flow.state().reservations[o["reservation_id"]]
    assert (r.accounting, r.cost_usd) == (Accounting.RECONCILED, "0")
    assert last_stop(flow)["reasons"] == ["no_record_owner_review"]


def test_restart_after_the_agent_stage_marker_and_a_journal_row(flow) -> None:
    from m14b3b2a_fakes import Script

    row = {
        "call_index": 0,
        "outcome": "provider_error",
        "stop_reason": None,
        "refusal_category": None,
        "tokens_in": None,
        "tokens_out": None,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
        "latency_ms": 10.0,
    }

    class Dies(Script):
        def run(self, unit, *, run_id=None):
            self.agent_factory.marker.persist()
            self.agent_factory.journal.append(row)
            raise Crash("died after a provider call")

    flow.runner_factory = lambda wiring: Dies(wiring, "x")
    flow.svc = flow.service()
    with pytest.raises(Crash):
        flow.svc.step()
    restart(flow).recover()
    (o,) = outcomes(flow)
    assert o["recovered"] and o["no_record"]["agent_stage_entered"] is True
    r = flow.state().reservations[o["reservation_id"]]
    assert r.accounting is Accounting.UNRECONCILED  # never a false $0 (A19.3, O1)
    assert last_stop(flow)["reasons"] == ["post_agent_unretryable"]


def test_restart_after_the_record_was_written_recovers_its_outcome(flow) -> None:
    flow.checkpoint = crash_at("executed")
    with pytest.raises(Crash):
        flow.svc.step()
    restart(flow).recover()
    (o,) = outcomes(flow)
    assert o["status"] == "completed" and o["recovered"] is True
    assert flow.state().canonical_reservation(Role.PHASE_A, 0) is not None


def test_restart_after_the_outcome_settles_accounting_once(flow) -> None:
    flow.checkpoint = crash_at("outcome")
    with pytest.raises(Crash):
        flow.svc.step()
    assert flow.kinds()[-1] == "attempt_outcome"
    restart(flow).recover()
    restart(flow).recover()
    assert flow.kinds().count("attempt_outcome") == 1
    assert flow.kinds().count("attempt_accounted") == 1


def test_restart_after_an_unrecorded_runner_quarantine_reverifies_and_records_once(flow) -> None:
    flow.plan("dirty")
    flow.checkpoint = crash_at("outcome")
    with pytest.raises(Crash):
        flow.svc.step()
    assert flow.rebuilds == 1 and "cluster_rebuilt" not in flow.kinds()
    s = flow.state()
    assert s.obligation is not None  # the obligation survives the restart
    restart(flow).recover()
    restart(flow).recover()
    rebuilt = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert [e["result"] for e in rebuilt] == ["verified"] and flow.rebuilds == 1
    assert flow.state().obligation is None


def test_restart_after_an_unrecorded_quarantine_whose_reverification_fails(flow) -> None:
    flow.plan("dirty")
    flow.checkpoint = crash_at("outcome")
    with pytest.raises(Crash):
        flow.svc.step()
    flow.observe_override["bootstrap_clean"] = False
    restart(flow).recover()
    rebuilt = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert [e["result"] for e in rebuilt] == ["failed"]
    assert "quarantine_rebuild_failed" in last_stop(flow)["reasons"]


def test_restart_after_the_quarantine_was_recorded_duplicates_nothing(flow) -> None:
    flow.plan("dirty")
    flow.checkpoint = crash_at("quarantine_recorded")
    with pytest.raises(Crash):
        flow.svc.step()
    restart(flow).recover()
    assert flow.kinds().count("cluster_rebuilt") == 1 and flow.rebuilds == 1


def test_restart_after_a_stop_review_and_pending_reattempt(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    n_stops = len(stops(flow))
    assert restart(flow).run().exit is pa.Exit.STOPPED and len(stops(flow)) == n_stops
    reconcile(flow, outcomes(flow)[0]["reservation_id"], "0.02")
    review(flow, R, AGAIN)
    restart(flow)
    s = flow.state()
    assert s.next().position == PLAN[0] and s.next().attempt_number == 2
    flow.svc.step()
    assert (reservations(flow)[-1]["position"], reservations(flow)[-1]["attempt_number"]) == (0, 2)
    assert flow.kinds().count("owner_review") == 1


def test_restart_after_canonical_and_terminal_missing_continues_the_schedule(flow) -> None:
    flow.svc.step()
    restart(flow).step()
    assert [r["position"] for r in reservations(flow)] == [0, 1]
    flow.plan("pre_agent_no_record")
    flow.svc.run()
    review(flow, R, LEAVE)
    restart(flow).step()
    assert [r["position"] for r in reservations(flow)] == [0, 1, 2, 3]
    assert flow.state().terminally_missing_positions(Role.PHASE_A) == [2]
    assert len(flow.state().canonical) == 3


# --- step 9: campaign-lock concurrency over the real operations -----------------------------------


def test_run_is_refused_while_another_process_runs(flow) -> None:
    before = flow.raw()
    with other_process_holding(flow.w.campaign):
        with pytest.raises(oplock.OperationLocked):
            flow.svc.run()
        with pytest.raises(oplock.OperationLocked):
            flow.svc.step()
    assert flow.raw() == before


def test_rebuild_is_refused_while_a_run_operates_and_vice_versa(flow) -> None:
    flow.plan("dirty")
    flow.fail_physical = True
    flow.svc.run()
    review(flow, R)
    flow.fail_physical = False
    before = flow.raw()
    with other_process_holding(flow.w.campaign):
        with pytest.raises(oplock.OperationLocked):
            campaign_rebuild(flow).run()
        with pytest.raises(oplock.OperationLocked):
            flow.svc.run()
    assert flow.raw() == before and flow.rebuilds == 1


def test_quarantine_recovery_runs_only_under_the_campaign_lock(flow) -> None:
    """Repair 1: the runner-quarantine recovery inside `rebuild` and `run` is under the same
    outermost campaign lock (no new lock, no qualification lock): while another process holds
    it, neither recovers nor writes anything."""
    _crash_dirty(flow, "outcome")
    restart(flow)
    before = flow.raw()
    with other_process_holding(flow.w.campaign):
        with pytest.raises(oplock.OperationLocked):
            campaign_rebuild(flow).run()
        with pytest.raises(oplock.OperationLocked):
            flow.svc.step()
        with pytest.raises(oplock.OperationLocked):
            flow.svc.recover()
    assert flow.raw() == before and flow.rebuilds == 1
    assert qu.unrecorded_quarantines(flow.w.campaign, flow.raw())


def test_review_and_reconcile_are_refused_while_a_rebuild_operates(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    rid = outcomes(flow)[0]["reservation_id"]
    before = flow.raw()
    with other_process_holding(flow.w.campaign):
        with pytest.raises(oplock.OperationLocked):
            review(flow, R, AGAIN)
        with pytest.raises(oplock.OperationLocked):
            reconcile(flow, rid, "0.02")
    assert flow.raw() == before
    assert not (flow.w.campaign / rc.CAMPAIGN_RECONCILIATIONS).exists()


def test_inside_a_run_no_second_operation_can_start(flow) -> None:
    """While an attempt executes (inside the run's lock): the same thread can't nest a rebuild
    (LockAlreadyHeld) and another thread can't start a run (OperationLocked)."""
    import threading

    seen = {}

    def during(point: str) -> None:
        if point != "started":
            return
        with pytest.raises(oplock.LockAlreadyHeld):
            campaign_rebuild(flow).run()
        other = flow.service()

        def go():
            try:
                other.step()
            except oplock.OperationLocked:
                seen["other"] = "locked"

        t = threading.Thread(target=go)
        t.start()
        t.join(timeout=60)

    flow.checkpoint = during
    flow.svc.step()
    assert seen == {"other": "locked"}
    assert flow.kinds().count("attempt_started") == 1


def test_status_is_read_only(flow) -> None:
    flow.svc.step()
    before = sorted(p.relative_to(flow.tmp) for p in flow.tmp.rglob("*"))
    raw = flow.raw()
    status = flow.svc.status()
    assert status["next"] == "reserve" and status["phase_a"]["canonical"] == 1
    assert sorted(p.relative_to(flow.tmp) for p in flow.tmp.rglob("*")) == before
    assert flow.raw() == raw


def test_a_day_long_clock_never_reopens_the_first_phase_a_rule(flow) -> None:
    flow.svc.step()
    flow.t += timedelta(days=1)
    flow.evidence_override["cluster_credentials"] = credentials(hours_left=1, now=flow.t)
    (a,) = flow.svc.step().attempts
    assert a.admitted


def test_a_locked_operation_writes_nothing_even_when_recovery_is_due(flow) -> None:
    """The lock covers the whole operation, recovery included: refused before anything."""
    flow.checkpoint = crash_at("reserved")
    with pytest.raises(Crash):
        flow.svc.step()
    before = flow.raw()
    with other_process_holding(flow.w.campaign):
        with pytest.raises(oplock.OperationLocked):
            restart(flow).step()
        with pytest.raises(oplock.OperationLocked):
            flow.svc.recover()
    assert flow.raw() == before and "reservation_abandoned" not in flow.kinds()


def test_a_pilot_record_at_the_reserved_path_is_never_phase_a_ownership(flow) -> None:
    """Even a real, strictly valid record at the reserved path is refused when it is not on the
    final path (is_pilot_run = true): the boolean is checked, never assumed from the path."""
    from m14b3a_fakes import real_runner

    from tests.m8_executor_fakes import Rig as ExecutorRig

    real = flow.runner_factory

    def pilot(wiring):
        runner = real(wiring)
        records_dir = wiring.records_dir
        pilot_runner = real_runner(
            records_dir,
            wiring.agent_factory,
            flow.clock,
            executor=ExecutorRig([]).executor,
            is_pilot_run=True,
        )
        pilot_runner._require_attribution = lambda *a, **k: None
        pilot_runner.environment = runner.environment
        return pilot_runner

    flow.svc = flow.service()
    flow.svc.lifecycle = wi.RunnerLifecycle(pilot)
    flow.svc.lifecycle.runner_for = pilot  # the lifecycle's own checks are bypassed here
    (a,) = flow.svc.step().attempts
    assert (flow.w.campaign / "runs" / f"{a.run_id}.json").is_file()
    (o,) = outcomes(flow)
    assert o["status"] == "no_record" and o["record_path"] is None
    assert flow.state().canonical_reservation(Role.PHASE_A, 0) is None


def test_a_review_never_resolves_a_second_stop(flow) -> None:
    flow.plan("post_agent_no_record")
    flow.svc.run()
    unit_stop = last_stop(flow)
    reconcile(flow, outcomes(flow)[0]["reservation_id"], "0.30")  # an overrun STOP as well
    assert len(flow.state().unresolved_stops) == 2
    flow.svc.review(
        stop_seq=unit_stop["seq"], disposition=R, unit_disposition=AGAIN, note="one STOP only"
    )
    (left,) = flow.state().unresolved_stops
    assert left.reasons == ("admission_or_budget",) and left.seq != unit_stop["seq"]
    assert flow.svc.run().exit is pa.Exit.STOPPED


# --- Repair 1: owner ruling R1 (R1-ODR-1) -------------------------------------------------------
# Owner ruling for B3b-2a: a started Phase-A attempt that ends with no record and no retained
# evidence proving an R1 cause is handled under A16 (attempt and denominator +1, not a discard,
# immediate STOP, owner review); automatic R1 retry applies only where retained structured
# evidence proves R1. This owner ruling does not amend Decision 0047.

R1_REASON = "provenance_capture_failure"  # a B1 R1 no-record reason (0031 §8.4)


def _retained_r1(monkeypatch) -> None:
    """Retained structured R1 evidence: the outcome carries a B1 R1 reason (what a future
    durable R1 proof would retain). The production orchestration never fabricates it."""
    from safeops.experiment.campaign.manifest import NoRecordReason

    assert NoRecordReason(R1_REASON)
    real = pa.PhaseACampaign._outcome_fields

    def fields(self, r, *, recovered):
        out = real(self, r, recovered=recovered)
        if out["no_record"] is not None:
            out["no_record"] = {"reason": R1_REASON, "agent_stage_entered": False}
        return out

    monkeypatch.setattr(pa.PhaseACampaign, "_outcome_fields", fields)


def _unprovable(flow, how: str) -> None:
    """A genuine started no-record with no retained R1 proof, in-process."""
    if how == "pre_agent_script":
        flow.plan("pre_agent_no_record")
        flow.svc = flow.service()
        return
    flow.plan("complete")
    orig = flow.runner_factory

    def factory(wiring):
        r = orig(wiring)
        if how == "provenance_capture":

            def boom(unit):
                raise OSError("provenance capture failed (R1-like text, no retained proof)")

            r.records.capture_provenance = boom
        else:  # a preflight failure before reset's mutation boundary

            def guard():
                raise PermissionError("preflight failure before the reset mutation boundary")

            r.environment.reset_environment = guard
        return r

    flow.runner_factory = factory
    flow.svc = flow.service()


def test_r1_ruling_a_retained_recorded_pre_agent_discard_retries_automatically(flow) -> None:
    """R1-A (record): a retained record proves a legitimate pre-agent discard: frozen discard
    accounting and automatic same-unit retry; never sent to A16 owner review."""
    flow.plan("attribution", "complete")
    flow.svc.step()
    flow.svc.step()
    a, b = reservations(flow)
    assert (b["position"], b["fault_id"], b["fault_seed"], b["trial_index"]) == (
        a["position"],
        a["fault_id"],
        a["fault_seed"],
        a["trial_index"],
    )
    assert b["attempt_number"] == 2 and not stops(flow)
    c = flow.state().counts[Role.PHASE_A]
    assert (c.attempts, c.discarded_attempts, c.owner_review_no_record) == (2, 1, 0)


def test_r1_ruling_a_retained_structured_r1_no_record_retries_automatically(
    flow, monkeypatch
) -> None:
    """R1-A (no-record): retained structured evidence naming an R1 cause keeps 0047's automatic
    same-unit R1 retry and its discard accounting (A4); no A16 STOP."""
    _retained_r1(monkeypatch)
    flow.plan("pre_agent_no_record", "complete")
    flow.svc = flow.service()
    flow.svc.step()
    (o,) = outcomes(flow)
    assert o["no_record"] == {"reason": R1_REASON, "agent_stage_entered": False}
    flow.svc.step()
    a, b = reservations(flow)
    assert (b["position"], b["attempt_number"]) == (a["position"], 2) and not stops(flow)
    c = flow.state().counts[Role.PHASE_A]
    assert (c.attempts, c.discarded_attempts, c.owner_review_no_record) == (2, 1, 0)


@pytest.mark.parametrize("how", ["provenance_capture", "preflight", "pre_agent_script"])
def test_r1_ruling_b_unprovable_started_no_record_is_a16(flow, how) -> None:
    """R1-B: no record, no retained R1 proof: A16 (attempt +1, denominator +1, not a discard,
    immediate STOP, owner review), never an automatic retry."""
    _unprovable(flow, how)
    report = flow.svc.run()
    assert report.exit is pa.Exit.STOPPED and len(report.attempts) == 1
    (o,) = outcomes(flow)
    assert o["status"] == "no_record"
    assert o["no_record"] == {"reason": "unknown", "agent_stage_entered": False}
    d = flow.state().discard_report(Role.PHASE_A)
    assert (d["attempts"], d["discarded_attempts"], d["owner_review_no_record_attempts"]) == (
        1,
        0,
        1,
    )
    assert d["discard_rate"] == 0.0  # the attempt is in the denominator, not the numerator
    assert last_stop(flow)["reasons"] == ["no_record_owner_review"]
    assert flow.svc.run().attempts == () and len(reservations(flow)) == 1  # no automatic retry


def test_r1_ruling_c_owner_reattempt_runs_the_exact_unit_next(flow) -> None:
    """R1-C: after R1-B the owner's `resume` + `reattempt_same_unit` makes the exact unit next;
    the review executes nothing, counters are not reset, and the next `run` does the retry."""
    _unprovable(flow, "pre_agent_script")
    flow.svc.run()
    (a,) = reservations(flow)
    before = flow.kinds()
    review(flow, R, AGAIN)
    assert flow.kinds() == [*before, "owner_review"]  # nothing reserved, started or rebuilt
    s = flow.state()
    assert s.next().position == PLAN[0] and s.next().attempt_number == 2
    assert s.counts[Role.PHASE_A].attempts == 1
    flow.svc.step()
    b = reservations(flow)[-1]
    assert (b["position"], b["fault_id"], b["fault_seed"], b["trial_index"]) == (
        a["position"],
        a["fault_id"],
        a["fault_seed"],
        a["trial_index"],
    )  # the same scientific unit: no seed replacement
    assert b["attempt_number"] == 2 and flow.state().counts[Role.PHASE_A].attempts == 2


def test_r1_ruling_d_three_unprovable_no_records_exhaust_the_unit(flow) -> None:
    """R1-D: three unprovable started no-records consume the unit's three attempts (an accepted
    consequence of the ruling); a fourth is never given."""
    for n in (1, 2, 3):
        _unprovable(flow, "pre_agent_script")
        flow.svc.run()
        assert reservations(flow)[-1]["attempt_number"] == n
        if n < 3:
            review(flow, R, AGAIN)
    s = flow.state()
    assert s.counts[Role.PHASE_A].attempts == 3 and s.counts[Role.PHASE_A].discarded_attempts == 0
    with pytest.raises(pa.PhaseARefused):
        review(flow, R, AGAIN)  # no fourth attempt
    review(flow, R, LEAVE)
    assert flow.state().terminally_missing_positions(Role.PHASE_A) == [0]
    assert all(r["position"] != 0 or r["attempt_number"] <= 3 for r in reservations(flow))


@pytest.mark.parametrize(
    "message",
    [
        "provenance_capture_failure: git unavailable",
        "preflight_failure before the reset mutation boundary",
        "R1 involuntary pre-agent failure",
    ],
)
def test_r1_ruling_e_r1_is_never_inferred(flow, message) -> None:
    """R1-E: zero cost, no agent marker and R1-like exception text are no retained proof: A16."""
    from m14b3b2a_fakes import Script

    class Says(Script):
        def run(self, unit, *, run_id=None):
            raise RuntimeError(message)

    flow.runner_factory = lambda wiring: Says(wiring, "x")
    flow.svc = flow.service()
    flow.svc.run()
    (o,) = outcomes(flow)
    assert o["no_record"] == {"reason": "unknown", "agent_stage_entered": False}
    r = flow.state().reservations[o["reservation_id"]]
    assert (r.accounting, r.cost_usd) == (Accounting.RECONCILED, "0")  # zero cost
    assert last_stop(flow)["reasons"] == ["no_record_owner_review"]
    assert flow.state().counts[Role.PHASE_A].discarded_attempts == 0


def test_r1_ruling_f_provider_failure_is_unchanged(flow) -> None:
    """R1-F: a provider failure keeps O1/A18: a retained post-agent provider_failure discard,
    UNRECONCILED (never a false $0), automatic same-unit retry once reconciled."""
    flow.plan("provider", "complete")
    flow.svc.step()
    (o,) = outcomes(flow)
    assert o["discard"] == {"phase": "post_agent", "cause": "provider_failure"}
    c = flow.state().counts[Role.PHASE_A]
    assert (c.discarded_attempts, c.owner_review_no_record) == (1, 0) and not stops(flow)
    assert flow.state().reservations[o["reservation_id"]].accounting is Accounting.UNRECONCILED
    reconcile(flow, o["reservation_id"], "0.01")
    flow.svc.step()
    assert [x["attempt_number"] for x in reservations(flow)] == [1, 2]


# --- Repair 1: owner environment ruling (ENV-ODR-1) and ENV-N1 -----------------------------------
# Owner ruling for B3b-2a: Phase-A attempts may replace the freshly wired runner's environment,
# before any execution, with an EnvironmentManager built from the same once-bound topology and
# cluster configuration objects and carrying the campaign quarantine seam; runner.py is not
# modified. This owner ruling does not amend Decision 0047.


def _reservation():
    from safeops.experiment.campaign.state import Reservation

    return Reservation(
        "11111111-1111-4111-8111-111111111111",
        1,
        Role.PHASE_A,
        0,
        ("f", 0, 0),
        1,
        "00000000-0000-4000-8000-000000000002",
        "i",
    )


def _runner_with(flow, factory):
    svc = flow.service()
    svc.lifecycle = wi.RunnerLifecycle(factory)
    _raw, state, _ = svc._load()
    return svc._runner(state, _reservation())


def test_env_a_the_production_runner_and_its_seam_share_one_environment(flow) -> None:
    """ENV-A: campaign_runner's runner passes, its seam bound to exactly runner.environment."""
    runner, live = _runner_with(flow, lambda w: pa.campaign_runner(flow.conditions, w))
    assert live.quarantine.env is runner.environment and live.quarantine.bound_to(
        runner.environment
    )


@pytest.mark.parametrize("variant", ["identical_twin", "callable_equal_unbound"])
def test_env_b_c_a_seam_bound_to_another_environment_is_refused(flow, variant) -> None:
    """ENV-B (an identically built twin: same config, topology and rebuild callable) and ENV-C
    (runner.environment._rebuild == quarantine.rebuild while the seam's environment is another
    object): both fail before anything starts."""
    bound = flow.conditions.bound()

    def factory(wiring):
        r = wi.final_runner(flow.conditions, wiring)
        r.environment = EnvironmentManager(
            topology=bound.condition.topology,
            cluster=bound.cluster,
            rebuild=wiring.quarantine.rebuild,
        )
        if variant == "identical_twin":
            wiring.quarantine.env = EnvironmentManager(
                topology=bound.condition.topology,
                cluster=bound.cluster,
                rebuild=wiring.quarantine.rebuild,
            )
        else:
            wiring.quarantine.env = EnvironmentManager(
                topology=bound.condition.topology, cluster=bound.cluster
            )
        assert r.environment._rebuild == wiring.quarantine.rebuild  # the old check passes
        return r

    with pytest.raises(wi.WiringError, match="not the runner's environment"):
        _runner_with(flow, factory)
    flow.runner_factory = factory
    flow.svc = flow.service()
    with pytest.raises(wi.WiringError):
        flow.svc.step()
    assert "attempt_started" not in flow.kinds()


def test_env_d_both_environments_hold_exactly_the_once_bound_objects(flow, monkeypatch) -> None:
    """ENV-D: the original and the replacement hold the bound ClusterConfig and topology by
    identity; an equal copy (a reload) is refused by campaign_runner."""
    import copy
    import dataclasses

    conditions = wi.ProcessConditions()
    bound = conditions.bound()
    q = qu.QuarantineAttempt(flow.verifier(), reservation_id="x", state=flow.state())
    wiring = pa.PhaseAWiring(
        run_id="00000000-0000-4000-8000-000000000001",
        records_dir=flow.w.campaign / "runs",
        audit_root=flow.tmp / "audit",
        agent_factory=lambda *a: None,
        quarantine=q,
    )
    runner = pa.campaign_runner(conditions, wiring)
    assert runner.environment._cfg is bound.cluster
    assert runner.environment._topology is bound.condition.topology
    assert conditions.bound() is bound  # bound once: no second bind, no reload

    def reloaded(self, b):
        self.env = EnvironmentManager(
            topology=b.condition.topology, cluster=copy.copy(b.cluster), rebuild=self.rebuild
        )
        return self.env

    monkeypatch.setattr(qu.QuarantineAttempt, "environment", reloaded)
    q2 = qu.QuarantineAttempt(flow.verifier(), reservation_id="x", state=flow.state())
    with pytest.raises(wi.WiringError, match="once-bound"):
        pa.campaign_runner(conditions, dataclasses.replace(wiring, quarantine=q2))


def test_env_e_the_original_environment_has_no_surviving_consumer(flow, monkeypatch) -> None:
    """ENV-E: after the swap the original EnvironmentManager is unreachable from the runner's
    object graph and was never used (inert: no client, no node inspector, no rebuild)."""
    import gc
    import types

    from safeops.experiment import runner as rmod

    made = []

    class Spy(EnvironmentManager):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    monkeypatch.setattr(rmod, "EnvironmentManager", Spy)
    q = qu.QuarantineAttempt(flow.verifier(), reservation_id="x", state=flow.state())
    wiring = pa.PhaseAWiring(
        run_id="00000000-0000-4000-8000-000000000001",
        records_dir=flow.w.campaign / "runs",
        audit_root=flow.tmp / "audit",
        agent_factory=lambda *a: None,
        quarantine=q,
    )
    runner = pa.campaign_runner(wi.ProcessConditions(), wiring)
    (original,) = made
    assert original is not runner.environment
    assert (original._kubectl, original._node, original._rebuild) == (None, None, None)
    gc.collect()
    seen, stack, found = set(), [runner], False
    while stack:
        o = stack.pop()
        if id(o) in seen:
            continue
        seen.add(id(o))
        if o is original:
            found = True
            break
        if isinstance(o, types.ModuleType | type) or (isinstance(o, dict) and "__builtins__" in o):
            continue
        stack.extend(gc.get_referents(o))
    assert not found and len(seen) > 100


def test_env_f_the_substitution_happens_before_any_execution(flow, monkeypatch) -> None:
    """ENV-F: the replacement is installed inside campaign_runner, before the runner is
    returned, so before the start is retained and before any agent, provider, tool or cluster
    step; a runner whose seam is not bound to its environment never starts."""
    order = []
    real = qu.QuarantineAttempt.environment

    def spy(self, bound):
        order.append("substituted")
        return real(self, bound)

    monkeypatch.setattr(qu.QuarantineAttempt, "environment", spy)
    real_final = wi.final_runner

    def final(conditions, wiring):
        r = real_final(conditions, wiring)

        def run(*a, **k):
            order.append("run")
            raise RuntimeError("stop here")

        r.run = run
        return r

    monkeypatch.setattr(pa, "final_runner", final)
    svc = flow.service()
    svc.lifecycle = wi.RunnerLifecycle(lambda w: pa.campaign_runner(flow.conditions, w))
    real_append = svc._append

    def append(raw, kind, trusted, **fields):
        order.append(kind.value)
        return real_append(raw, kind, trusted, **fields)

    svc._append = append
    svc.step()
    assert order.index("substituted") < order.index("attempt_started") < order.index("run")


# ENV-G (runner.py unchanged) is test_m14b3b2a_scope.py::
# test_b3b2a_leaves_runner_cli_replay_and_the_b1_schema_unchanged.


# --- Repair 1: CW-1, the runner-quarantine rebuild after a crash (A19.6) -----------------------


def _quarantine_events(flow) -> list[dict]:
    return [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]


def _crash_dirty(flow, point: str, plan=("dirty", "complete")) -> str:
    """A dirty attempt whose runner quarantine is interrupted at `point`. Returns its
    reservation id. Physical rebuilds are counted by flow.rebuilds (authoritative)."""
    flow.plan(*plan)
    real = flow.physical
    if point == "before_binding":
        real_write = qu.write_once

        def dying_write(path, data):
            if path.parent.name == qu.QUARANTINES_DIR:
                raise Crash("before the durable binding")
            return real_write(path, data)

        qu.write_once = dying_write
    elif point == "binding_before_backend":

        def dying(env):
            raise Crash("binding durable, physical backend never called")

        flow.physical = dying
    elif point == "physical_begins":

        def dying(env):
            flow.rebuilds += 1
            flow.cluster = None  # the rebuild began; the cluster is indeterminate
            raise Crash("as the physical rebuild began")

        flow.physical = dying
    elif point == "backend_success":

        def dying(env):
            real(env)
            raise Crash("after the backend reported success")

        flow.physical = dying
    else:
        flow.checkpoint = crash_at(point)
    flow.svc = flow.service()
    try:
        with pytest.raises(Crash):
            flow.svc.step()
    finally:
        flow.physical = real
        if point == "before_binding":
            qu.write_once = real_write
    return reservations(flow)[0]["reservation_id"]


def test_the_runner_quarantine_binding_is_durable_identified_and_precedes_the_mutation(
    flow,
) -> None:
    """The binding names its source (runner_quarantine), a fresh rebuild id, the attempt, the
    anchor and the replaced instance, with the mutation-authorized state, and is retained before
    the physical backend is invoked."""
    import json

    rid = _crash_dirty(flow, "binding_before_backend")
    assert flow.rebuilds == 0
    doc = json.loads(qu.started_path(flow.w.campaign, rid).read_bytes())
    r = reservations(flow)[0]
    assert doc["source"] == "runner_quarantine" and doc["state"] == "physical_mutation_authorized"
    assert (doc["reservation_id"], doc["run_id"], doc["position"], doc["attempt_number"]) == (
        rid,
        r["run_id"],
        r["position"],
        r["attempt_number"],
    )
    assert (doc["fault_id"], doc["fault_seed"], doc["trial_index"]) == (
        r["fault_id"],
        r["fault_seed"],
        r["trial_index"],
    )
    assert doc["freeze_sha256"] == flow.events()[0]["freeze_sha256"]
    assert doc["prior_instance"] == r["cluster_instance"]
    (b,) = qu.unrecorded_quarantines(flow.w.campaign, flow.raw())
    assert b.reservation_id == rid and b.rebuild_id == doc["rebuild_id"]


@pytest.mark.parametrize("failure", ["write", "read_back"])
def test_a_binding_that_cannot_be_made_durable_mutates_nothing(flow, monkeypatch, failure) -> None:
    flow.plan("dirty")
    if failure == "write":

        def broken(path, data):
            raise OSError("disk full")

        monkeypatch.setattr(qu, "write_once", broken)
    else:
        real_read = qu.read_regular
        monkeypatch.setattr(qu, "read_regular", lambda p, *a: real_read(p, *a) + b"x")
    flow.svc = flow.service()
    flow.svc.run()
    assert flow.rebuilds == 0  # the physical rebuild is never invoked
    monkeypatch.undo()
    s = flow.state()
    assert s.obligation is not None and s.rebuild_necessity_count == 1


@pytest.mark.parametrize("tamper", ["source", "run_id", "freeze_sha256", "state", "foreign_file"])
def test_a_foreign_or_mismatched_quarantine_binding_fails_closed_for_run_and_rebuild(
    flow, tamper
) -> None:
    """A binding that names another source, attempt, anchor or state, or a foreign file in the
    binding directory, is refused by both `run` and `rebuild` before anything is written."""
    import json

    from safeops.experiment.campaign.durable import canonical

    rid = _crash_dirty(flow, "outcome")
    path = qu.started_path(flow.w.campaign, rid)
    if tamper == "foreign_file":
        (path.parent / "notes.txt").write_text("a hint")
    else:
        doc = json.loads(path.read_bytes())
        doc[tamper] = {
            "source": "credential_stop",
            "run_id": "00000000-0000-4000-8000-0000000000ff",
            "freeze_sha256": "0" * 64,
            "state": "concluded",
        }[tamper]
        path.unlink()
        path.write_bytes(canonical(doc))  # well formed, but not this attempt's binding
    restart(flow)
    before = flow.raw()
    with pytest.raises(qu.QuarantineBindingError):
        flow.svc.step()
    with pytest.raises(qu.QuarantineBindingError):
        campaign_rebuild(flow).run()
    assert flow.raw() == before and flow.rebuilds == 1


def test_an_unreadable_binding_is_outcome_unknown_and_reverified_never_rebuilt(flow) -> None:
    """A binding file that exists but can't be parsed is treated as invoked (fail closed): its
    rebuild is re-verified (A19.6), never run again."""
    rid = _crash_dirty(flow, "outcome")
    path = qu.started_path(flow.w.campaign, rid)
    path.unlink()
    path.write_bytes(b'{"format": "safeops-m14-quar')  # a torn write
    (b,) = qu.unrecorded_quarantines(flow.w.campaign, flow.raw())
    assert (b.reservation_id, b.rebuild_id) == (rid, None)
    restart(flow)
    be = Backend(flow)
    out = campaign_rebuild(flow, be).run()
    assert out.result.value == "verified" and be.mutations == 0 and flow.rebuilds == 1


def test_a_b3b1_bindings_rebuild_is_never_the_quarantines_own_record(flow) -> None:
    """own_record: a cluster_rebuilt that concludes a B3b-1 binding for the same attempt (the
    pre-repair order, forced here by driving a binding directly) is that binding's, never the
    runner quarantine's: the quarantine stays unrecorded (review CW-1 required repair)."""
    rid = _crash_dirty(flow, "outcome")
    restart(flow)
    cr = campaign_rebuild(flow, Backend(flow))
    binding = rb.bind(
        flow.w.campaign,
        flow.raw(),
        qualification_run_ids=frozenset({flow.qrid}),
        binding_id=flow.new_id(),
        at=stamp(flow.wall()),
    )
    cr._drive(binding, resumed=False)  # bypasses run()'s recovery, as the candidate did
    (e,) = _quarantine_events(flow)
    assert e["trigger_reservation_id"] == rid
    events = flow.events()
    assert qu.own_record(tuple(events), rb.read_bindings(flow.w.campaign), rid) is None
    assert [b.reservation_id for b in qu.unrecorded_quarantines(flow.w.campaign, flow.raw())] == [
        rid
    ]


def test_run_and_rebuild_consult_the_one_authoritative_record(flow, monkeypatch) -> None:
    """CW-R5: Phase-A `run` and campaign `rebuild` ask the same query over the same binding."""
    from safeops.experiment.campaign.execution import rebuild as erb

    _crash_dirty(flow, "outcome")
    asked = []
    real = qu.unrecorded_quarantines

    def spy(campaign_dir, raw):
        asked.append(Path(campaign_dir))
        return real(campaign_dir, raw)

    monkeypatch.setattr(qu, "unrecorded_quarantines", spy)
    monkeypatch.setattr(pa, "unrecorded_quarantines", spy)
    assert erb.qu.unrecorded_quarantines is spy
    restart(flow)
    campaign_rebuild(flow).run()
    first = set(asked)
    asked.clear()
    flow.svc.step()
    assert first == set(asked) == {flow.w.campaign}


@pytest.mark.parametrize("point", ["outcome", "accounted"])
def test_p6_rebuild_first_recovers_the_runner_quarantine_without_a_second_rebuild(
    flow, point
) -> None:
    """P6 (the original CW-1): physical runner-quarantine rebuild succeeded, crash before its
    retained result, restart, campaign `rebuild` first: the binding is recovered by A19.6
    re-verification; one physical rebuild, necessity 1, one verified rebuild."""
    from safeops.experiment.campaign.execution.rebuild import QuarantineRecovered

    rid = _crash_dirty(flow, point)
    assert flow.rebuilds == 1 and not _quarantine_events(flow)
    restart(flow)
    be = Backend(flow)
    out = campaign_rebuild(flow, be).run()
    assert isinstance(out, QuarantineRecovered) and out.reservation_id == rid
    assert out.result.value == "verified" and out.mutated is False
    assert be.mutations == 0 and flow.rebuilds == 1  # no second backend rebuild
    s = flow.state()
    (e,) = _quarantine_events(flow)
    assert (e["result"], e["trigger_reservation_id"], e["seq"]) == ("verified", rid, out.seq)
    assert s.rebuild_necessity_count == 1 and s.obligation is None
    assert not qu.unrecorded_quarantines(flow.w.campaign, flow.raw())
    assert max(q for q, r in s.rebuild_events if r.value == "verified") == out.seq  # N-3 sees it
    with pytest.raises(rb.NoRebuildAuthority):
        campaign_rebuild(flow, be).run()  # nothing more is authorized
    flow.svc.step()  # then normal progression: the same unit again
    assert reservations(flow)[-1]["attempt_number"] == 2 and flow.rebuilds == 1


def test_p6_rebuild_first_whose_reverification_fails_is_a17(flow) -> None:
    rid = _crash_dirty(flow, "outcome")
    flow.observe_override["bootstrap_clean"] = False
    restart(flow)
    be = Backend(flow)
    out = campaign_rebuild(flow, be).run()
    assert out.result.value == "failed" and "bootstrap_invariants_not_clean" in out.problems
    assert be.mutations == 0 and flow.rebuilds == 1
    (e,) = _quarantine_events(flow)
    assert (e["result"], e["trigger_reservation_id"]) == ("failed", rid)
    assert "quarantine_rebuild_failed" in last_stop(flow)["reasons"]
    s = flow.state()
    assert s.obligation is not None and s.rebuild_necessity_count == 1
    with pytest.raises(rb.NoRebuildAuthority, match="failed_rebuild_under_review"):
        campaign_rebuild(flow, be).run()  # no retry before the owner's review (A17.1)
    assert be.mutations == 0
    flow.observe_override.clear()
    review(flow, R)
    out = campaign_rebuild(flow, be).run()  # then only the obligation's own rebuild
    assert out.result.value == "verified" and be.mutations == 1
    assert flow.state().rebuild_necessity_count == 1


@pytest.mark.parametrize("point", ["executed", "outcome", "accounted"])
def test_p7_run_first_recovers_before_any_reservation(flow, point) -> None:
    """P7: the same crash, `run` first: recovery and re-verification before any reservation or
    scientific execution; no second physical rebuild; then normal progression."""
    _crash_dirty(flow, point)
    restart(flow)
    nres = len(reservations(flow))
    flow.svc.step()
    kinds = flow.kinds()
    first_rebuilt = kinds.index("cluster_rebuilt")
    new = [i for i, k in enumerate(kinds) if k == "attempt_reserved"][nres:]
    assert new and all(i > first_rebuilt for i in new)
    assert flow.rebuilds == 1 and flow.state().rebuild_necessity_count == 1
    assert [e["result"] for e in _quarantine_events(flow)] == ["verified"]


def test_run_never_reserves_beside_an_unrecorded_runner_quarantine(flow, monkeypatch) -> None:
    """CW-R2: if settlement could not retain the recovery, `run` reserves nothing."""
    _crash_dirty(flow, "outcome")
    monkeypatch.setattr(pa.PhaseACampaign, "_record_quarantine", lambda self, raw, *a: raw)
    s = flow.state()
    # the obligation already blocks; remove that cause to isolate the guard
    monkeypatch.setattr(type(s), "next", lambda self: pa.Next(pa.Action.RESERVE, PLAN[0], 2))
    restart(flow)
    before = len(reservations(flow))
    assert flow.svc.step().exit is pa.Exit.REBUILD_IN_PROGRESS
    assert len(reservations(flow)) == before
    assert qu.unrecorded_quarantines(flow.w.campaign, flow.raw())  # still outstanding


def test_p8_a_recovered_first_rebuild_keeps_condition_4_on_time(flow) -> None:
    """P8: the first runner-quarantine rebuild (crash, then `rebuild`-first recovery) is the
    first necessity; the next distinct necessity is the second and stops the campaign at the
    second physical rebuild (it was the third before Repair 1)."""
    _crash_dirty(flow, "outcome", plan=("dirty", "dirty"))
    restart(flow)
    campaign_rebuild(flow).run()
    assert (flow.rebuilds, flow.state().rebuild_necessity_count) == (1, 1)
    flow.svc.run()
    s = flow.state()
    assert "second_rebuild" in last_stop(flow)["reasons"]
    assert (flow.rebuilds, s.rebuild_necessity_count) == (2, 2)
    assert [e["result"] for e in _quarantine_events(flow)] == ["verified", "verified"]


def test_conservative_overcount_binding_then_crash_before_the_backend(flow) -> None:
    """§20 (accepted, A19.6/A17.1): binding durable, crash before the backend was called, the
    cluster unchanged. Recovery re-verifies (never runs the backend), verification fails, the
    failed rebuild is retained and A17 applies. Variant 1: the dirty attempt's record exists, so
    necessity 1 is its pre_run_dirty (Path A); zero physical rebuilds before the failure."""
    rid = _crash_dirty(flow, "binding_before_backend")
    restart(flow)
    be = Backend(flow)
    with pytest.raises(Exception, match="unresolved"):
        campaign_rebuild(flow, be).run()  # its attempt is unresolved: `run` recovers first
    flow.svc.run()
    (e,) = _quarantine_events(flow)
    assert (e["result"], e["trigger_reservation_id"]) == ("failed", rid)
    s = flow.state()
    assert (flow.rebuilds, s.rebuild_necessity_count) == (0, 1)
    assert "quarantine_rebuild_failed" in last_stop(flow)["reasons"]
    with pytest.raises(rb.NoRebuildAuthority):
        campaign_rebuild(flow, be).run()  # owner review first
    review(flow, R)
    out = campaign_rebuild(flow, be).run()  # the later, owner-authorized physical rebuild
    assert out.result.value == "verified" and (flow.rebuilds, be.mutations) == (1, 1)
    assert flow.state().rebuild_necessity_count == 1  # discharge only, never re-counted


def test_conservative_overcount_without_a_record_can_bring_condition_4_early(flow) -> None:
    """§20 variant 2 (accepted): no record was written, so the failed re-verification is itself
    the first necessity (A17.1) with zero physical rebuilds; after the owner-authorized rebuild a
    second binding-then-crash necessity reaches condition 4 with one physical rebuild."""
    from m14b3b2a_fakes import Script

    flow.runner_factory = lambda wiring: Script(wiring, "quarantine_then_no_record")
    _crash_dirty(flow, "binding_before_backend", plan=())
    restart(flow).run()
    s = flow.state()
    assert [e["result"] for e in _quarantine_events(flow)] == ["failed"]
    assert (flow.rebuilds, s.rebuild_necessity_count) == (0, 1) and s.obligation is not None
    for st in list(s.unresolved_stops):
        flow.svc.review(
            stop_seq=st.seq,
            disposition=R,
            unit_disposition=AGAIN if st.unit is not None else None,
            note="offline review",
        )
    campaign_rebuild(flow).run()
    assert (flow.rebuilds, flow.state().rebuild_necessity_count) == (1, 1)
    flow.runner_factory = PFlow.runner_factory.__get__(flow)
    flow.plan("dirty")
    _crash_dirty(flow, "binding_before_backend", plan=())
    restart(flow).run()
    s = flow.state()
    assert s.rebuild_necessity_count == 2 and "second_rebuild" in [
        r for x in stops(flow) for r in x["reasons"]
    ]
    assert flow.rebuilds == 1  # condition 4 with one physical rebuild: the accepted overcount


CW_POINTS = [
    "before_binding",
    "binding_before_backend",
    "physical_begins",
    "backend_success",
    "executed",
    "outcome",
    "accounted",
    "recovery_crash",
    "quarantine_recorded",
]
CW_ROWS: list = []


@pytest.mark.parametrize("order", ["rebuild_first", "run_first"])
@pytest.mark.parametrize("point", CW_POINTS)
def test_cw_crash_matrix(flow, point, order) -> None:
    """The full CW-1 crash matrix (fake backend, authoritative physical count). No case that
    physically rebuilt once performs a second physical rebuild because of a restart, and no
    reservation is made before the runner quarantine's recovery is retained."""
    import json

    rid = _crash_dirty(flow, "outcome" if point == "recovery_crash" else point)
    if point == "recovery_crash":  # crash again inside the recovery itself, before its record
        restart(flow)
        crash = crash_at("quarantine_reverified")
        with pytest.raises(Crash):
            if order == "rebuild_first":
                campaign_rebuild(flow, checkpoint=crash).run()
            else:
                flow.checkpoint = crash
                flow.svc = flow.service()
                flow.svc.step()
        assert not _quarantine_events(flow)
    nres = len(reservations(flow))
    be = Backend(flow)
    ops = []

    def do_rebuild():
        restart(flow)
        try:
            out = campaign_rebuild(flow, be).run()
            ops.append(("rebuild", type(out).__name__, out.result.value))
        except Exception as exc:
            ops.append(("rebuild-refused", getattr(exc, "code", type(exc).__name__)))

    def do_run():
        restart(flow)
        ops.append(("run", flow.svc.step().exit.value))

    first, second = (do_rebuild, do_run) if order == "rebuild_first" else (do_run, do_rebuild)
    first()
    second()
    if flow.state().next().action is pa.Action.REBUILD_REQUIRED:  # no binding: B3b-1's own
        do_rebuild()
    s = flow.state()
    kinds = flow.kinds()
    rebuilt_at = [i for i, k in enumerate(kinds) if k == "cluster_rebuilt"]
    new_res = [i for i, k in enumerate(kinds) if k == "attempt_reserved"][nres:]
    early = bool(new_res) and (not rebuilt_at or min(new_res) < rebuilt_at[0])
    ev = _quarantine_events(flow)
    row = dict(
        point=point,
        order=order,
        physical=flow.rebuilds,
        campaign_rebuild_mutations=be.mutations,
        necessity=s.rebuild_necessity_count,
        verified=sum(e["result"] == "verified" for e in ev),
        failed=sum(e["result"] == "failed" for e in ev),
        reservation_before_recovery=early,
        stops=[x["reasons"] for x in stops(flow)],
        ops=ops,
    )
    CW_ROWS.append(row)
    print("CWROW " + json.dumps(row))
    assert not early
    assert flow.rebuilds <= 1  # a restart never adds a physical rebuild before owner review
    assert s.rebuild_necessity_count == 1
    if point in ("binding_before_backend", "physical_begins"):
        assert (row["verified"], row["failed"]) == (0, 1)  # A17: owner review before any retry
        assert flow.rebuilds == (0 if point == "binding_before_backend" else 1)
    else:
        assert (row["verified"], row["failed"]) == (1, 0) and flow.rebuilds == 1
    if point != "before_binding":
        assert [e["trigger_reservation_id"] for e in ev] == [rid]
