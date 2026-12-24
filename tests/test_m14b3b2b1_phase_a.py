"""M14B-3b-2b-1: `safeops campaign run | rebuild | review | reconcile` over B3b-2a's real domain
services, and the entry carry-forwards BIND-N1 and MUT-R2-N1 (the B3b-2a handover; decision 0047
A15, A16, A17, A19.6, A19.9; owner rulings for B3b-2a).

The CLI runs in process over the real Typer app. `production()` is pointed at B3b-2a's fabricated
opened campaign (PFlow: real PhaseACampaign, real CampaignRebuild, real B1 manifest; the cluster,
provider and runner behaviours are its fakes), so these tests prove the command layer delegates to
the reviewed services and reports their exits without altering accounting. The production
factories themselves are pinned in test_m14b3b2b1_wiring.py. Offline: no provider, no cluster."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from m14b3a_fakes import offline_reader
from m14b3b2a_fakes import PFlow, other_process_holding, write_marker
from m14b3b2b1_fakes import invoke

from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.execution import quarantine as qu
from tests.test_m14b3b2a_phase_a import (
    Backend,
    Crash,
    campaign_rebuild,
    crash_at,
    reservations,
    restart,
    stops,
)

OK, STOP, OPERATOR, REFUSED, INTEGRITY = 0, 13, 14, 12, 16


@dataclass(frozen=True)
class _Where:
    campaign_dir: Path
    qualification_root: Path
    repo_root: Path

    @property
    def manifest_path(self) -> Path:
        return self.campaign_dir / "manifest.jsonl"


class FlowProduction:
    """The production graph's surface (`where`, `conditions`, `environ`, `phase_a`, `rebuild`)
    over the fabricated campaign: each command gets a fresh service, as a new process would."""

    def __init__(self, flow: PFlow) -> None:
        self.flow = flow
        self.where = _Where(flow.w.campaign, flow.qw.root, flow.w.root)
        self.conditions = flow.conditions
        self.environ = flow.environ
        self.backends: list[Backend] = []

    def phase_a(self) -> pa.PhaseACampaign:
        return restart(self.flow)

    def rebuild(self, qualification_run_ids):
        assert qualification_run_ids == frozenset({self.flow.qrid})  # from retained state only
        be = Backend(self.flow)
        self.backends.append(be)
        return campaign_rebuild(self.flow, be)


@pytest.fixture
def flow(tmp_path, monkeypatch) -> PFlow:
    offline_reader(monkeypatch)
    return PFlow(tmp_path)


@pytest.fixture
def cli(flow, monkeypatch) -> FlowProduction:
    graph = FlowProduction(flow)
    monkeypatch.setattr(prod_mod, "production", lambda environ=None: graph)
    return graph


def counts(flow: PFlow) -> dict:
    """The accounting a command must never alter by itself (before/after evidence)."""
    state = flow.state()
    return {
        "events": len(flow.events()),
        "reservations": len(reservations(flow)),
        "started": sum(1 for e in flow.events() if e["kind"] == "attempt_started"),
        "stops": len(stops(flow)),
        "necessities": state.rebuild_necessity_count,
        "physical": flow.rebuilds,
        "discards": state.discard_report(pa.Role.PHASE_A),
    }


# --- run / review / reconcile through the CLI ----------------------------------------------------


def test_run_through_the_cli_reports_each_attempt_and_its_exit(flow, cli) -> None:
    flow.plan("complete", "post_agent_no_record")
    r = invoke("campaign", "run")
    assert r.exit_code == STOP, r.output
    assert "position 0" in r.output and "exit stopped" in r.output
    assert len(reservations(flow)) == 2 and len(stops(flow)) == 1


def test_review_through_the_cli_records_exactly_one_owner_review(flow, cli) -> None:
    flow.plan("post_agent_no_record")
    assert invoke("campaign", "run").exit_code == STOP
    stop = stops(flow)[-1]["seq"]
    before = counts(flow)
    r = invoke(
        "campaign", "review", "--manifest", "campaign", "--stop", str(stop),
        "--disposition", "resume", "--unit-disposition", "leave_missing", "--note", "offline",
    )  # fmt: skip
    assert r.exit_code == OK, r.output
    after = counts(flow)
    assert after["events"] == before["events"] + 1
    same = ("reservations", "started", "stops", "necessities", "physical")
    assert {k: after[k] for k in same} == {k: before[k] for k in same}
    for k in ("attempts", "discarded_attempts"):  # the review changes no attempt or denominator
        assert after["discards"][k] == before["discards"][k]
    assert flow.events()[-1]["kind"] == "owner_review"


def test_a_refused_review_changes_nothing(flow, cli) -> None:
    flow.plan("complete")
    flow.svc.step()
    before, raw = counts(flow), flow.raw()
    r = invoke(
        "campaign", "review", "--manifest", "campaign", "--stop", "1",
        "--disposition", "resume", "--note", "no such STOP",
    )  # fmt: skip
    assert r.exit_code == REFUSED and flow.raw() == raw and counts(flow) == before


def test_reconcile_through_the_cli_reaches_b3a_reconciliation(flow, cli) -> None:
    flow.plan("provider")
    invoke("campaign", "run")
    unreconciled = [
        e
        for e in flow.events()
        if e["kind"] == "attempt_accounted" and e["accounting"] == "unreconciled"
    ]
    assert unreconciled
    rid = unreconciled[-1]["reservation_id"]
    r = invoke(
        "campaign", "reconcile", "--manifest", "campaign", "--attempt", rid,
        "--amount-usd", "0.01", "--source-category", "usage_record", "--reference", "console-row-1",
    )  # fmt: skip
    assert r.exit_code == OK, r.output
    accounted = [e for e in flow.events() if e["kind"] == "attempt_accounted"]
    assert accounted[-1]["accounting"] == "reconciled" and accounted[-1]["reservation_id"] == rid


def test_a_malformed_reconciliation_refuses_before_any_write(flow, cli) -> None:
    flow.plan("provider")
    invoke("campaign", "run")
    raw = flow.raw()
    r = invoke(
        "campaign", "reconcile", "--manifest", "campaign", "--attempt", "not-a-uuid",
        "--amount-usd", "0.01", "--source-category", "usage_record", "--reference", "ref-1",
    )  # fmt: skip
    assert r.exit_code == REFUSED and flow.raw() == raw
    assert not (flow.w.campaign / "reconciliations").exists()


# --- BIND-N1: conflicting bindings fail closed before any reservation (also via the CLI) ---------


def _conflicting_bindings(flow: PFlow) -> None:
    """The BIND-N1 / RM-9 construction (ADVERSE INTEGRITY FIXTURE, unreachable without forged
    files): a second well-formed runner-quarantine binding forged for an earlier attempt."""
    from safeops.experiment.campaign.durable import canonical

    flow.plan("complete")
    flow.svc.step()
    flow.plan("dirty")
    flow.checkpoint = crash_at("outcome")
    flow.svc = flow.service()
    with pytest.raises(Crash):
        flow.svc.step()
    rid = reservations(flow)[-1]["reservation_id"]
    doc = json.loads(qu.started_path(flow.w.campaign, rid).read_bytes())
    r0 = reservations(flow)[0]
    forged = dict(doc)
    for k in ("reservation_id", "run_id", "position", "fault_id", "fault_seed", "trial_index"):
        forged[k] = r0[k]
    forged["attempt_number"] = r0["attempt_number"]
    forged["prior_instance"] = r0["cluster_instance"]
    qu.started_path(flow.w.campaign, r0["reservation_id"]).write_bytes(canonical(forged))
    flow.checkpoint = lambda name: None
    assert len(qu.unrecorded_quarantines(flow.w.campaign, flow.raw())) == 2


def test_bind_n1_cli_rebuild_and_run_fail_closed_before_any_reservation(flow, cli) -> None:
    _conflicting_bindings(flow)
    before, raw = counts(flow), flow.raw()
    r = invoke("campaign", "rebuild")
    assert r.exit_code == REFUSED and "inconsistent" in r.output, r.output
    assert flow.raw() == raw  # the refused rebuild wrote nothing
    r = invoke("campaign", "run")
    assert r.exit_code in (REFUSED, INTEGRITY), r.output  # an operator error, never an attempt
    after = counts(flow)
    # only the interrupted attempt's own settlement may be retained (BIND-N1's "after legitimate
    # settlement accounting"); no reservation, start, rebuild or physical mutation follows
    for k in ("reservations", "started", "necessities", "physical"):
        assert after[k] == before[k], k
    assert all(be.mutations == 0 for be in cli.backends)
    assert rb.read_bindings(flow.w.campaign) == ()


def test_bind_n1_a_repeated_cli_run_never_retries_or_bypasses(flow, cli) -> None:
    _conflicting_bindings(flow)
    assert invoke("campaign", "run").exit_code in (REFUSED, INTEGRITY)
    raw, before = flow.raw(), counts(flow)
    for _ in range(3):
        assert invoke("campaign", "run").exit_code in (REFUSED, INTEGRITY)
    assert flow.raw() == raw and counts(flow) == before


# --- the worker's own quarantine is an operational block (Repair 2) -----------------------------


def test_an_unattributable_marker_blocks_run_without_charging_a_unit(flow, cli) -> None:
    write_marker(flow.marker, "a foreign writer")
    before, raw = counts(flow), flow.raw()
    r = invoke("campaign", "run")
    assert r.exit_code == OPERATOR, r.output
    assert "worker_quarantined" in r.output and "no unit was charged" in r.output
    assert "detail:" in r.output
    assert flow.raw() == raw and counts(flow) == before and flow.marker.is_file()


# --- P6 through the CLI: recovered by re-verification, never a second physical rebuild ----------


def test_p6_cli_rebuild_recovers_by_reverification_only(flow, cli) -> None:
    from tests.test_m14b3b2a_phase_a import _crash_dirty

    _crash_dirty(flow, "outcome")  # the runner's physical rebuild happened; its result unretained
    assert flow.rebuilds == 1
    r = invoke("campaign", "rebuild")
    assert r.exit_code == OK, r.output
    assert "re-verification only (no physical rebuild): verified" in r.output
    assert flow.rebuilds == 1 and all(be.mutations == 0 for be in cli.backends)
    assert flow.state().rebuild_necessity_count == 1
    verified = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert len(verified) == 1 and verified[0]["result"] == "verified"


def test_rm15g_a_failed_reverification_recovery_is_a_stop_never_success(flow, cli) -> None:
    """Repair 1 (review F-04, RM-15g): an unrecorded runner-quarantine rebuild whose
    re-verification fails is recorded FAILED, reported as STOP (13), never success; A17's STOP
    stays retained (restart reports it again), the worker's marker is not cleared without
    authority, no physical rebuild or new reservation happens and no unit is charged."""
    from tests.test_m14b3b2a_phase_a import _crash_dirty

    rid = _crash_dirty(flow, "outcome")
    assert flow.rebuilds == 1
    flow.observe_override["bootstrap_clean"] = False  # the re-verification observes a dirty cluster
    before_res, before_stops = reservations(flow), stops(flow)
    r = invoke("campaign", "rebuild")
    assert r.exit_code == STOP and r.exit_code != OK, r.output
    assert f"recovered the runner-quarantine rebuild of reservation {rid}" in r.output
    assert "re-verification only (no physical rebuild): failed" in r.output
    assert flow.rebuilds == 1 and all(be.mutations == 0 for be in cli.backends)
    rebuilt = [e for e in flow.events() if e["kind"] == "cluster_rebuilt"]
    assert len(rebuilt) == 1 and rebuilt[0]["result"] == "failed"
    assert reservations(flow) == before_res  # no new reservation, no unit charged
    assert len(stops(flow)) == len(before_stops) + 1  # A17's failed-rebuild STOP, retained
    state = flow.state()
    assert state.stopped() and state.closed is None
    r = invoke("campaign", "run")  # restart: the STOP still holds
    assert r.exit_code == STOP, r.output
    assert reservations(flow) == before_res


# --- N-8 through the CLI: a held campaign lock refuses every mutating command -------------------


@pytest.mark.parametrize(
    "args",
    [
        ("campaign", "run"),
        ("campaign", "rebuild"),
        ("campaign", "review", "--manifest", "campaign", "--stop", "1", "--disposition", "resume",
         "--note", "x"),
        ("campaign", "reconcile", "--manifest", "campaign", "--attempt", str(uuid.uuid4()),
         "--amount-usd", "0.01", "--source-category", "usage_record", "--reference", "ref-1"),
    ],
    ids=["run", "rebuild", "review", "reconcile"],
)  # fmt: skip
def test_a_held_campaign_lock_refuses_and_writes_nothing(flow, cli, args) -> None:
    flow.plan("complete")
    flow.svc.step()
    before, raw = counts(flow), flow.raw()
    with other_process_holding(flow.w.campaign):
        r = invoke(*args)
    assert r.exit_code == REFUSED and "OperationLocked" in r.output, r.output
    assert flow.raw() == raw and counts(flow) == before


def test_the_command_layer_never_takes_a_campaign_lock_itself() -> None:
    """N-8: the flows and the CLI call only the services' own locked operations; no reverse or
    nested acquisition can be introduced here."""
    import ast

    repo = Path(__file__).resolve().parent.parent
    for rel in (
        "safeops/cli.py",
        "safeops/experiment/campaign/execution/commands.py",
        "safeops/experiment/campaign/execution/production.py",
    ):
        tree = ast.parse((repo / rel).read_text())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for word in ("campaign_lock", "qualification_lock", "campaign_operation"):
            assert word not in names and word not in attrs, (rel, word)


# --- MUT-R2-N1: exactly one matching binding ---------------------------------------------------


def _resume_every_stop(flow: PFlow) -> None:
    """The owner resumes every retained STOP (the second rebuild necessity's condition-4 STOP), so
    the next step reaches the worker-quarantine check (A15.3, A15.4)."""
    from safeops.experiment.campaign.manifest import ReviewDisposition

    svc = restart(flow)
    while flow.state().unresolved_stops:
        seq = flow.state().unresolved_stops[0].seq
        svc.review(stop_seq=seq, disposition=ReviewDisposition.RESUME, unit_disposition=None,
                   note="offline")  # fmt: skip


def _two_verified_bindings_sharing_the_marker(flow: PFlow, monkeypatch) -> str:
    """BRANCH-SPECIFIC CONSTRUCTION (an integrity-adverse state, not an ordinary history): two real
    runner quarantines, each with its own VERIFIED cluster_rebuilt; the second is interrupted
    inside quarantine_and_rebuild (its marker stays) and recovered by A19.6. Reservation ids are
    issued in decreasing order, so the LATEST binding is first in name order. The earlier binding
    is then forged to name the same marker digest. Returns the shared digest."""
    n = {"i": 0}

    def decreasing() -> str:
        n["i"] += 1
        return str(uuid.UUID(int=2**100 - n["i"], version=4))

    flow.new_id = decreasing
    flow.plan("dirty_post")
    restart(flow).step()  # binding 1, quarantine completed, own rebuild VERIFIED
    real = qu.QuarantineAttempt.rebuild

    def rebuild(self) -> None:
        real(self)
        raise Crash("inside quarantine_and_rebuild, after the seam")

    monkeypatch.setattr(qu.QuarantineAttempt, "rebuild", rebuild)
    flow.plan("dirty_post")
    with pytest.raises(Crash):
        restart(flow).step()
    monkeypatch.setattr(qu.QuarantineAttempt, "rebuild", real)
    restart(flow).recover()  # binding 2's own rebuild recovered: VERIFIED and the latest
    _resume_every_stop(flow)
    shared = hashlib.sha256(flow.marker.read_bytes()).hexdigest()
    bindings = qu.read_quarantine_bindings(flow.w.campaign, flow.raw())
    assert len(bindings) == 2
    latest, earlier = bindings  # name order: the latest first
    assert latest.marker_sha256 == shared and earlier.marker_sha256 != shared
    from safeops.experiment.campaign.durable import canonical

    path = qu.started_path(flow.w.campaign, earlier.reservation_id)
    doc = json.loads(path.read_bytes())
    doc["environment_marker_sha256"] = shared
    path.write_bytes(canonical(doc))
    return shared


def test_mut_r2_n1_exactly_one_matching_binding_is_required(flow, monkeypatch) -> None:
    """Zero matches and two matches never attribute; exactly one valid match does. With two
    matches the latest is first in name order, so a first-match rule would wrongly attribute and
    clear; the candidate refuses, keeps the marker and reserves nothing."""
    shared = _two_verified_bindings_sharing_the_marker(flow, monkeypatch)
    raw = flow.raw()
    calls = {"n": 0}
    real_own = qu.own_record

    def spy(events, bindings, rid):
        calls["n"] += 1
        return real_own(events, bindings, rid)

    monkeypatch.setattr(qu, "own_record", spy)
    assert qu.attributed_binding(flow.w.campaign, raw, "0" * 64) is None  # zero matches
    assert qu.attributed_binding(flow.w.campaign, raw, shared) is None  # two matches
    assert calls["n"] == 0  # refused at the exact-one predicate, before any own-record check
    before = counts(flow)
    report = restart(flow).step()
    assert report.exit is pa.Exit.WORKER_QUARANTINED
    assert flow.marker.is_file() and counts(flow) == before  # no clear, no innocent-unit charge
    assert not any((flow.w.campaign / qu.LEDGER_DIR).glob("*.cleared.json"))


def test_mut_r2_n1_the_single_genuine_match_follows_the_approved_path(flow, monkeypatch) -> None:
    """Control: the same history without the forged second match attributes the marker to the
    latest binding, clears it only after clean verification and lets the next unit reserve."""
    n = {"i": 0}

    def decreasing() -> str:
        n["i"] += 1
        return str(uuid.UUID(int=2**100 - n["i"], version=4))

    flow.new_id = decreasing
    flow.plan("dirty_post")
    restart(flow).step()
    real = qu.QuarantineAttempt.rebuild

    def rebuild(self) -> None:
        real(self)
        raise Crash("inside quarantine_and_rebuild, after the seam")

    monkeypatch.setattr(qu.QuarantineAttempt, "rebuild", rebuild)
    flow.plan("dirty_post")
    with pytest.raises(Crash):
        restart(flow).step()
    monkeypatch.setattr(qu.QuarantineAttempt, "rebuild", real)
    restart(flow).recover()
    _resume_every_stop(flow)
    shared = hashlib.sha256(flow.marker.read_bytes()).hexdigest()
    latest = qu.read_quarantine_bindings(flow.w.campaign, flow.raw())[0]
    assert qu.attributed_binding(flow.w.campaign, flow.raw(), shared) == latest
    nres = len(reservations(flow))
    flow.plan("complete")
    assert restart(flow).step().exit is pa.Exit.ATTEMPTED
    assert not flow.marker.exists() and len(reservations(flow)) == nres + 1
