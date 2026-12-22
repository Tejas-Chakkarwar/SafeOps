"""M14B-3a Repair 1: regression tests for the independent review's findings F-1, F-2, NB-1 and
NB-2 (decision 0047 §9, §10, §12; A18.3-A18.6; A19.1-A19.5). Offline: fabricated freeze,
evidence and capacity proof (A19.8); the provider is the in-process SDK transport; no cluster.

- F-1: provenance is decided before the C1-C4 family state. A HEAD that is not the frozen
  commit, or a dirty tree, is a §9 condition-6 failure that the M14B-2 evaluator refuses with
  its STOP (one atomic publication, A19.5), never a record-nothing family-state refusal, even
  when the families are not QUALIFIED at the moved HEAD.
- F-2 (owner ruling, Repair 1): campaign opening is fail-closed on qualification accounting.
  A §10 success ends attempt-making at once; campaign-opening authority (a `succeeded` close,
  re-derived by `require_qualification_success`) needs every retained started attempt
  RECONCILED, no UNRESOLVED accounting, no required or unresolved STOP, no termination and the
  cap not exhausted. A later overrun after a success is an A18.4 STOP.
- NB-1: every directory level created above the agent-stage marker is fsynced with its parent
  before any provider request can be made.
- NB-2: the reconciliation evidence is cross-checked against the accounting at the successful
  close and in `require_qualification_success`."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from m14b3a_fakes import QWorld, Server, offline_reader, surface
from test_m14b3a_execution import AID, RID, Rig
from test_m14b3a_qualification_flow import SUCCESS, Flow

from safeops.experiment.campaign import durable as du
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.manifest import Accounting, ReviewDisposition, serialize_event
from safeops.experiment.runner import PostAgentDiscard
from tests.m11b4c_fakes import tool_use, usage, valid_action
from tests.test_m9b1_adapter import Clock, status

R, T = ReviewDisposition.RESUME, ReviewDisposition.TERMINATE
MOVED = "4" * 40  # HEAD B; the freeze names HEAD A (m14b1 COMMIT)
NOT_QUALIFIED = (("C1", "invalidated"), ("C2", "invalidated"))  # no family QUALIFIED at B


def kinds(raw: bytes) -> list[str]:
    return [e["kind"] for e in q.parse(raw)]


def rec(aid: str, amount: str | None, result: str = "reconciled", role="qualification"):
    return rc.check(
        {
            "format": rc.RECONCILIATION_FORMAT,
            "format_version": 1,
            "attempt_id": aid,
            "role": role,
            "result": result,
            "amount_usd": amount,
            "source_category": "usage_record",
            "reference": "console usage export 2027-01-10",
            "recorded_at": "2027-01-11T00:00:00Z",
        }
    )


@pytest.fixture
def qw(tmp_path) -> QWorld:
    return QWorld(tmp_path)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    offline_reader(monkeypatch)  # the M6 fake reader and a placeholder that is no credential


@pytest.fixture
def flow(tmp_path) -> Flow:
    return Flow(tmp_path)


# =================================================================================================
# F-1: provenance first
# =================================================================================================


def _assert_condition_6_refusal(raw: bytes, *, started: int = 0) -> None:
    events = q.parse(raw)
    refusal, stop = events[-2], events[-1]
    assert (refusal["kind"], refusal["check"]) == ("admission_refused", "c6-freeze-or-provenance")
    assert stop["kind"] == "qualification_stopped"
    assert stop["reasons"] == ["freeze_or_provenance_mismatch"]
    assert stop["trigger_seq"] == refusal["seq"]
    state = q.load(raw)
    assert state.started == started  # a refusal consumes no attempt (A18.5)
    assert list(state.unresolved) == [stop["seq"]]  # the STOP awaits its owner review


@pytest.mark.parametrize(
    "case",
    [
        dict(surf=dict(head=MOVED), source={"commit": MOVED, "tree_clean": True}),
        dict(surf=dict(clean=False), source={"commit": None, "tree_clean": False}),
    ],
    ids=["moved_head", "dirty_tree"],
)
def test_f1_provenance_failure_at_an_admission_is_a_retained_condition_6_refusal(qw, case):
    loaded = qw.open()
    loaded, aid, _ = qw.reserve(loaded)
    source = dict(case["source"])
    if source["commit"] is None:
        source["commit"] = loaded.state.campaign_commit
    result = qw.admit(loaded, surf=surface(**case["surf"]), source=source)
    assert not result.decision.accepted
    _assert_condition_6_refusal(result.loaded.raw)
    assert result.loaded.state.attempts[aid].stage is q.QStage.REFUSED
    with pytest.raises(q.QualificationRefused, match="STOP"):
        qw.reserve(result.loaded)  # an owner review is required before the next reservation


def test_f1_moved_head_with_no_family_qualified_at_the_new_head_is_still_condition_6(qw):
    """Mandatory: the manifest's frozen source is HEAD A, the repository is at HEAD B, and the
    family state at B is not QUALIFIED. Still a condition-6 provenance failure."""
    loaded = qw.open()
    assert loaded.state.campaign_commit != MOVED
    loaded, _, _ = qw.reserve(loaded)
    surf = surface(head=MOVED, families=NOT_QUALIFIED)
    result = qw.admit(loaded, surf=surf, source={"commit": MOVED, "tree_clean": True})
    _assert_condition_6_refusal(result.loaded.raw)
    assert "family" not in q.parse(result.loaded.raw)[-1]["detail"]


def test_f1_service_moved_head_and_unqualified_families_go_through_admission(flow):
    flow.open()
    flow.surface = surface(head=MOVED, families=NOT_QUALIFIED)
    good = flow.w.evidence
    flow.w.evidence = lambda **kw: good(source={"commit": MOVED, "tree_clean": True}, **kw)
    result = flow.svc.attempt()
    assert not result.admitted and result.status is None
    raw = flow.loaded().raw
    assert kinds(raw)[-3:] == ["attempt_reserved", "admission_refused", "qualification_stopped"]
    _assert_condition_6_refusal(raw)
    assert flow.servers == [] and flow.runners == []  # nothing ran, no provider request


def test_f1_service_dirty_tree_goes_through_admission(flow):
    loaded = flow.open()
    flow.surface = surface(clean=False, families=NOT_QUALIFIED)
    good = flow.w.evidence
    commit = loaded.state.campaign_commit
    flow.w.evidence = lambda **kw: good(source={"commit": commit, "tree_clean": False}, **kw)
    result = flow.svc.attempt()
    assert not result.admitted
    _assert_condition_6_refusal(flow.loaded().raw)
    assert flow.servers == [] and flow.runners == []


def test_f1_the_provenance_refusal_and_its_stop_are_one_publication(qw, monkeypatch):
    loaded = qw.open()
    loaded, _, _ = qw.reserve(loaded)
    before = loaded.raw
    calls = []
    real = q.publish

    def failing(path, old, new, load):
        calls.append(new)
        raise OSError("injected publication failure")

    monkeypatch.setattr(q, "publish", failing)
    with pytest.raises(OSError, match="injected"):
        qw.admit(loaded, surf=surface(head=MOVED), source={"commit": MOVED, "tree_clean": True})
    assert len(calls) == 1 and q.read(loaded.qdir).raw == before  # neither event retained
    monkeypatch.setattr(q, "publish", lambda *a: (calls.append(a[2]), real(*a))[1])
    result = qw.admit(
        loaded, surf=surface(head=MOVED), source={"commit": MOVED, "tree_clean": True}
    )
    assert len(calls) == 2 and kinds(calls[1])[-2:] == [
        "admission_refused",
        "qualification_stopped",
    ]
    _assert_condition_6_refusal(result.loaded.raw)


@pytest.mark.parametrize(
    "families",
    [
        tuple((f, q.FAMILY_QUALIFIED) for f in ("C2", "C3", "C4")),  # C1 missing
        (("C1", "qualified"), ("C2", "invalidated"), ("C3", "qualified"), ("C4", "qualified")),
    ],
    ids=["missing_c1", "c2_not_qualified"],
)
def test_f1_a_genuine_family_failure_at_the_frozen_head_records_nothing(flow, families):
    flow.open()
    before = flow.loaded().raw
    flow.surface = surface(families=families)
    with pytest.raises(q.QualificationRefused, match="not QUALIFIED"):
        flow.svc.attempt()
    assert flow.loaded().raw == before  # no reservation, no refusal, no STOP
    assert flow.runners == [] and flow.servers == []


def test_f1_an_intrinsic_family_failure_at_the_frozen_head_records_nothing(qw):
    loaded = qw.open()
    loaded, aid, _ = qw.reserve(loaded)
    before = loaded.raw
    with pytest.raises(q.QualificationRefused, match="family_state_not_evaluated_at_head"):
        qw.admit(loaded, surf=surface(evaluated="2" * 40))  # evaluated at another commit
    after = q.read(loaded.qdir)
    assert after.raw == before and not after.state.unresolved and after.state.started == 0


@pytest.mark.parametrize(
    "surf", [dict(head=MOVED), dict(clean=False)], ids=["moved_head", "dirty_tree"]
)
def test_f1_opening_on_a_provenance_failure_creates_no_manifest(flow, surf):
    flow.surface = surface(**surf, families=NOT_QUALIFIED)
    with pytest.raises(q.QualificationRefused):
        flow.open()
    assert not flow.root.exists() or list(flow.root.iterdir()) == []  # no fake retained STOP


def test_f1_disagreeing_provenance_observations_fail_closed_with_nothing_recorded(qw):
    """The surface sees a moved HEAD, the admission evidence does not: no acceptance, and no
    fabricated condition-6 refusal (the evaluator's decision is never overridden)."""
    loaded = qw.open()
    loaded, aid, _ = qw.reserve(loaded)
    before = loaded.raw
    with pytest.raises(q.QualificationRefused):
        qw.admit(loaded, surf=surface(head=MOVED))
    after = q.read(loaded.qdir)
    assert after.raw == before and after.state.pending().attempt_id == aid


# =================================================================================================
# F-2: success, attempt-making and campaign-opening authority
# =================================================================================================

RETRIED = (tool_use(1, usage(5)), lambda: status(529, "overloaded_error"), valid_action)


def _require(flow) -> frozenset:
    return q.require_qualification_success(flow.root, flow.svc.qdir.name)


def _success_pending_accounting(flow):
    """Case B's state: a §10 success whose accounting is UNRECONCILED (a provider_error row)."""
    flow.open()
    flow.script(*RETRIED)
    result = flow.svc.attempt()
    assert result.succeeded and result.accounting is Accounting.UNRECONCILED
    return result


def test_f2_case_a_immediate_clean_success_authorizes_opening(flow):
    flow.open()
    flow.script(*SUCCESS)
    result = flow.svc.attempt()
    assert result.succeeded and result.accounting is Accounting.RECONCILED
    loaded = flow.loaded()
    assert loaded.state.closed["basis"] == "succeeded" and not loaded.state.stopped()
    assert loaded.state.success_problems() == ()
    assert _require(flow) == frozenset({result.run_id})
    with pytest.raises(q.QualificationRefused):
        flow.svc.attempt()  # no further attempt


def test_f2_case_b_a_success_pending_accounting_has_no_opening_authority(flow):
    result = _success_pending_accounting(flow)
    loaded = flow.loaded()
    assert loaded.state.succeeded_attempt == result.attempt_id  # the §10 evidence is retained
    assert loaded.state.closed is None  # no successful close while UNRECONCILED
    assert not loaded.state.unresolved  # and no fabricated failed-attempt STOP
    with pytest.raises(q.QualificationRefused):
        _require(flow)


def test_f2_case_b_no_further_attempt_while_accounting_is_pending(flow):
    _success_pending_accounting(flow)
    loaded = flow.loaded()
    assert loaded.state.closed is None  # attempt-making ended by the success itself, not a close
    assert (
        loaded.state.may_reserve()
        == "the qualification succeeded; no later attempt is made (A19.2)"
    )
    with pytest.raises(q.QualificationRefused, match="succeeded"):
        flow.svc.attempt()
    assert q.read(flow.svc.qdir).raw == loaded.raw and loaded.state.started == 1


def test_f2_case_c_a_later_reconciliation_within_the_reservation_authorizes(flow):
    result = _success_pending_accounting(flow)
    assert flow.loaded().state.closed is None
    loaded = flow.svc.reconcile(rec(result.attempt_id, "0.20"))
    assert loaded.state.closed["basis"] == "succeeded"
    assert _require(flow) == frozenset({result.run_id})
    with pytest.raises(q.QualificationRefused):
        flow.svc.attempt()  # no new qualification attempt
    assert flow.loaded().state.started == 1


def _overrun_after_success(flow, amount="0.40"):
    result = _success_pending_accounting(flow)
    loaded = flow.svc.reconcile(rec(result.attempt_id, amount))
    stops = [loaded.state.stops[s] for s in loaded.state.unresolved]
    assert [s.reasons for s in stops] == [(q.QStopReason.ADMISSION_OR_BUDGET,)]  # A18.4
    assert loaded.state.closed is None
    return result, stops[0].seq


def test_f2_case_d_a_later_reconciliation_above_the_reservation_stops(flow):
    result, stop = _overrun_after_success(flow)
    assert "cost_overrun" in q.parse(flow.loaded().raw)[stop]["detail"]
    assert flow.loaded().state.succeeded_attempt == result.attempt_id  # still successful evidence
    with pytest.raises(q.QualificationRefused):
        _require(flow)
    with pytest.raises(q.QualificationRefused):
        flow.svc.attempt()


def test_f2_case_d1_resume_resolves_the_overrun_stop_only(flow):
    result, stop = _overrun_after_success(flow)
    loaded = flow.svc.review(stop_seq=stop, disposition=R, note="overrun reviewed")
    assert loaded.state.closed["basis"] == "succeeded"  # every condition holds now
    assert _require(flow) == frozenset({result.run_id})
    with pytest.raises(q.QualificationRefused, match="succeeded|closed"):
        flow.svc.attempt()  # resume never permits another qualification attempt
    assert flow.loaded().state.started == 1


def test_f2_case_d1_resume_never_overrides_an_exhausted_cap(flow):
    result, stop = _overrun_after_success(flow, amount="1.20")
    loaded = flow.svc.review(stop_seq=stop, disposition=R, note="overrun reviewed")
    assert loaded.state.closed is None
    assert loaded.state.success_problems() == ("qualification_cap_exhausted",)
    with pytest.raises(q.QualificationRefused):
        _require(flow)
    with pytest.raises(q.QualificationRefused, match="succeeded"):
        flow.svc.attempt()


def test_f2_case_d2_terminate_permanently_denies_opening(flow):
    result, stop = _overrun_after_success(flow)
    loaded = flow.svc.review(stop_seq=stop, disposition=T, note="overrun: terminate")
    assert loaded.state.closed is None and "terminated" in loaded.state.success_problems()
    loaded = flow.svc.close_failed()
    assert loaded.state.closed["basis"] == "failed"
    with pytest.raises(q.QualificationRefused):
        _require(flow)
    with pytest.raises(q.QualificationRefused):
        flow.svc.attempt()
    a = loaded.state.attempts[result.attempt_id]
    assert (a.accounting, a.cost_usd) == (Accounting.RECONCILED, "0.40")  # truthful evidence


def test_f2_case_e_unresolved_accounting_denies_opening(flow):
    result = _success_pending_accounting(flow)
    loaded = flow.svc.reconcile(rec(result.attempt_id, None, result="unresolved"))
    assert loaded.state.attempts[result.attempt_id].accounting is Accounting.UNRESOLVED
    assert loaded.state.closed is None and not loaded.state.stopped()
    assert loaded.state.success_problems() == (
        f"attempt_unresolved_cap_exhausted:{result.attempt_id}",
    )
    with pytest.raises(q.QualificationRefused):
        _require(flow)
    with pytest.raises(q.QualificationRefused, match="succeeded"):
        flow.svc.attempt()


def test_f2_case_f_earlier_failed_attempt_reconciled_then_success_authorizes(qw):
    loaded = qw.open()
    loaded, a1, r1 = qw.started(loaded)
    loaded = qw.outcome(loaded, r1, ok=False)
    loaded = qw.account(loaded, a1, Accounting.UNRECONCILED, "0.10")
    loaded = q.record_required_stop(loaded, at=qw.at())
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded = rc.reconcile_qualification(loaded, rec(a1, "0.10"))  # attempt 1 RECONCILED
    loaded, a2, r2 = qw.started(loaded)
    loaded = qw.outcome(loaded, r2, ok=True)
    loaded = qw.account(loaded, a2, Accounting.RECONCILED, "0.05")
    loaded = q.close(loaded, at=qw.at())
    assert q.require_qualification_success(qw.root, loaded.qdir.name) == {r1, r2}


def _accept_bypassing_admission(qw, loaded):
    """A fabricated log (the fold permits it; the M14B-2 evaluator would refuse it, condition 5,
    attempt_unreconciled): attempt 2 accepted while attempt 1 is UNRECONCILED."""
    loaded, aid, rid = qw.reserve(loaded)
    loaded = q._append(loaded, q.QEventKind.ACCEPTED, qw.at(), attempt_id=aid)
    return q.start(loaded, at=qw.at()), aid, rid


def _success_while_attempt_1_unreconciled(qw):
    loaded = qw.open()
    loaded, a1, r1 = qw.started(loaded)
    loaded = qw.outcome(loaded, r1, ok=False)
    loaded = qw.account(loaded, a1, Accounting.UNRECONCILED, "0.10")
    loaded = q.record_required_stop(loaded, at=qw.at())
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded, a2, r2 = _accept_bypassing_admission(qw, loaded)
    loaded = qw.outcome(loaded, r2, ok=True)
    loaded = qw.account(loaded, a2, Accounting.RECONCILED, "0.05")
    return loaded, a1, a2


def test_f2_case_f_an_earlier_attempt_still_unreconciled_denies_opening(qw):
    loaded, a1, a2 = _success_while_attempt_1_unreconciled(qw)
    assert loaded.state.succeeded_attempt == a2
    with pytest.raises(q.QualificationRefused, match="attempt_unreconciled"):
        q.close(loaded, at=qw.at())
    with pytest.raises(q.QualificationRefused):
        q.require_qualification_success(qw.root, loaded.qdir.name)
    with pytest.raises(q.QualificationRefused, match="succeeded"):
        qw.reserve(loaded)  # no attempt 3
    assert loaded.state.success_problems() == (f"attempt_unreconciled:{a1}",)


def test_f2_case_g_after_termination_expensive_evidence_creates_no_stop(qw):
    loaded = qw.open()
    loaded, a1, r1 = qw.started(loaded)
    loaded = qw.outcome(loaded, r1, ok=False)
    loaded = qw.account(loaded, a1, Accounting.UNRECONCILED, "0.10")
    loaded = q.record_required_stop(loaded, at=qw.at())
    loaded = qw.review(loaded, max(loaded.state.unresolved), T)
    loaded = rc.reconcile_qualification(loaded, rec(a1, "0.40"))  # retained after termination
    a = loaded.state.attempts[a1]
    assert (a.accounting, a.cost_usd, a.overrun_seq is not None) == (
        Accounting.RECONCILED,
        "0.40",
        True,
    )
    assert not loaded.state.required_stops and not loaded.state.unresolved  # no new STOP
    loaded = q.close(loaded, at=qw.at())
    assert loaded.state.closed["basis"] == "failed"
    with pytest.raises(q.QualificationRefused):
        q.require_qualification_success(qw.root, loaded.qdir.name)
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)


def test_f2_case_h_an_unrelated_unresolved_stop_denies_opening(qw):
    """Success and every attempt RECONCILED, but attempt 1's late reconciliation proves its own
    overrun: an independent condition-5 STOP that withholds the authority until reviewed."""
    loaded, a1, a2 = _success_while_attempt_1_unreconciled(qw)
    loaded = rc.reconcile_qualification(loaded, rec(a1, "0.40"))
    assert all(loaded.state.attempts[a].accounting is Accounting.RECONCILED for a in (a1, a2))
    loaded = q.record_required_stop(loaded, at=qw.at())
    with pytest.raises(q.QualificationRefused):
        q.close(loaded, at=qw.at())
    with pytest.raises(q.QualificationRefused):
        q.require_qualification_success(qw.root, loaded.qdir.name)
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)
    assert loaded.state.success_problems() == ("stop_unresolved",)
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded = q.close(loaded, at=qw.at())
    assert loaded.state.closed["basis"] == "succeeded"
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)


def test_f2_a_successful_close_on_unreconciled_accounting_is_refused_by_the_fold(qw):
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, "0.10")
    seq = len(q.parse(loaded.raw))
    forged = q.make_event(
        q.QEventKind.CLOSED,
        seq,
        "2027-02-01T00:00:00Z",
        basis="succeeded",
        succeeded_attempt_id=aid,
        termination_review_seq=None,
    )
    with pytest.raises(q.QualificationError, match="does not support"):
        q.load(loaded.raw + serialize_event(forged))


# =================================================================================================
# NB-1: every new directory level above the marker is durable before any request
# =================================================================================================


def _spy_syncs(monkeypatch, fail=None):
    synced: list[Path] = []
    real = du.sync_directory

    def spy(directory):
        directory = Path(directory)
        if fail is not None and fail(directory):
            raise OSError("injected directory fsync failure")
        synced.append(directory)
        return real(directory)

    monkeypatch.setattr(du, "sync_directory", spy)
    return synced


def test_nb1_first_creation_fsyncs_each_new_level_and_its_parent_before_any_request(
    tmp_path, monkeypatch
):
    clock = Clock()
    seen: list[list[Path]] = []
    server = Server(valid_action(), clock=clock, on_request=lambda n: seen.append(list(synced)))
    rig = Rig(tmp_path, server, clock)
    attempts = tmp_path / "attempts"
    assert not attempts.exists()  # the first attempt creates attempts/ itself
    synced = _spy_syncs(monkeypatch)
    try:
        rig.run()
    except Exception:
        pass  # the unwired executor may end the run after the provider call
    assert len(server.bodies) >= 1
    before_first_request = seen[0]
    for directory in (attempts, tmp_path, rig.adir):
        assert directory in before_first_request, directory
    # the order: attempts/ and its parent, then the attempt directory and its parent
    order = [before_first_request.index(d) for d in (attempts, tmp_path, rig.adir)]
    assert order[0] < order[1] < order[2]


@pytest.mark.parametrize("which", ["qualification_dir", "attempts_dir", "attempt_dir"])
def test_nb1_a_new_level_fsync_failure_makes_exactly_zero_provider_requests(
    tmp_path, monkeypatch, which
):
    clock = Clock()
    server = Server(valid_action(), valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    target = {
        "qualification_dir": tmp_path,  # the parent that gains attempts/
        "attempts_dir": tmp_path / "attempts",
        "attempt_dir": rig.adir,
    }[which]
    _spy_syncs(
        monkeypatch,
        fail=lambda d: d == target and not (rig.adir / du.MARKER_NAME).exists(),
    )
    with pytest.raises(PostAgentDiscard):
        rig.run()
    monkeypatch.undo()
    assert server.bodies == []  # exactly zero requests reached the provider seam
    assert not (rig.adir / du.MARKER_NAME).exists()
    fresh = du.AgentStageMarker(rig.adir, attempt_id=AID, run_id=RID, clock=lambda: "x")
    assert [fresh.state() for _ in range(3)] == [du.MarkerState.ABSENT] * 3  # deterministic
    assert not fresh.agent_stage_entered()
    assert du.read_journal(rig.adir, attempt_id=AID, run_id=RID) == ()


def test_nb1_a_marker_write_failure_after_durable_directories_is_still_zero(tmp_path, monkeypatch):
    clock = Clock()
    server = Server(valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    real_write_once = du.write_once

    def failing(path, data):
        if Path(path).name == du.MARKER_NAME:
            raise OSError("injected marker persistence failure")
        return real_write_once(path, data)

    monkeypatch.setattr(du, "write_once", failing)
    with pytest.raises(PostAgentDiscard):
        rig.run()
    monkeypatch.undo()
    assert server.bodies == [] and (tmp_path / "attempts" / AID).is_dir()
    m = du.AgentStageMarker(rig.adir, attempt_id=AID, run_id=RID, clock=lambda: "x")
    assert m.state() is du.MarkerState.ABSENT


def test_nb1_existing_directories_still_persist_and_sync_their_parent(tmp_path, monkeypatch):
    adir = tmp_path / "attempts" / AID
    adir.mkdir(parents=True)
    synced = _spy_syncs(monkeypatch)
    m = du.AgentStageMarker(adir, attempt_id=AID, run_id=RID, clock=lambda: "2027-01-10T12:00:00Z")
    m.persist()
    assert m.durable() and m.state() is du.MarkerState.PRESENT
    assert synced == [adir.parent, adir]  # the containing directory, then the marker's directory


def test_nb1_durable_directories_create_each_level_with_its_parent(tmp_path, monkeypatch):
    synced = _spy_syncs(monkeypatch)
    target = tmp_path / "a" / "b" / "c"
    du.make_durable_directories(target)
    assert target.is_dir()
    assert synced == [
        tmp_path / "a",
        tmp_path,
        tmp_path / "a" / "b",
        tmp_path / "a",
        target,
        tmp_path / "a" / "b",
    ]
    synced.clear()
    du.make_durable_directories(target)  # nothing to create: nothing synced
    assert synced == []


# =================================================================================================
# NB-2: reconciliation evidence cross-checked at the successful close and opening authority
# =================================================================================================


def _closed_after_reconciliation(flow):
    result = _success_pending_accounting(flow)
    loaded = flow.svc.reconcile(rec(result.attempt_id, "0.20"))
    assert loaded.state.closed["basis"] == "succeeded"
    assert _require(flow) == frozenset({result.run_id})  # consistent evidence passes
    return result, loaded.qdir / q.RECONCILIATIONS_DIR


def _write(path: Path, doc: dict) -> None:
    path.write_bytes(du.canonical(doc))


def _tamper(case: str, directory: Path, aid: str) -> str:
    path = directory / f"{aid}.json"
    doc = json.loads(path.read_text())
    other = str(uuid.UUID(int=4242, version=4))
    if case == "evidence_missing":
        path.unlink()
        return f"reconciliation_evidence_missing:{aid}"
    if case == "amount_conflict":
        _write(path, {**doc, "amount_usd": "0.21"})
        return f"reconciliation_evidence_mismatch:{aid}"
    if case == "attempt_id_conflict":
        _write(path, {**doc, "attempt_id": other})
        return f"reconciliation_unreadable:{aid}"
    if case == "malformed":
        path.write_bytes(b"{not json")
        return f"reconciliation_unreadable:{aid}"
    if case == "status_incompatible":
        _write(path, {**doc, "result": "unresolved", "amount_usd": None})
        return f"reconciliation_evidence_mismatch:{aid}"
    if case == "role_incompatible":
        _write(path, {**doc, "role": "phase_a"})
        return f"reconciliation_role_mismatch:{aid}"
    if case == "event_missing":
        _write(directory / f"{other}.json", {**doc, "attempt_id": other})
        return f"reconciliation_event_missing:{other}"
    if case == "duplicate_conflicting":
        (directory / f"{aid}.json.bak").write_bytes(path.read_bytes())
        return "reconciliation_foreign_file"
    raise AssertionError(case)


NB2_CASES = (
    "evidence_missing",
    "amount_conflict",
    "attempt_id_conflict",
    "malformed",
    "status_incompatible",
    "role_incompatible",
    "event_missing",
    "duplicate_conflicting",
)


@pytest.mark.parametrize("case", NB2_CASES)
def test_nb2_opening_authority_refuses_inconsistent_reconciliation_evidence(flow, case):
    result, directory = _closed_after_reconciliation(flow)
    code = _tamper(case, directory, result.attempt_id)
    with pytest.raises(q.QualificationRefused, match="does not authorize") as exc:
        _require(flow)
    assert code in str(exc.value)


@pytest.mark.parametrize("case", NB2_CASES)
def test_nb2_the_successful_close_refuses_inconsistent_reconciliation_evidence(qw, case):
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, "0.10")
    loaded = rc.reconcile_qualification(loaded, rec(aid, "0.20"))
    directory = loaded.qdir / q.RECONCILIATIONS_DIR
    code = _tamper(case, directory, aid)
    assert loaded.state.close_basis_available() is q.QCloseBasis.SUCCEEDED
    with pytest.raises(q.QualificationRefused, match="inconsistent") as exc:
        q.close(loaded, at=qw.at())
    assert code in str(exc.value)
    assert q.read(loaded.qdir).state.closed is None


def test_nb2_reconciliation_accounted_without_evidence_never_closes(qw):
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, "0.10")
    loaded = qw.account(loaded, aid, Accounting.RECONCILED, "0.20")  # event without evidence
    with pytest.raises(q.QualificationRefused, match="reconciliation_evidence_missing"):
        q.close(loaded, at=qw.at())


def test_nb2_the_service_never_closes_on_inconsistent_evidence(flow):
    result = _success_pending_accounting(flow)
    directory = flow.svc.qdir / q.RECONCILIATIONS_DIR
    directory.mkdir()
    stray = str(uuid.UUID(int=4343, version=4))
    _write(directory / f"{stray}.json", rec(stray, "0.01").document())
    loaded = flow.svc.reconcile(rec(result.attempt_id, "0.20"))
    assert loaded.state.closed is None  # the evidence directory is inconsistent: no authority
    assert flow.svc.status()["closed"] is None
    with pytest.raises(q.QualificationRefused):
        _require(flow)


def test_nb2_consistent_evidence_with_no_reconciliation_passes(qw):
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.RECONCILED, "0.05")
    assert q.reconciliation_problems(loaded) == ()
    loaded = q.close(loaded, at=qw.at())
    assert q.require_qualification_success(qw.root, loaded.qdir.name) == {
        loaded.state.attempts[aid].run_id
    }
