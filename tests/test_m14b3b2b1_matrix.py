"""M14B-3b-2b-1: B3b-2a's adverse matrix (its Step 9 rows 1-20) repeated through the
`safeops campaign` command line (the B3b-2a handover's mandatory item 18), with before/after
accounting. The commands delegate to the real PhaseACampaign and CampaignRebuild over B3b-2a's
fabricated campaign (PFlow); every scientific decision stays B1's. Offline: no provider, no
cluster."""

from __future__ import annotations

import json

import pytest
from m14b2_fakes import capacity_proof, credentials
from m14b3a_fakes import offline_reader
from m14b3b2a_fakes import PFlow, other_process_holding
from m14b3b2b1_fakes import ProdWorld, invoke

from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.evidence import CAPACITY_FILENAME
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.schedule import Role
from tests.test_m14b3b2a_phase_a import Crash, crash_at, last_stop, outcomes, reservations
from tests.test_m14b3b2b1_phase_a import FlowProduction, counts

OK, STOP, OPERATOR, TERMINATED, REFUSED = 0, 13, 14, 15, 12


@pytest.fixture
def flow(tmp_path, monkeypatch) -> PFlow:
    offline_reader(monkeypatch)
    return PFlow(tmp_path)


@pytest.fixture
def cli(flow, monkeypatch) -> FlowProduction:
    graph = FlowProduction(flow)
    monkeypatch.setattr(prod_mod, "production", lambda environ=None: graph)
    return graph


def run() -> int:
    return invoke("campaign", "run").exit_code


def review(stop_seq: int, disposition: str = "resume", unit: str | None = None) -> int:
    args = ["campaign", "review", "--manifest", "campaign", "--stop", str(stop_seq)]
    args += ["--disposition", disposition, "--note", "offline review"]
    if unit:
        args += ["--unit-disposition", unit]
    return invoke(*args).exit_code


def reconcile(rid: str, amount: str | None) -> int:
    args = ["campaign", "reconcile", "--manifest", "campaign", "--attempt", rid]
    args += ["--source-category", "usage_record", "--reference", "console-row-1"]
    args += ["--unresolved"] if amount is None else ["--amount-usd", amount]
    return invoke(*args).exit_code


def attempts(flow: PFlow) -> int:
    return flow.state().counts[Role.PHASE_A].attempts


# --- rows 1, 2, 18: admission refusals are STOPs without an attempt ----------------------------


def test_m01_condition_5_refusal(flow, cli) -> None:
    (flow.w.campaign / CAPACITY_FILENAME).write_bytes(capacity_proof(amount="59.99"))
    assert run() == STOP
    assert last_stop(flow)["reasons"] == ["admission_or_budget"]
    assert attempts(flow) == 0 and flow.servers == [] and len(reservations(flow)) == 1


def test_m02_condition_6_refusal(flow, cli) -> None:
    flow.evidence_override["source"] = {"commit": "b" * 40, "tree_clean": True}
    assert run() == STOP
    assert last_stop(flow)["reasons"] == ["freeze_or_provenance_mismatch"]
    assert attempts(flow) == 0 and flow.runners == []


def test_m18_first_attempt_needs_24h_of_credentials(flow, cli) -> None:
    flow.hours_left = 20
    assert run() == STOP
    assert "cluster_credential_under_24_hours" in last_stop(flow)["detail"]
    assert attempts(flow) == 0
    assert review(last_stop(flow)["seq"]) == OK
    flow.hours_left = 30
    flow.plan("post_agent_no_record")  # one attempt, then its STOP ends the run
    assert run() == STOP and attempts(flow) == 1


# --- rows 3, 4: the credential STOP's one-shot rebuild and N-3 ---------------------------------


def test_m03_m04_credential_stop_rebuild_then_n3_staleness(flow, cli) -> None:
    flow.evidence_override["cluster_credentials"] = credentials(hours_left=-1)
    assert run() == STOP
    stop = last_stop(flow)
    r = invoke("campaign", "rebuild")
    assert r.exit_code == OK and "verified" in r.output, r.output
    assert stop["seq"] in rb.consumed_stops(rb.read_bindings(flow.w.campaign))
    status = json.loads(invoke("campaign", "status").output)  # status shows both views (N-3)
    assert stop["seq"] in status["campaign"]["phase_a"]["refreshed_stops"]
    assert stop["seq"] in status["campaign"]["phase_a"]["consumed_stops"]
    raw = flow.raw()
    assert invoke("campaign", "rebuild").exit_code == REFUSED  # stale: no second rebuild
    assert flow.raw() == raw
    assert run() == STOP  # a rebuild never resolves the STOP
    del flow.evidence_override["cluster_credentials"]
    assert review(stop["seq"]) == OK
    flow.plan("post_agent_no_record")
    assert run() == STOP and attempts(flow) == 1


# --- rows 5, 6, 7: obligation rebuild, failed rebuild (A17), restart after binding -------------


def test_m05_m06_failed_runner_rebuild_then_owner_resume_then_cli_rebuild(flow, cli) -> None:
    flow.plan("dirty")
    flow.fail_physical = True
    assert run() == STOP
    assert "quarantine_rebuild_failed" in last_stop(flow)["reasons"]
    before = counts(flow)
    assert invoke("campaign", "rebuild").exit_code == REFUSED  # A17.1: not before the resume
    assert counts(flow) == before
    assert review(last_stop(flow)["seq"]) == OK
    assert run() == OPERATOR  # rebuild_required: the operator runs `campaign rebuild`
    flow.fail_physical = True
    r = invoke("campaign", "rebuild")
    assert r.exit_code == STOP and "failed" in r.output  # a failed campaign rebuild: A17 STOP
    assert review(last_stop(flow)["seq"]) == OK
    flow.fail_physical = False
    r = invoke("campaign", "rebuild")
    assert r.exit_code == OK and "verified" in r.output, r.output
    flow.plan("post_agent_no_record")
    assert run() == STOP and attempts(flow) == 2


def test_m07_restart_after_a_bound_rebuild(flow, cli) -> None:
    flow.plan("dirty")
    flow.fail_physical = True
    run()
    review(last_stop(flow)["seq"])
    flow.fail_physical = False
    from tests.test_m14b3b2a_phase_a import campaign_rebuild

    with pytest.raises(BaseException, match="bound"):
        campaign_rebuild(flow, checkpoint=crash_at("bound")).run()
    r = invoke("campaign", "run")
    assert r.exit_code == OPERATOR and "rebuild_in_progress" in r.output
    r = invoke("campaign", "rebuild")
    assert r.exit_code == OK and "resumed=True" in r.output, r.output


# --- rows 8-14: per-attempt outcomes through `run` and owner reviews through `review` ----------


def test_m08_m11_pre_run_dirty_is_quarantined_rebuilt_and_retried(flow, cli) -> None:
    flow.plan("dirty", "post_agent_no_record")
    assert run() == STOP
    rebuilt = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert rebuilt and rebuilt[0]["result"] == "verified"
    first, second = reservations(flow)[:2]
    assert (first["fault_id"], first["fault_seed"], first["trial_index"]) == (
        second["fault_id"],
        second["fault_seed"],
        second["trial_index"],
    )  # the same unit, automatically
    assert second["attempt_number"] == 2


def test_m09_post_agent_no_record_stops(flow, cli) -> None:
    flow.plan("post_agent_no_record")
    assert run() == STOP
    assert attempts(flow) == 1


def test_m10_non_r1_pre_agent_no_record_stops_with_zero_cost(flow, cli) -> None:
    flow.plan("pre_agent_no_record")
    assert run() == STOP
    assert attempts(flow) == 1  # A16: attempt and denominator +1, immediate STOP


def test_m12_reattempt_same_unit_through_the_cli(flow, cli) -> None:
    flow.plan("post_agent_no_record")
    run()
    rid = outcomes(flow)[0]["reservation_id"]
    assert reconcile(rid, "0.02") == OK
    assert review(last_stop(flow)["seq"], "resume", "reattempt_same_unit") == OK
    flow.plan("post_agent_no_record")
    assert run() == STOP
    first, second = reservations(flow)[:2]
    assert second["position"] == first["position"] and second["attempt_number"] == 2


def test_m13_leave_missing_through_the_cli(flow, cli) -> None:
    flow.plan("post_agent_no_record")
    run()
    reconcile(outcomes(flow)[0]["reservation_id"], "0.02")
    assert review(last_stop(flow)["seq"], "resume", "leave_missing") == OK
    assert 0 in flow.state().terminally_missing_positions(Role.PHASE_A)


def test_m14_three_attempts_then_only_leave_missing(flow, cli) -> None:
    for _ in range(3):
        flow.plan("post_agent_no_record")
        run()
        reconcile(outcomes(flow)[-1]["reservation_id"], "0.01")
        if len(reservations(flow)) < 3:
            assert review(last_stop(flow)["seq"], "resume", "reattempt_same_unit") == OK
    raw = flow.raw()
    assert review(last_stop(flow)["seq"], "resume", "reattempt_same_unit") == REFUSED
    assert flow.raw() == raw
    assert review(last_stop(flow)["seq"], "resume", "leave_missing") == OK


# --- rows 15-17: termination and accounting through the CLI ------------------------------------


def test_m15_terminate_ends_progression_and_survives_restart(flow, cli) -> None:
    flow.plan("post_agent_no_record")
    run()
    reconcile(outcomes(flow)[0]["reservation_id"], "0.02")
    assert review(last_stop(flow)["seq"], "terminate", "leave_missing") == OK
    raw = flow.raw()
    assert run() == TERMINATED and run() == TERMINATED
    assert flow.raw() == raw


def test_m16_cost_overrun_stops_once(flow, cli) -> None:
    flow.plan("post_agent_no_record")
    run()
    rid = outcomes(flow)[0]["reservation_id"]
    assert reconcile(rid, "0.30") == OK
    overrun = [s for s in flow.events() if s["kind"] == "campaign_stopped" and s["reasons"] == [
        "admission_or_budget"
    ]]  # fmt: skip
    assert len(overrun) == 1
    raw = flow.raw()
    assert reconcile(rid, "0.40") == REFUSED and flow.raw() == raw


def test_m17_unresolved_reconciliation_exhausts_the_cap(flow, cli) -> None:
    flow.plan("post_agent_no_record")
    run()
    assert reconcile(outcomes(flow)[0]["reservation_id"], None) == OK
    assert review(last_stop(flow)["seq"], "resume", "reattempt_same_unit") == OK
    assert run() == STOP
    assert last_stop(flow)["reasons"] == ["admission_or_budget"]


# --- rows 19, 20: locks (CLI); further rows in test_m14b3b2b1_phase_a.py -------------------------


def test_m19_a_run_holding_the_lock_blocks_open_and_qualify_too(tmp_path, monkeypatch) -> None:
    world = ProdWorld(tmp_path, monkeypatch)
    world.qualification_success()
    with other_process_holding(world.campaign):
        r = invoke("campaign", "open")
        assert r.exit_code == REFUSED and "OperationLocked" in r.output
    assert not world.manifest.exists()
    assert invoke("campaign", "open").exit_code == OK  # released: the same open succeeds


def test_m19_an_interrupted_run_leaves_no_lock_and_recovers(flow, cli) -> None:
    flow.plan("complete")
    flow.checkpoint = crash_at("started")
    with pytest.raises(Crash):
        flow.svc.step()
    assert not (flow.w.campaign / ".campaign-operation.lock").exists()
    flow.checkpoint = lambda name: None
    flow.plan("post_agent_no_record")
    run()
    started = [e for e in flow.events() if e["kind"] == "attempt_started"]
    assert len({e["reservation_id"] for e in started}) == len(started)  # no duplicate start
