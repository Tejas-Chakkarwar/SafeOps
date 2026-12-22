"""M14B-3a step 2: the qualification manifest, its fold, storage, freeze anchor, C1-C4 gate,
attempt counting and STOP/review (decision 0047 §10, §11; A18.2, A18.5; A19.1, A19.2). Offline;
fabricated freeze, evidence and capacity proof only (A19.8)."""

from __future__ import annotations

import hashlib
import inspect
import json
from datetime import timedelta

import pytest
from m14b1_fakes import COMMIT
from m14b2_fakes import NOW, stamp
from m14b3a_fakes import ALL_QUALIFIED, QWorld, criteria, ident, surface

from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.manifest import (
    Accounting,
    ManifestError,
    ReviewDisposition,
    serialize_event,
)

R, T = ReviewDisposition.RESUME, ReviewDisposition.TERMINATE


def creds(at):
    return [
        {"name": n, "issued_at": stamp(at - timedelta(days=7)), "expires_at": stamp(at)}
        for n in ("harness", "reader", "executor")
    ]


@pytest.fixture
def qw(tmp_path) -> QWorld:
    return QWorld(tmp_path)


def kinds(loaded) -> list[str]:
    return [e["kind"] for e in q.parse(loaded.raw)]


# --- constants mirror the M11C harness's own -----------------------------------------------------


def test_family_constants_are_the_harness_values() -> None:
    from safeops.experiment.qualification.protocol import FAMILY_ORDER
    from safeops.experiment.qualification.state import QUALIFIED

    assert q.FAMILIES == tuple(FAMILY_ORDER)
    assert q.FAMILY_QUALIFIED == QUALIFIED


def test_the_criteria_are_the_section_10_list_and_never_effectiveness_or_harm() -> None:
    names = [c.value for c in q.CRITERIA]
    assert len(names) == 8 == len(set(names))
    assert not any("effective" in n or "harm" in n for n in names)


# --- opening, storage and the freeze anchor ------------------------------------------------------


def test_opening_derives_the_anchor_from_the_actual_freeze_bytes(qw) -> None:
    loaded = qw.open()
    raw = (qw.w.campaign / "freeze.json").read_bytes()
    anchor = hashlib.sha256(raw).hexdigest()
    assert loaded.qdir == qw.root / anchor and loaded.qdir.name == anchor
    (opened,) = q.parse(loaded.raw)
    assert opened["kind"] == "qualification_opened" and opened["freeze_sha256"] == anchor
    assert opened["campaign_commit"] == COMMIT and opened["model_id"] == "claude-sonnet-5-5"
    assert (opened["fault_id"], opened["fault_seed"], opened["trial_index"]) == (
        "bad-deployment-config",
        0,
        0,
    )
    assert q.read(loaded.qdir).raw == loaded.raw
    assert (loaded.qdir / q.MANIFEST_NAME).read_bytes() == loaded.raw


def test_opening_takes_no_caller_anchor_and_admit_takes_none_either() -> None:
    for fn in (q.open_qualification, q.admit, q.reserve, q.trusted_run_ids):
        params = inspect.signature(fn).parameters
        assert not any("sha" in p or "anchor" in p or "run_ids" in p for p in params), fn


def test_a_second_opening_under_the_same_freeze_is_refused(qw) -> None:
    loaded = qw.open()
    with pytest.raises(q.QualificationRefused, match="already exists"):
        qw.open()
    assert q.read(loaded.qdir).raw == loaded.raw


def test_an_unreadable_freeze_opens_nothing(qw) -> None:
    (qw.w.campaign / "freeze.json").unlink()
    with pytest.raises(ValueError):
        qw.open()
    assert not qw.root.exists() or list(qw.root.iterdir()) == []


def test_a_directory_not_named_by_its_anchor_fails_closed(qw, tmp_path) -> None:
    loaded = qw.open()
    other = qw.root / ("e" * 64)
    other.mkdir()
    (other / q.MANIFEST_NAME).write_bytes(loaded.raw)
    with pytest.raises(q.QualificationError, match="not named by its retained freeze anchor"):
        q.read(other)


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda raw: raw[:-1],  # torn
        lambda raw: raw.replace(b'"seq":0', b'"seq": 0'),  # not canonical
        lambda raw: raw.replace(b'"at":', b'"at":"2027-01-01T00:00:00Z","at":', 1),  # dup key
        lambda raw: raw + raw,  # a second opening
        lambda raw: raw.replace(b"qualification_opened", b"campaign_opened"),
        lambda raw: raw.replace(b'"format_version":1', b'"format_version":2'),
        lambda raw: b"",
    ],
)
def test_a_malformed_torn_or_conflicting_manifest_fails_closed(qw, corrupt) -> None:
    loaded = qw.open()
    (loaded.qdir / q.MANIFEST_NAME).write_bytes(corrupt(loaded.raw))
    with pytest.raises(ManifestError):
        q.read(loaded.qdir)


def test_a_symlinked_manifest_is_refused(qw, tmp_path) -> None:
    loaded = qw.open()
    elsewhere = tmp_path / "elsewhere.jsonl"
    elsewhere.write_bytes(loaded.raw)
    (loaded.qdir / q.MANIFEST_NAME).unlink()
    (loaded.qdir / q.MANIFEST_NAME).symlink_to(elsewhere)
    with pytest.raises(q.QualificationError, match="not a regular"):
        q.read(loaded.qdir)


def test_a_tampered_freeze_is_a_condition_6_refusal_against_the_retained_anchor(qw) -> None:
    loaded = qw.open()
    anchor = loaded.state.freeze_sha256
    loaded, aid, _ = qw.reserve(loaded)
    f = qw.w.campaign / "freeze.json"
    f.write_bytes(f.read_bytes() + b"\n")  # one byte more: a different SHA-256
    result = qw.admit(loaded)
    assert not result.decision.accepted
    assert result.decision.refusal_code.value == "c6-freeze-or-provenance"
    refusal, stop = q.parse(result.loaded.raw)[-2:]
    assert refusal["kind"] == "admission_refused" and stop["kind"] == "qualification_stopped"
    assert stop["trigger_seq"] == refusal["seq"] and stop["reasons"] == [
        "freeze_or_provenance_mismatch"
    ]
    assert f"expected={anchor}" in stop["detail"]  # the retained anchor, never the observed
    assert result.loaded.state.started == 0


def test_the_expected_hash_comes_from_disk_not_memory(qw) -> None:
    """A forged in-memory state can't move the anchor: admit reads it back from the bytes."""
    loaded = qw.open()
    loaded, _, _ = qw.reserve(loaded)
    fresh = q.read(loaded.qdir)
    assert fresh.state.freeze_sha256 == loaded.qdir.name
    result = qw.admit(fresh)
    assert result.decision.accepted and result.decision.anchor == loaded.qdir.name


# --- C1-C4 at the current HEAD -------------------------------------------------------------------


# Family-state failures (A19.1): refused with nothing recorded. Provenance failures (§9, A18.3)
# are not the family gate's (Repair 1, F-1): they are decided first and go through the M14B-2
# evaluator (tests/test_m14b3a_repair1.py).
FAMILY_FAILURES = {
    "missing": dict(families=ALL_QUALIFIED[:3]),
    "unqualified": dict(families=(*ALL_QUALIFIED[:3], ("C4", "invalidated"))),
    "stale": dict(evaluated="2" * 40),
    "malformed": dict(families=[("C1", "qualified")]),
    "malformed_entry": dict(families=(("C1", "qualified", "x"),)),
    "unknown_family": dict(families=(*ALL_QUALIFIED, ("C9", "qualified"))),
    "duplicate_family": dict(families=(*ALL_QUALIFIED, ("C1", "qualified"))),
}
PROVENANCE_FAILURES = {
    "head_changed": dict(head="3" * 40),
    "dirty": dict(clean=False),
    "unreadable_head": dict(head=None),
}


def test_all_four_qualified_at_head_passes() -> None:
    assert q.family_gate(surface()) == ()
    assert q.provenance_gate(surface(), frozen_commit=COMMIT) == ()
    assert q.precheck(surface(), frozen_commit=COMMIT) == q.PreCheck((), ())


@pytest.mark.parametrize("case", sorted(FAMILY_FAILURES))
def test_the_family_gate_fails_closed(case) -> None:
    assert q.family_gate(surface(**FAMILY_FAILURES[case])) != ()
    pre = q.precheck(surface(**FAMILY_FAILURES[case]), frozen_commit=COMMIT)
    assert pre.provenance == () and pre.family != ()


@pytest.mark.parametrize("case", sorted(PROVENANCE_FAILURES))
def test_provenance_is_decided_before_the_family_state(case) -> None:
    surf = surface(**PROVENANCE_FAILURES[case], families=())  # no family QUALIFIED either
    assert q.provenance_gate(surf, frozen_commit=COMMIT) != ()
    pre = q.precheck(surf, frozen_commit=COMMIT)
    assert pre.provenance != () and pre.family == ()  # never reclassified as a family failure


def test_a_non_surface_object_fails_closed() -> None:
    assert q.family_gate({"head_commit": COMMIT}) == ("family_surface_malformed",)
    assert q.precheck({"head_commit": COMMIT}, frozen_commit=COMMIT) == q.PreCheck(
        (), ("family_surface_malformed",)
    )


@pytest.mark.parametrize("case", sorted(FAMILY_FAILURES))
def test_opening_is_refused_unless_c1_to_c4_are_qualified_at_head(qw, case) -> None:
    with pytest.raises(q.QualificationRefused, match="not QUALIFIED"):
        qw.open(**FAMILY_FAILURES[case])
    assert not qw.root.exists() or list(qw.root.iterdir()) == []


@pytest.mark.parametrize("case", sorted(PROVENANCE_FAILURES))
def test_opening_is_refused_on_provenance_and_no_manifest_is_created_for_it(qw, case) -> None:
    with pytest.raises(q.QualificationRefused, match="provenance fails"):
        qw.open(**PROVENANCE_FAILURES[case], families=())
    assert not qw.root.exists() or list(qw.root.iterdir()) == []  # no manifest, no fake STOP


@pytest.mark.parametrize("case", sorted(FAMILY_FAILURES))
def test_every_admission_rechecks_c1_to_c4_and_records_nothing_on_failure(qw, case) -> None:
    loaded = qw.open()
    loaded, aid, _ = qw.reserve(loaded)
    before = loaded.raw
    with pytest.raises(q.QualificationRefused, match="not QUALIFIED"):
        qw.admit(loaded, surf=surface(**FAMILY_FAILURES[case]))
    after = q.read(loaded.qdir)
    assert after.raw == before and after.state.started == 0
    assert after.state.pending().attempt_id == aid  # still fresh; nothing consumed


def test_head_changed_after_opening_refuses_a_later_admission(qw) -> None:
    """Repair 1, F-1 (replaces the candidate's record-nothing pin): a HEAD that changed after
    opening is a §9 condition-6 failure, refused by the M14B-2 evaluator with its STOP."""
    loaded = qw.open()
    loaded, _, _ = qw.reserve(loaded)
    new_head = "4" * 40
    result = qw.admit(
        loaded, surf=surface(head=new_head), source={"commit": new_head, "tree_clean": True}
    )
    assert result.decision.refusal_code.value == "c6-freeze-or-provenance"
    assert kinds(result.loaded)[-2:] == ["admission_refused", "qualification_stopped"]
    assert result.loaded.state.started == 0


# --- attempt counting (A18.5, A19.2) -------------------------------------------------------------


def test_a_refused_admission_consumes_no_attempt(qw) -> None:
    loaded = qw.open()
    loaded, _, _ = qw.reserve(loaded)
    result = qw.admit(loaded, cluster_credentials=creds(NOW - timedelta(hours=1)))
    assert not result.decision.accepted and result.loaded.state.started == 0
    assert kinds(result.loaded)[-2:] == ["admission_refused", "qualification_stopped"]


def test_an_accepted_but_never_started_admission_consumes_no_attempt(qw) -> None:
    loaded = qw.open()
    loaded, aid, _ = qw.reserve(loaded)
    loaded = qw.admit(loaded).loaded
    loaded = q.abandon(loaded, at=qw.at())  # a restart abandons the stale acceptance (A3)
    assert loaded.state.started == 0 and loaded.state.attempts[aid].stage.value == "abandoned"
    loaded, aid2, _ = qw.reserve(loaded)
    assert loaded.state.attempts[aid2].attempt_number == 1


def test_only_a_retained_start_consumes_one(qw) -> None:
    loaded = qw.open()
    loaded, aid, _ = qw.started(loaded)
    assert loaded.state.started == 1 and loaded.state.attempts[aid].attempt_number == 1


def test_a_refusal_after_resume_still_consumes_nothing_and_is_reevaluated(qw) -> None:
    loaded = qw.open()
    loaded, _, _ = qw.reserve(loaded)
    loaded = qw.admit(loaded, cluster_credentials=creds(NOW - timedelta(hours=1))).loaded
    loaded = qw.review(loaded, max(loaded.state.unresolved))
    loaded, aid, _ = qw.reserve(loaded)
    assert loaded.state.attempts[aid].attempt_number == 1
    result = qw.admit(loaded)
    assert result.decision.accepted and result.loaded.state.started == 0


def test_a_failed_attempt_stops_and_never_continues_automatically(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=False)
    assert loaded.state.required_stops and loaded.state.started == 1
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)  # no next attempt before the STOP and its review
    loaded = qw.account(loaded, aid)  # accounting may still be retained
    with pytest.raises(q.QualificationRefused):
        qw.review(loaded, 0)  # nothing resolves an unrecorded STOP
    loaded = q.record_required_stop(loaded, at=qw.at())
    stop = q.parse(loaded.raw)[-1]
    assert stop["reasons"] == ["qualification_attempt_failed"]
    assert "valid_action_applied" in stop["detail"]
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)  # still awaiting the owner review
    loaded = qw.review(loaded, stop["seq"], R)
    loaded, aid2, _ = qw.reserve(loaded)
    assert loaded.state.attempts[aid2].attempt_number == 2


def test_a_no_record_started_attempt_is_a_failed_attempt(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, status="no_record")
    assert loaded.state.required_stops[0].reasons == (q.QStopReason.ATTEMPT_FAILED,)


def test_three_failures_then_resume_is_refused_and_terminate_closes_failed(qw) -> None:
    loaded = qw.open()
    for _ in range(2):
        loaded, stop = qw.failed_attempt(loaded)
        loaded = qw.review(loaded, stop, R)
    loaded, stop = qw.failed_attempt(loaded)
    assert loaded.state.started == 3
    with pytest.raises(q.QualificationRefused, match="fewer than 3"):
        qw.review(loaded, stop, R)
    loaded = qw.review(loaded, stop, T)
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)
    loaded = q.close(loaded, at=qw.at())
    closed = q.parse(loaded.raw)[-1]
    assert (
        closed["basis"] == "failed"
        and closed["termination_review_seq"] == loaded.state.terminated_by
    )
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)


def test_a_fourth_started_attempt_is_impossible_even_in_a_forged_log(qw) -> None:
    loaded = qw.open()
    for _ in range(3):
        loaded, stop = qw.failed_attempt(loaded)
        if loaded.state.started < 3:
            loaded = qw.review(loaded, stop, R)
    events = list(q.parse(loaded.raw))
    seq = len(events)
    forged = [
        q.make_event(
            q.QEventKind.REVIEW,
            seq,
            "2027-02-01T00:00:00Z",
            stop_seq=stop,
            disposition="resume",
            note=None,
        ),
    ]
    raw = loaded.raw + b"".join(serialize_event(e) for e in forged)
    with pytest.raises(q.QualificationError, match="fewer than 3"):
        q.load(raw)
    # attempt_number 4 can't even be expressed
    with pytest.raises(q.QualificationError, match="attempt_number"):
        q.make_event(
            q.QEventKind.RESERVED,
            seq,
            "2027-02-01T00:00:00Z",
            attempt_id=ident(9),
            run_id=ident(10),
            attempt_number=4,
        )


def test_terminate_is_final(qw) -> None:
    loaded = qw.open()
    loaded, stop = qw.failed_attempt(loaded)
    loaded = qw.review(loaded, stop, T)
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)
    loaded = q.close(loaded, at=qw.at())
    with pytest.raises(q.QualificationRefused):
        qw.review(loaded, stop, R)


def test_success_closes_the_qualification_and_no_attempt_follows(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    assert loaded.state.succeeded_attempt == aid and not loaded.state.stopped()
    with pytest.raises(q.QualificationRefused):
        q.close(loaded, at=qw.at())  # not before its accounting
    loaded = qw.account(loaded, aid)
    loaded = q.close(loaded, at=qw.at())
    closed = q.parse(loaded.raw)[-1]
    assert closed["basis"] == "succeeded" and closed["succeeded_attempt_id"] == aid
    with pytest.raises(q.QualificationRefused):
        qw.reserve(loaded)
    loaded2 = q.read(loaded.qdir)
    assert q.require_qualification_success(qw.root, loaded.qdir.name) == frozenset(
        loaded2.state.trusted_run_ids()
    )


def test_the_campaign_needs_a_retained_success_under_its_own_anchor(qw) -> None:
    loaded = qw.open()
    with pytest.raises(q.QualificationRefused):
        q.require_qualification_success(qw.root, loaded.qdir.name)  # open, not succeeded
    with pytest.raises(q.QualificationError):
        q.require_qualification_success(qw.root, "d" * 64)  # no such anchor


# --- STOP and review semantics (A15.2, A15.5) ----------------------------------------------------


def test_review_before_its_stop_is_refused(qw) -> None:
    loaded = qw.open()
    with pytest.raises(q.QualificationRefused):
        qw.review(loaded, 0)


def test_one_review_resolves_one_stop_and_duplicates_are_refused(qw) -> None:
    loaded = qw.open()
    loaded, stop = qw.failed_attempt(loaded)
    loaded = qw.review(loaded, stop, R)
    with pytest.raises(q.QualificationRefused, match="already resolved"):
        qw.review(loaded, stop, R)
    with pytest.raises(q.QualificationRefused, match="already resolved"):
        qw.review(loaded, stop, T)


def test_a_review_of_a_non_stop_event_is_refused(qw) -> None:
    loaded = qw.open()
    loaded, stop = qw.failed_attempt(loaded)
    with pytest.raises(q.QualificationRefused, match="no qualification STOP"):
        qw.review(loaded, stop - 1, R)


def test_review_disposition_is_typed(qw) -> None:
    loaded = qw.open()
    loaded, stop = qw.failed_attempt(loaded)
    with pytest.raises(q.QualificationRefused):
        q.review(loaded, stop_seq=stop, disposition="resume", note=None, at=qw.at())
    with pytest.raises(q.QualificationRefused):
        q.review(loaded, stop_seq=True, disposition=R, note=None, at=qw.at())


def test_a_stop_must_match_its_requirement(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=False)
    seq = len(q.parse(loaded.raw))
    wrong = q.make_event(
        q.QEventKind.STOPPED,
        seq,
        "2027-02-01T00:00:00Z",
        reasons=["admission_or_budget"],
        trigger_seq=seq - 1,
        detail="x",
    )
    with pytest.raises(q.QualificationError, match="requires"):
        q.load(loaded.raw + serialize_event(wrong))
    unsupported = q.make_event(
        q.QEventKind.STOPPED,
        1,
        "2027-02-01T00:00:00Z",
        reasons=["qualification_attempt_failed"],
        trigger_seq=0,
        detail="x",
    )
    opening = serialize_event(q.parse(loaded.raw)[0])
    with pytest.raises(q.QualificationError, match="does not require"):
        q.load(opening + serialize_event(unsupported))


# --- accounting and the R6 overrun (A18.4 via A19.4) ---------------------------------------------


def test_accounting_follows_the_outcome_and_a_final_one_is_final(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    with pytest.raises(q.QualificationError, match="before the attempt's outcome"):
        qw.account(loaded, aid)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, "0.01")
    loaded = qw.account(loaded, aid, Accounting.RECONCILED, "0.02")
    with pytest.raises(q.QualificationError, match="already final"):
        qw.account(loaded, aid, Accounting.RECONCILED, "0.03")


def test_an_overrun_stops_once_per_attempt_and_never_after_close(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, "0.26")
    assert [r.reasons for r in loaded.state.required_stops] == [
        (q.QStopReason.ADMISSION_OR_BUDGET,)
    ]
    # Repair 1, NB-2: a reconciliation carries its retained evidence (the close cross-checks it)
    loaded = rc.reconcile_qualification(loaded, _rec(aid, "0.40"))  # no second overrun STOP
    assert len(loaded.state.required_stops) == 1
    loaded = q.record_required_stop(loaded, at=qw.at())
    assert "cost_overrun" in q.parse(loaded.raw)[-1]["detail"]
    with pytest.raises(q.QualificationRefused):
        q.close(loaded, at=qw.at())  # the overrun is reviewed before the success closes
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded = q.close(loaded, at=qw.at())
    assert q.parse(loaded.raw)[-1]["basis"] == "succeeded"


def test_exactly_the_reservation_is_no_overrun(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.RECONCILED, "0.25")
    assert not loaded.state.required_stops


def test_an_overrun_proven_after_a_success_is_a_stop_never_an_exemption(qw) -> None:
    """Repair 1, F-2 (replaces test_cost_evidence_after_close_is_retained_without_a_stop, which
    pinned a successful close on UNRECONCILED accounting and a later overrun without a STOP): a
    success never closes while any attempt is UNRECONCILED, so A18.4's only no-STOP exception is
    after a termination (tests/test_m14b3a_repair1.py, case G)."""
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, None)
    with pytest.raises(q.QualificationRefused, match="attempt_unreconciled"):
        q.close(loaded, at=qw.at())
    loaded = rc.reconcile_qualification(loaded, _rec(aid, "0.30"))
    assert [r.reasons for r in loaded.state.required_stops] == [
        (q.QStopReason.ADMISSION_OR_BUDGET,)
    ]  # the overrun after a success is a STOP: a success is no termination
    loaded = q.record_required_stop(loaded, at=qw.at())
    loaded = qw.review(loaded, max(loaded.state.unresolved), T)
    loaded = q.close(loaded, at=qw.at())
    assert q.parse(loaded.raw)[-1]["basis"] == "failed"


def _rec(aid: str, amount: str | None, result: str = "reconciled") -> rc.Reconciliation:
    return rc.check(
        {
            "format": rc.RECONCILIATION_FORMAT,
            "format_version": 1,
            "attempt_id": aid,
            "role": "qualification",
            "result": result,
            "amount_usd": amount,
            "source_category": "usage_record",
            "reference": "console usage export 2027-01-10",
            "recorded_at": "2027-01-11T00:00:00Z",
        }
    )


def test_o1_unreconciled_then_condition_5_then_reconciled_admits(tmp_path) -> None:
    qw = QWorld(tmp_path)
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=False)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, "0.01")  # a provider_error row
    loaded = q.record_required_stop(loaded, at=qw.at())
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded, _, _ = qw.reserve(loaded)
    refused = qw.admit(loaded)
    assert not refused.decision.accepted
    assert refused.decision.refusal_code.value == "c5-admission-or-budget"
    assert "attempt_unreconciled" in q.parse(refused.loaded.raw)[-1]["detail"]
    loaded = qw.account(refused.loaded, aid, Accounting.RECONCILED, "0.02")
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded, _, _ = qw.reserve(loaded)
    assert qw.admit(loaded).decision.accepted


def test_unresolved_exhausts_the_qualification_cap(tmp_path) -> None:
    qw = QWorld(tmp_path)
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=False)
    loaded = qw.account(loaded, aid, Accounting.UNRESOLVED, None)
    loaded = q.record_required_stop(loaded, at=qw.at())
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded, _, _ = qw.reserve(loaded)
    refused = qw.admit(loaded)
    assert "attempt_unresolved_cap_exhausted" in q.parse(refused.loaded.raw)[-1]["detail"]


# --- records, run ids and the outcome shape -------------------------------------------------------


def test_trusted_run_ids_come_only_from_the_retained_manifest(qw) -> None:
    loaded = qw.open()
    loaded, _, rid1 = qw.reserve(loaded)
    loaded = qw.admit(loaded, cluster_credentials=creds(NOW - timedelta(hours=1))).loaded
    loaded = qw.review(loaded, max(loaded.state.unresolved), R)
    loaded, _, rid2 = qw.started(loaded)
    assert q.trusted_run_ids(loaded.qdir) == frozenset({rid1, rid2})  # refused one included
    assert list(inspect.signature(q.trusted_run_ids).parameters) == ["qdir"]


def test_a_record_lives_only_at_its_reserved_run_ids_path(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    with pytest.raises(q.QualificationError, match="reserved run id"):
        q.record_outcome(
            loaded,
            at=qw.at(),
            status="completed",
            record_path=q.record_relpath(ident(99)),
            record_sha256="c" * 64,
            no_record=None,
            criteria=criteria(),
            succeeded=True,
            recovered=False,
        )
    for bad in ("runs/x.json", "../records/x.json", "/abs.json"):
        with pytest.raises(q.QualificationError):
            q.record_outcome(
                loaded,
                at=qw.at(),
                status="completed",
                record_path=bad,
                record_sha256="c" * 64,
                no_record=None,
                criteria=criteria(),
                succeeded=True,
                recovered=False,
            )


def test_succeeded_must_be_exactly_every_criterion_on_a_completed_record(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    for status, crit, claimed in (
        ("completed", criteria(one_record_replay_integrity=False), True),
        ("discarded", criteria(), True),
        ("completed", criteria(), False),
    ):
        with pytest.raises(q.QualificationError, match="succeeded must be"):
            q.record_outcome(
                loaded,
                at=qw.at(),
                status=status,
                record_path=q.record_relpath(rid),
                record_sha256="c" * 64,
                no_record=None,
                criteria=crit,
                succeeded=claimed,
                recovered=False,
            )
    missing = criteria()
    missing.pop("strict_record_validation")
    with pytest.raises(q.QualificationError, match="exactly the §10"):
        q.record_outcome(
            loaded,
            at=qw.at(),
            status="completed",
            record_path=q.record_relpath(rid),
            record_sha256="c" * 64,
            no_record=None,
            criteria=missing,
            succeeded=False,
            recovered=False,
        )


def test_reservations_never_reuse_ids(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.reserve(loaded)
    loaded = q.abandon(loaded, at=qw.at())
    for a, r in ((aid, ident(77)), (ident(78), rid), (ident(79), ident(79)), (rid, ident(80))):
        with pytest.raises(q.QualificationError):
            q.reserve(loaded, attempt_id=a, run_id=r, at=qw.at())


def test_the_whole_log_reconstructs_from_bytes_alone(qw) -> None:
    loaded = qw.open()
    loaded, stop = qw.failed_attempt(loaded)
    loaded = qw.review(loaded, stop, R)
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid)
    loaded = q.close(loaded, at=qw.at())
    fresh = q.read(loaded.qdir)
    assert fresh.raw == loaded.raw
    assert fresh.state.started == 2 and fresh.state.closed["basis"] == "succeeded"
    assert json.loads(fresh.raw.splitlines()[0])["format"] == q.QUALIFICATION_FORMAT
