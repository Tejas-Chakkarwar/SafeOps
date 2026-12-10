"""M14B-1: decision 0047 clarification A16. The non-R1 pre-agent no-record (A16.1), the
`pre_run_dirty` rebuild obligation (A16.2) and condition-4 rebuild accounting (A16.3): necessity-
time counting, the two exclusive counting paths, failed rebuilds, rebuild/STOP independence in
every retained order, concurrent unresolved STOP events, cause-neutral history (A8 included),
the cumulative #1-#4 sequence, the 25-discard threshold with dirty pre-runs, crash/reload, close
gating and cluster-instance integrity.

Every log is built event by event from literal inputs through the public reconstruction
boundary (`state.reconstruct`, and `state.load` for the reloads); every expected count, seq,
reason and position is a literal, never read back from the state under test. Fabricated logs
only; offline.
"""

from __future__ import annotations

import pytest

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.manifest import EventKind, NoRecordReason, StopReason
from safeops.experiment.campaign.schedule import Role, do_nothing_positions, phase_a_positions
from safeops.experiment.campaign.state import (
    Action,
    Authorization,
    Disposition,
    NecessitySource,
    StateError,
    UnitStatus,
)
from tests.m14b1_fakes import INSTANCE, Log

P = Role.PHASE_A
D = Role.DO_NOTHING
PA = phase_a_positions()
DN = do_nothing_positions()

R_SAME = StopReason.SAME_CAUSE_REPEATED
R_25 = StopReason.DISCARD_THRESHOLD
R_REBUILD = StopReason.SECOND_REBUILD
R_UNRETRYABLE = StopReason.POST_AGENT_UNRETRYABLE
R_HALTED = StopReason.QUARANTINE_REBUILD_FAILED
R_BUDGET = StopReason.ADMISSION_OR_BUDGET
R_NO_RECORD = StopReason.NO_RECORD_OWNER_REVIEW
R_STUB = StopReason.STUB_ABORT
R_EXHAUSTED = StopReason.ATTEMPTS_EXHAUSTED
RETAINED = NecessitySource.RETAINED_TRIGGER
EVIDENCE = NecessitySource.REBUILD_EVIDENCE


def refused(log: Log, match: str) -> None:
    with pytest.raises(StateError, match=match):
        log.state()


def reload(log: Log) -> st.CampaignState:
    """A process restart: the retained manifest bytes, parsed and reconstructed from scratch."""
    return st.load(log.raw(), qualification_run_ids=frozenset())


def dirty(log: Log) -> str:
    """One started attempt of the next unit ending in a retained pre_agent/pre_run_dirty."""
    return log.attempt("discard", phase="pre_agent", cause="pre_run_dirty")


def history(s: st.CampaignState) -> list[tuple]:
    return [(n.seq, n.number, n.source, n.rebuilt_by) for n in s.necessities]


def unresolved(s: st.CampaignState) -> list[tuple]:
    return [(x.seq, x.reasons) for x in s.unresolved_stops]


def phase_a_counts(s: st.CampaignState) -> tuple:
    c = s.counts[P]
    return (c.attempts, c.discarded_attempts, sum(c.by_cause.values()), c.owner_review_no_record)


# --- A16.1: non-R1 pre-agent no-records ----------------------------------------------------------

# Every candidate-internal no-record reason, mapped by meaning to committed methodology. A new
# identifier fails this table until it is mapped (A16.1: no identifier defines a category).
NO_RECORD_MAPPING = {
    "provenance_capture_failure": "R1 class (0031 §8.4; §6.2; A4)",
    "preflight_failure": "R1 class (0031 §8.4; §6.2; A4)",
    "operator_abort": "A16.1 non-R1: operator interrupt before the agent stage (0031 §8.5)",
    "writer_failure": "A16.1 non-R1: a failure to write the run record",
    "unknown": "A16.1 non-R1: any other non-R1 cause",
    "stub_abort": "A16.1 non-R1 under the earlier frozen stub-abort STOP (§6.5; 0031 §8.4)",
}


def test_every_no_record_reason_is_mapped_to_committed_methodology() -> None:
    assert {r.value for r in NoRecordReason} == set(NO_RECORD_MAPPING)
    assert {r.value for r in mf.R1_NO_RECORD_REASONS} == {
        "provenance_capture_failure",
        "preflight_failure",
    }


@pytest.mark.parametrize(
    ("reason", "stop"),
    [
        ("operator_abort", R_NO_RECORD),
        ("writer_failure", R_NO_RECORD),
        ("unknown", R_NO_RECORD),
        ("stub_abort", R_STUB),  # the frozen STOP is the STOP for the event: never a second one
    ],
)
def test_a_non_r1_pre_agent_no_record_is_a16_1(reason, stop) -> None:
    log = Log()
    rid = log.attempt("no_record", reason=reason, entered=False)  # outcome seq 4
    s = log.state()
    # attempts +1, denominator +1, numerator +0, cumulative discards and same-cause unchanged
    assert phase_a_counts(s) == (1, 0, 0, 1)
    assert s.discard_report(P)["discard_rate"] == 0.0
    assert s.discard_report(P)["owner_review_no_record_attempts"] == 1
    assert s.reservations[rid].disposition is Disposition.STOP_NO_RECORD
    # an immediate, unit-specific STOP with exactly one reason group; no automatic retry
    assert s.required_stops == [st.RequiredStop((stop,), 4, (P, 0))]
    assert s.unit_status(P, 0) is UnitStatus.OWNER_REVIEW
    log.stop(stop.value, trigger=4, role="phase_a", position=0)  # seq 5
    log.reserve(attempt=2)
    refused(log, "STOP 5 awaits its owner review")
    log.events.pop()
    log.review(5, "resume", "reattempt_same_unit")
    s = log.state()
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[0], 2)
    assert n.authorization is Authorization.OWNER_REVIEW
    # the classification is permanent: the owner's resume changed no accounting
    assert phase_a_counts(s) == (1, 0, 0, 1)
    assert s.reservations[rid].disposition is Disposition.STOP_NO_RECORD


@pytest.mark.parametrize(
    ("disposition", "unit", "status"),
    [
        ("resume", "leave_missing", UnitStatus.TERMINALLY_MISSING),
        ("terminate", "leave_missing", UnitStatus.TERMINALLY_MISSING),
    ],
)
def test_a16_1_dispositions_are_bounded_by_a15_11(disposition, unit, status) -> None:
    log = Log()
    log.attempt("no_record", reason="writer_failure", entered=False)
    log.stop("no_record_owner_review", trigger=4, role="phase_a", position=0)
    log.review(5, disposition, unit)
    s = log.state()
    assert s.unit_status(P, 0) is status and phase_a_counts(s) == (1, 0, 0, 1)


def test_a16_1_after_three_attempts_only_leave_missing() -> None:
    log = Log()
    log.attempt("discard", phase="pre_agent", cause="injection_failed")
    log.attempt("discard", phase="pre_agent", cause="no_steady_state")
    log.attempt("no_record", reason="stub_abort", entered=False)  # outcome seq 12
    s = log.state()
    # one triggering event, one STOP event, both reasons grouped in it
    assert s.required_stops == [st.RequiredStop((R_EXHAUSTED, R_STUB), 12, (P, 0))]
    log.stop(["attempts_exhausted", "stub_abort"], trigger=12, role="phase_a", position=0)
    log.review(13, "resume", "reattempt_same_unit")
    refused(log, "used all 3 attempts")
    log.events.pop()
    log.review(13, "resume", "leave_missing")
    assert log.state().unit_status(P, 0) is UnitStatus.TERMINALLY_MISSING


@pytest.mark.parametrize("reason", ["preflight_failure", "provenance_capture_failure"])
def test_a4_is_unchanged(reason) -> None:
    log = Log()
    rid = log.attempt("no_record", reason=reason, entered=False)
    s = log.state()
    assert phase_a_counts(s) == (1, 1, 1, 0)
    assert s.discard_report(P)["discard_rate"] == 1.0
    assert s.counts[P].by_cause == {("no_record", reason): 1}
    assert s.reservations[rid].disposition is Disposition.RETRYABLE_DISCARD
    assert s.stops == () and s.obligation is None
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[0], 2)
    assert n.authorization is Authorization.AUTOMATIC


# --- A16.2: the obligation ------------------------------------------------------------------------


def test_pre_run_dirty_creates_the_obligation_at_the_retained_discard() -> None:
    log = Log()
    rid = dirty(log)  # outcome seq 4
    s = log.state()
    assert s.rebuild_required and s.obligation.seq == 4 and s.obligation.reservation_id == rid
    assert history(s) == [(4, 1, RETAINED, None)]  # counted once, at the discard
    assert s.stops == ()  # necessity #1 alone fires no condition-4 STOP
    assert s.next().action is Action.REBUILD_REQUIRED
    assert s.cluster_instance == INSTANCE  # quarantined: no new instance yet
    assert phase_a_counts(s) == (1, 1, 1, 0)  # still an ordinary retained discard
    assert s.unit_status(P, 0) is UnitStatus.REATTEMPT_ALLOWED


def test_a_phase_a_reservation_without_a_verified_rebuild_is_refused() -> None:
    log = Log()
    dirty(log)
    log.reserve()
    refused(log, "before the required rebuild")
    log.events.pop()
    log.instance = "b" * 64  # a changed instance string alone proves nothing
    log.reserve()
    refused(log, "rebuild obligation from event 4 is outstanding")


def _phase_a_done(log: Log) -> None:
    for _ in range(250):
        log.attempt("complete")


def test_a_do_nothing_reservation_with_an_outstanding_obligation_is_refused() -> None:
    log = Log()
    _phase_a_done(log)
    rid = log.reserve(role=D)
    log.admit(rid)
    log.start(rid)
    log.discard(rid, phase="pre_agent", cause="pre_run_dirty")  # seq 1004
    assert log.state().obligation.seq == 1004
    log.reserve(role=D)
    refused(log, "rebuild obligation from event 1004 is outstanding")
    log.events.pop()
    log.rebuilt(trigger=rid)
    rid2 = log.reserve(role=D)
    s = log.state()
    assert s.reservations[rid2].attempt_number == 2 and s.reservations[rid2].position == 0


def test_a_do_nothing_reservation_after_the_last_phase_a_cleanup_failure_is_refused() -> None:
    log = Log()
    for _ in range(249):
        log.attempt("complete")
    log.attempt("complete", reset=False)  # seq 1000: the last Phase-A unit, then a dirty reset
    assert log.state().next().action is Action.REBUILD_REQUIRED
    log.reserve(role=D)
    refused(log, "rebuild obligation from event 1000 is outstanding")


def test_a_verified_rebuild_discharges_the_obligation_without_counting_again() -> None:
    log = Log()
    rid = dirty(log)
    log.rebuilt(trigger=rid, instance="c" * 64)  # seq 5
    s = log.state()
    assert s.obligation is None and history(s) == [(4, 1, RETAINED, 5)]
    assert s.rebuild_necessity_count == 1 and s.stops == ()
    assert s.cluster_instance == "c" * 64
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[0], 2)
    assert n.authorization is Authorization.AUTOMATIC
    rid2 = log.reserve()
    assert log.state().reservations[rid2].cluster_instance == "c" * 64


def test_a_failed_rebuild_discharges_nothing_and_its_retry_is_not_counted_again() -> None:
    """A17-superseded repair-2 assertion: repair 2 accepted a verified retry (seq 10) while the
    failed retry's STOP 9 was unresolved. A17.1 freezes that no failed rebuild is ever retried
    without a retained owner review, so every retry before that review is refused here."""
    log = Log()
    dirty(log)  # seq 4: necessity #1
    log.rebuilt(result="failed")  # seq 5: the halted worker
    s = log.state()
    assert s.obligation.seq == 4 and s.rebuild_necessity_count == 1
    assert s.required_stops == [st.RequiredStop((R_HALTED,), 5, None)]
    for result in ("verified", "failed"):  # retried before the STOP is even recorded
        log.rebuilt(result=result, instance="z" * 64 if result == "verified" else None)
        refused(log, "rebuild retry before the owner review of the failed rebuild at event 5")
        log.events.pop()
    log.stop("quarantine_rebuild_failed", trigger=5)  # seq 6
    assert log.state().next().action is Action.STOPPED  # the halted worker waits for the owner
    for result in ("verified", "failed"):  # retried while the STOP is unresolved
        log.rebuilt(result=result, instance="z" * 64 if result == "verified" else None)
        refused(log, "rebuild retry before the owner review of the failed rebuild at event 5")
        log.events.pop()
    log.review(6, "resume")  # seq 7
    assert log.state().next().action is Action.REBUILD_REQUIRED
    log.reserve()
    refused(log, "rebuild obligation from event 4 is outstanding")
    log.events.pop()
    log.rebuilt(result="failed")  # seq 8: retried after the resume and failed again
    s = log.state()
    assert s.rebuild_necessity_count == 1 and s.obligation.seq == 4
    assert s.required_stops == [st.RequiredStop((R_HALTED,), 8, None)]  # a new STOP, a new review
    log.stop("quarantine_rebuild_failed", trigger=8)  # seq 9
    log.rebuilt(instance="d" * 64)  # the superseded repair-2 step: now refused
    refused(log, "rebuild retry before the owner review of the failed rebuild at event 8")
    log.events.pop()
    log.review(9, "resume")  # seq 10
    log.rebuilt(instance="d" * 64)  # seq 11: the verified retry, after the review
    s = log.state()
    assert s.obligation is None and history(s) == [(4, 1, RETAINED, 11)]
    assert s.stops == () and [(x.seq, x.resolved_by) for x in s.stop_history] == [(6, 7), (9, 10)]
    assert log.state().next().action is Action.RESERVE


def test_a_failed_rebuild_with_no_obligation_is_the_first_evidence_of_one() -> None:
    log = Log()
    log.attempt("complete")
    log.rebuilt(result="failed")  # seq 5: e.g. a failed A8 refresh; the cluster now needs one
    s = log.state()
    assert history(s) == [(5, 1, EVIDENCE, None)] and s.obligation.seq == 5
    log.stop("quarantine_rebuild_failed", trigger=5)
    log.review(6, "resume")  # seq 7
    log.rebuilt()  # seq 8: discharges it, not counted again
    s = log.state()
    assert history(s) == [(5, 1, EVIDENCE, 8)] and s.obligation is None and s.stops == ()


def test_the_obligation_survives_a_restart() -> None:
    log = Log()
    dirty(log)
    s = reload(log)
    assert s.obligation.seq == 4 and history(s) == [(4, 1, RETAINED, None)]
    log.reserve()
    with pytest.raises(StateError, match="rebuild obligation from event 4 is outstanding"):
        reload(log)


@pytest.mark.parametrize(
    ("named", "match"),
    [
        ("other", "but the outstanding obligation is reservation"),
        ("unknown", "unknown trigger reservation"),
    ],
)
def test_a_discharging_rebuild_names_only_its_own_trigger(named, match) -> None:
    log = Log()
    first = log.attempt("complete")
    dirty(log)
    trigger = first if named == "other" else "f" * 8 + "-0000-4000-8000-" + "0" * 12
    log.rebuilt(trigger=trigger)
    refused(log, match)


def test_a_satisfied_necessity_is_never_named_again() -> None:
    log = Log()
    rid = dirty(log)
    log.rebuilt(trigger=rid)  # seq 5 satisfies it
    log.rebuilt(trigger=rid)  # a second rebuild claiming the same trigger
    refused(log, "was already satisfied by the rebuild at event 5")


# --- A16.3: necessity-time condition 4 and the two paths ------------------------------------------


def test_condition_4_fires_at_the_dirty_discard_not_at_the_rebuild() -> None:
    log = Log()
    dirty(log)  # seq 4: #1
    log.rebuilt()  # seq 5: discharges #1
    log.attempt("complete")  # seq 6-9 (position 0, attempt 2)
    dirty(log)  # seq 13: #2, condition 4 evaluated here, before any rebuild
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, 5), (13, 2, RETAINED, None)]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 13, None)]
    log.rebuilt()  # seq 14: discharges #2; never a third count, never a new STOP
    s = log.state()
    assert s.rebuild_necessity_count == 2
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 13, None)]


def test_path_2_a_rebuild_with_no_obligation_is_counted_once_and_fabricates_nothing() -> None:
    log = Log()
    log.attempt("complete")  # seq 1-4
    log.rebuilt(instance="c" * 64)  # seq 5: no obligation outstanding
    s = log.state()
    assert history(s) == [(5, 1, EVIDENCE, 5)]
    assert s.necessities[0].reservation_id is None  # no trigger invented
    assert s.obligation is None and s.stops == ()  # no obligation synthesized
    assert phase_a_counts(s) == (1, 0, 0, 0) and s.counts[P].by_cause == {}  # no discard made
    assert [e["kind"] for e in log.events].count("attempt_outcome") == 1
    assert s.cluster_instance == "c" * 64
    log.rebuilt(instance="d" * 64)  # seq 6: a second distinct one is #2: condition 4
    s = log.state()
    assert history(s) == [(5, 1, EVIDENCE, 5), (6, 2, EVIDENCE, 6)]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 6, None)]


def test_path_2_never_discharges_or_preempts_a_later_obligation() -> None:
    log = Log()
    log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
    log.rebuilt()  # seq 5: #1 (path 2)
    dirty(log)  # seq 9: #2, a new obligation: the earlier rebuild satisfies nothing here
    s = log.state()
    assert s.obligation.seq == 9 and s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]
    log.stop("second_rebuild", trigger=9)
    log.review(10, "resume")
    log.reserve()
    refused(log, "rebuild obligation from event 9 is outstanding")


def test_the_unwritable_dirty_record_case_is_path_2() -> None:
    """0022 §1: the dirty pre-run's record could not be written (a non-R1 pre-agent no-record),
    yet the lifecycle quarantines and rebuilds. The verified rebuild is the first retained
    evidence of that necessity; no pre_run_dirty discard is fabricated."""
    log = Log()
    rid = log.attempt("no_record", reason="writer_failure", entered=False)  # seq 4
    assert log.state().required_stops == [st.RequiredStop((R_NO_RECORD,), 4, (P, 0))]
    log.rebuilt(trigger=rid, instance="c" * 64)  # seq 5: before the STOP is recorded
    s = log.state()
    assert history(s) == [(5, 1, EVIDENCE, 5)] and s.necessities[0].reservation_id == rid
    assert s.obligation is None and s.counts[P].by_cause == {}  # nothing fabricated
    assert s.required_stops == [st.RequiredStop((R_NO_RECORD,), 4, (P, 0))]  # still required
    log.stop("no_record_owner_review", trigger=4, role="phase_a", position=0)  # seq 6
    log.review(6, "resume", "reattempt_same_unit")
    n = log.state().next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[0], 2)


# --- A8: a credential refresh is a path-2 rebuild -------------------------------------------------


def test_a8_has_no_credential_specific_event_or_result() -> None:
    assert {k.value for k in EventKind} == {
        "campaign_opened",
        "attempt_reserved",
        "admission_accepted",
        "admission_refused",
        "reservation_abandoned",
        "attempt_started",
        "attempt_outcome",
        "attempt_accounted",
        "cluster_rebuilt",
        "campaign_stopped",
        "owner_review",
        "campaign_closed",
    }
    assert {r.value for r in mf.RebuildResult} == {"verified", "failed"}
    assert mf.FIELDS[EventKind.CLUSTER_REBUILT] == (
        "result",
        "cluster_instance",
        "trigger_reservation_id",
    )


def test_dirty_then_a8_refresh_is_necessity_2() -> None:
    log = Log()
    dirty(log)  # seq 4: #1
    log.rebuilt()  # seq 5: discharges it
    log.attempt("complete")  # seq 6-9
    log.rebuilt()  # seq 10: an A8 refresh through cluster-up: path 2, #2
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, 5), (10, 2, EVIDENCE, 10)]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 10, None)]


def test_a8_refresh_then_dirty_is_necessity_2() -> None:
    log = Log()
    log.attempt("complete")  # seq 1-4
    log.rebuilt()  # seq 5: A8, #1
    dirty(log)  # seq 9: #2
    s = log.state()
    assert history(s) == [(5, 1, EVIDENCE, 5), (9, 2, RETAINED, None)]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]


# --- cause order: one cause-neutral history ------------------------------------------------------


def test_cause_order_dirty_then_cleanup() -> None:
    log = Log()
    dirty(log)  # seq 4: #1
    log.rebuilt()  # seq 5
    log.attempt("complete", reset=False)  # seq 9: a cleanup failure, #2
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, 5), (9, 2, RETAINED, None)]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]


def test_cause_order_cleanup_then_dirty() -> None:
    log = Log()
    log.attempt("complete", reset=False)  # seq 4: #1
    log.rebuilt()  # seq 5
    dirty(log)  # seq 9: #2, condition 4 at the dirty discard
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, 5), (9, 2, RETAINED, None)]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]


def test_cause_order_dirty_then_dirty() -> None:
    log = Log()
    dirty(log)  # seq 4: #1
    log.rebuilt()  # seq 5
    dirty(log)  # seq 9: #2 (position 0, attempt 2)
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, 5), (9, 2, RETAINED, None)]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]


def test_necessities_1_to_4_never_reset_across_resumes() -> None:
    log = Log()
    dirty(log)  # seq 4: #1 (dirty), no STOP
    assert log.state().stops == ()
    log.rebuilt()  # seq 5
    log.attempt("complete", reset=False)  # seq 9: #2 (cleanup)
    log.stop("second_rebuild", trigger=9)  # seq 10
    log.rebuilt()  # seq 11: discharges #2 while the STOP is unresolved
    log.review(10, "resume")  # seq 12
    assert log.state().rebuild_necessity_count == 2 and log.state().stops == ()
    log.rebuilt()  # seq 13: A8 refresh, #3: a new STOP despite the earlier resume
    log.stop("second_rebuild", trigger=13)  # seq 14
    log.review(14, "resume")  # seq 15
    dirty(log)  # seq 19: #4 (dirty): another new STOP
    s = log.state()
    assert history(s) == [
        (4, 1, RETAINED, 5),
        (9, 2, RETAINED, 11),
        (13, 3, EVIDENCE, 13),
        (19, 4, RETAINED, None),
    ]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 19, None)]
    log.stop("second_rebuild", trigger=19)
    log.rebuilt()  # discharges #4: no fifth count, no new STOP
    s = log.state()
    assert s.rebuild_necessity_count == 4 and [x.seq for x in s.unresolved_stops] == [20]
    assert [(x.seq, x.reasons) for x in s.stop_history] == [
        (10, (R_REBUILD,)),
        (14, (R_REBUILD,)),
        (20, (R_REBUILD,)),
    ]


# --- the three retained orders (A16.3: rebuild and STOP independence) -----------------------------


def _second_dirty(log: Log) -> int:
    """#1 is a cleanup failure (seq 4) rebuilt at seq 5; then unit PA[1] ends in a dirty
    pre-run at seq 9: necessity #2, an obligation and a required condition-4 STOP."""
    log.attempt("complete", reset=False)
    log.rebuilt(instance="r" * 64)
    dirty(log)
    return 9


def _final(s: st.CampaignState) -> tuple:
    n = s.next()
    return (
        n.action,
        n.position,
        n.attempt_number,
        n.authorization,
        s.obligation,
        s.rebuild_necessity_count,
        s.unresolved_stops,
        s.required_stops,
        [(x.trigger_seq, x.reasons, x.resolved_by is not None) for x in s.stop_history],
        phase_a_counts(s),
        s.cluster_instance,
    )


def test_order_a_trigger_rebuild_stop_review() -> None:
    log = Log()
    trigger = _second_dirty(log)
    s = log.state()
    assert s.obligation.seq == 9 and s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]
    log.rebuilt(instance="s" * 64)  # seq 10: accepted before the STOP event is recorded
    s = log.state()
    assert s.obligation is None and s.rebuild_necessity_count == 2
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]  # never suppressed
    assert s.next().action is Action.RECORD_STOP
    log.reserve()
    refused(log, "before the STOP event 9 requires is recorded")
    log.events.pop()
    log.close()
    refused(log, "before the STOP event 9 requires is recorded")
    log.events.pop()
    log.stop("second_rebuild", trigger=trigger)  # seq 11
    log.reserve()
    refused(log, "STOP 11 awaits its owner review")
    log.events.pop()
    log.review(11, "resume")
    s = log.state()
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[1], 2)
    log.reserve()
    log.state()  # the otherwise-valid reservation is accepted


def test_order_b_trigger_stop_rebuild_review() -> None:
    log = Log()
    trigger = _second_dirty(log)
    log.stop("second_rebuild", trigger=trigger)  # seq 10
    s = log.state()
    assert s.obligation.seq == 9 and unresolved(s) == [(10, (R_REBUILD,))]
    log.rebuilt(instance="s" * 64)  # seq 11: accepted while the STOP is active
    s = log.state()
    assert s.obligation is None and unresolved(s) == [(10, (R_REBUILD,))]
    log.reserve()
    refused(log, "STOP 10 awaits its owner review")
    log.events.pop()
    log.review(10, "resume")
    n = log.state().next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[1], 2)


def test_order_c_trigger_stop_review_rebuild() -> None:
    log = Log()
    trigger = _second_dirty(log)
    log.stop("second_rebuild", trigger=trigger)  # seq 10
    log.review(10, "resume")  # seq 11: the review discharges no obligation
    s = log.state()
    assert s.unresolved_stops == () and s.obligation.seq == 9
    assert s.next().action is Action.REBUILD_REQUIRED
    log.reserve()
    refused(log, "rebuild obligation from event 9 is outstanding")
    log.events.pop()
    log.rebuilt(instance="s" * 64)
    n = log.state().next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[1], 2)


def test_every_valid_order_reconstructs_the_same_cleared_state() -> None:
    finals = []
    for order in ("rebuild-stop-review", "stop-rebuild-review", "stop-review-rebuild"):
        log = Log()
        trigger = _second_dirty(log)
        for step in order.split("-"):
            if step == "rebuild":
                log.rebuilt(instance="s" * 64)
            elif step == "stop":
                log.stop("second_rebuild", trigger=trigger)
            else:
                log.review(next(e["seq"] for e in log.events if e["kind"] == "campaign_stopped"))
        finals.append(_final(reload(log)))
    assert finals[0] == finals[1] == finals[2]
    assert finals[0][:7] == (Action.RESERVE, PA[1], 2, Authorization.AUTOMATIC, None, 2, ())


def _required(kind: str) -> tuple[Log, StopReason]:
    """A log whose last event requires a STOP of this kind (no obligation from it unless the
    kind is condition 4), with no rebuild necessity yet unless stated."""
    log = Log()
    if kind == "condition_4":
        _second_dirty(log)
        return log, R_REBUILD
    if kind == "same_cause":
        for _ in range(3):
            log.attempt("discard", phase="pre_agent", cause="no_steady_state")
            if log.state().stops:
                break
            log.attempt("complete")
        return log, R_SAME
    if kind == "post_agent":
        log.attempt("discard", phase="post_agent", cause="infrastructure_failure", reset=False)
        return log, R_UNRETRYABLE
    if kind == "halted":
        log.attempt("complete", reset=False)
        log.rebuilt(result="failed")
        return log, R_HALTED
    log.attempt("complete")  # "signalled": recorded below with no trigger
    return log, R_BUDGET


@pytest.mark.parametrize(
    ("kind", "obligation", "count"),
    [
        ("condition_4", True, 2),  # the rebuild discharges #2: still 2
        ("same_cause", False, 1),  # no obligation: path 2, #1
        ("post_agent", True, 1),  # discharges the cleanup failure's #1
        # ("halted", True, 1) was here in repair 2: an A17-superseded repair-2 assertion. A
        # failed rebuild's own STOP blocks its retry until reviewed (A17.1); see
        # test_a_failed_rebuild_s_own_stop_blocks_the_retry_while_required_and_active below.
        ("signalled", False, None),
    ],
)
def test_a_verified_rebuild_is_accepted_while_any_stop_is_required_or_active(
    kind, obligation, count
) -> None:
    log, reason = _required(kind)
    if kind != "signalled":
        assert (log.state().obligation is not None) is obligation
        log.rebuilt(instance="s" * 64)  # while the STOP is required, not yet recorded
        s = log.state()
        assert reason in s.required_stop.reasons and s.obligation is None
        assert s.rebuild_necessity_count == count
        trigger = s.required_stop.trigger_seq
        unit = s.required_stop.unit
        log.stop(
            [x.value for x in s.required_stop.reasons],
            trigger=trigger,
            role=None if unit is None else unit[0].value,
            position=None if unit is None else unit[1],
        )
    else:
        log.stop("admission_or_budget")
    stop = log.last
    log.rebuilt(instance="t" * 64)  # while the STOP is active
    s = log.state()
    assert stop in [x.seq for x in s.unresolved_stops]  # the rebuild resolved nothing
    assert reason in s.stops


def test_a_failed_rebuild_s_own_stop_blocks_the_retry_while_required_and_active() -> None:
    """The A17.1 exception to the test above, for the STOP the failed rebuild itself requires."""
    log, reason = _required("halted")  # seq 5: the failed rebuild
    assert reason is R_HALTED and log.state().obligation.seq == 4
    log.rebuilt(instance="s" * 64)  # while its STOP is required
    refused(log, "before the owner review of the failed rebuild at event 5")
    log.events.pop()
    log.stop("quarantine_rebuild_failed", trigger=5)  # seq 6
    log.rebuilt(instance="t" * 64)  # while its STOP is active
    refused(log, "before the owner review of the failed rebuild at event 5")
    log.events.pop()
    log.review(6, "resume")
    log.rebuilt(instance="t" * 64)
    s = log.state()
    assert s.obligation is None and s.rebuild_necessity_count == 1 and s.stops == ()


def test_the_25_discard_stop_admits_a_discharging_rebuild_while_required_and_active() -> None:
    log = _twenty_five(stop_at=25)
    s = log.state()
    assert s.obligation is not None and R_25 in s.required_stop.reasons
    log.rebuilt(instance="u" * 64)  # required, not yet recorded
    s = log.state()
    assert s.obligation is None and R_25 in s.required_stop.reasons


# --- concurrent unresolved STOP events -----------------------------------------------------------


@pytest.mark.parametrize("first", ["x", "y"])
def test_a_later_stop_is_retained_separately_and_reviews_resolve_one_each(first) -> None:
    log = Log()
    dirty(log)  # seq 4: #1
    log.rebuilt()  # seq 5
    x = log.stop("admission_or_budget")  # seq 6: STOP X
    log.rebuilt(instance="c" * 64)  # seq 7: path 2 while X is unresolved: #2 -> STOP Y
    s = log.state()
    assert history(s)[-1] == (7, 2, EVIDENCE, 7)
    assert unresolved(s) == [(6, (R_BUDGET,))]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 7, None)]
    y = log.stop("second_rebuild", trigger=7)  # seq 8: Y, never merged into X
    s = log.state()
    assert unresolved(s) == [(6, (R_BUDGET,)), (8, (R_REBUILD,))]
    order = (x, y) if first == "x" else (y, x)
    log.review(order[0], "resume")
    s = log.state()
    assert [x.seq for x in s.unresolved_stops] == [order[1]]  # one resolved, one not
    log.reserve()
    refused(log, f"STOP {order[1]} awaits its owner review")
    log.events.pop()
    log.close()
    refused(log, f"STOP {order[1]} awaits its owner review")
    log.events.pop()
    log.review(order[0], "resume")  # the resolved one again
    refused(log, f"STOP {order[0]} is already resolved")
    log.events.pop()
    log.review(order[1], "resume")
    s = log.state()
    assert s.unresolved_stops == () and s.next().action is Action.RESERVE
    assert [(z.seq, z.resolved_by) for z in s.stop_history] == sorted(
        [(order[0], 9), (order[1], 10)]
    )


def test_reasons_from_one_event_share_one_stop_event() -> None:
    log = Log()
    for _ in range(2):  # dirty #1 and #2 at position 0
        dirty(log)
        if log.state().required_stops:
            log.stop("second_rebuild", trigger=log.last)
            log.rebuilt()
            log.review(log.last - 1, "resume")
        else:
            log.rebuilt()
    log.attempt("complete")
    dirty(log)  # the third dirty: same cause 3x AND necessity #3, one triggering event
    s = log.state()
    assert s.required_stops == [st.RequiredStop((R_SAME, R_REBUILD), log.last, None)]
    log.stop(["same_cause_repeated", "second_rebuild"], trigger=log.last)
    s = log.state()
    assert len(s.unresolved_stops) == 1
    log.review(log.last, "resume")  # one review for the one STOP event
    log.rebuilt()
    assert log.state().next().action is Action.RESERVE


def test_a_review_names_exactly_one_stop() -> None:
    e = mf.make_event(EventKind.OWNER_REVIEW, 3, "2027-01-01T00:00:00Z", stop_seq=1,
                      disposition="resume", unit_disposition=None, note=None)  # fmt: skip
    with pytest.raises(mf.ManifestError):
        mf.check_event({**e, "stop_seq": [1, 2]}, 3)


def test_after_a_termination_every_other_stop_still_needs_its_own_terminate() -> None:
    log = Log()
    log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
    log.rebuilt()  # seq 5: #1
    x = log.stop("admission_or_budget")  # seq 6
    log.rebuilt()  # seq 7: #2 -> STOP Y
    y = log.stop("second_rebuild", trigger=7)  # seq 8
    log.review(x, "terminate")  # seq 9
    log.close(basis="owner_termination", termination=9)
    refused(log, "STOP 8 awaits its owner review")
    log.events.pop()
    log.review(y, "resume")
    refused(log, "can only be resolved with terminate")
    log.events.pop()
    log.review(y, "terminate")  # seq 10
    log.close(basis="owner_termination", termination=9)
    s = log.state()
    assert s.closed["basis"] == "owner_termination" and s.terminated_by == 9


# --- crash and reconstruction (A16.3) ------------------------------------------------------------


def _same(log: Log) -> st.CampaignState:
    """The reloaded state, checked equal to the in-process one on every A16 field."""
    a, b = log.state(), reload(log)
    assert history(a) == history(b) and a.required_stops == b.required_stops
    assert unresolved(a) == unresolved(b) and a.obligation == b.obligation
    assert [(x.seq, x.resolved_by) for x in a.stop_history] == [
        (x.seq, x.resolved_by) for x in b.stop_history
    ]
    return b


def test_reload_a_trigger_retained_no_rebuild_stop_unrecorded() -> None:
    log = Log()
    _second_dirty(log)
    s = _same(log)
    assert s.obligation.seq == 9 and s.rebuild_necessity_count == 2
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]
    log.rebuilt(instance="s" * 64)  # still permitted after the restart
    assert _same(log).obligation is None


def test_reload_b_rebuild_before_the_stop_record() -> None:
    log = Log()
    _second_dirty(log)
    log.rebuilt(instance="s" * 64)
    s = _same(log)
    assert s.obligation is None and s.rebuild_necessity_count == 2
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 9, None)]
    assert s.next().action is Action.RECORD_STOP
    log.reserve()
    with pytest.raises(StateError, match="before the STOP event 9 requires is recorded"):
        reload(log)


def test_reload_c_stop_recorded_rebuild_not_done() -> None:
    log = Log()
    _second_dirty(log)
    log.stop("second_rebuild", trigger=9)
    s = _same(log)
    assert s.obligation.seq == 9 and unresolved(s) == [(10, (R_REBUILD,))]
    assert s.next().action is Action.REBUILD_REQUIRED
    log.rebuilt(instance="s" * 64)
    assert _same(log).obligation is None


def test_reload_d_rebuilt_before_the_owner_review() -> None:
    log = Log()
    _second_dirty(log)
    log.stop("second_rebuild", trigger=9)
    log.rebuilt(instance="s" * 64)
    s = _same(log)
    assert s.obligation is None and s.rebuild_necessity_count == 2
    assert unresolved(s) == [(10, (R_REBUILD,))] and s.next().action is Action.STOPPED


def test_reload_e_owner_review_before_the_rebuild() -> None:
    log = Log()
    _second_dirty(log)
    log.stop("second_rebuild", trigger=9)
    log.review(10, "resume")
    s = _same(log)
    assert s.stop_history[0].resolved_by == 11 and s.obligation.seq == 9
    assert s.next().action is Action.REBUILD_REQUIRED


def test_reload_f_both_cleared() -> None:
    log = Log()
    _second_dirty(log)
    log.stop("second_rebuild", trigger=9)
    log.review(10, "resume")
    log.rebuilt(instance="s" * 64)
    s = _same(log)
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[1], 2)


def test_reload_g_no_retained_trigger_rebuild() -> None:
    log = Log()
    log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
    log.rebuilt()  # seq 5
    s = _same(log)
    assert history(s) == [(5, 1, EVIDENCE, 5)] and s.obligation is None
    assert s.necessities[0].reservation_id is None and len(s.reservations) == 1


def test_reload_h_several_unresolved_stops_and_rebuild_state(tmp_path) -> None:
    log = Log()
    dirty(log)  # seq 4: #1
    log.stop("admission_or_budget")  # seq 5: X (the obligation is still outstanding)
    log.rebuilt()  # seq 6: discharges #1 while X is unresolved
    log.stop("freeze_or_provenance_mismatch")  # seq 7: Z
    log.rebuilt()  # seq 8: path 2, #2 -> Y
    log.stop("second_rebuild", trigger=8)  # seq 9
    path = tmp_path / "manifest.jsonl"
    raw = None
    for e in log.events:  # the real append path, event by event
        raw = st.append(path, raw, e, qualification_run_ids=frozenset())
    s = st.load(path.read_bytes(), qualification_run_ids=frozenset())
    assert unresolved(s) == [
        (5, (R_BUDGET,)),
        (7, (StopReason.FREEZE_OR_PROVENANCE_MISMATCH,)),
        (9, (R_REBUILD,)),
    ]
    assert history(s) == [(4, 1, RETAINED, 6), (8, 2, EVIDENCE, 8)] and s.obligation is None
    log.review(7, "resume")  # resolving one resolves no other, and no rebuild resolved any
    s = _same(log)
    assert [x.seq for x in s.unresolved_stops] == [5, 9]


# --- 24 / 25 / 26 with dirty pre-runs -------------------------------------------------------------

# Ten production-valid, retryable keys; pre_run_dirty is the fifth, so it is discards 5, 15, 25.
DIRTY_KEYS = [
    ("discard", "pre_agent", "workload_generator_busy"),
    ("discard", "pre_agent", "no_steady_state"),
    ("discard", "pre_agent", "injection_failed"),
    ("discard", "pre_agent", "detection_unmeasurable"),
    ("discard", "pre_agent", "pre_run_dirty"),
    ("discard", "pre_agent", "silent_non_injection"),
    ("discard", "pre_agent", "attribution_unverified"),
    ("discard", "pre_agent", "infrastructure_failure"),
    ("discard", "post_agent", "provider_failure"),
    ("no_record", None, "preflight_failure"),
]
DIRTY_EXPECTED = {
    15: (R_REBUILD,),  # necessity #2
    21: (R_SAME,),
    22: (R_SAME,),
    23: (R_SAME,),
    24: (R_SAME,),
    25: (R_SAME, R_25, R_REBUILD),  # the third dirty: one event, three reasons, one STOP
    26: (R_SAME, R_25),
}


def _twenty_five(stop_at: int | None = None) -> Log:
    """Each unit takes two discards and then completes (3 attempts, never exhausted). Every dirty
    discard's rebuild is retained before the next reservation: at #1 at once, at #2 before its
    STOP record (order A), at #3 after its STOP record (order B). Stops early at `stop_at`."""
    keys = DIRTY_KEYS + DIRTY_KEYS + DIRTY_KEYS[:6]
    log = Log()
    for i, (kind, phase, cause) in enumerate(keys, start=1):
        if kind == "no_record":
            log.attempt("no_record", reason=cause, entered=False)
        else:
            log.attempt("discard", phase=phase, cause=cause)
        if i == stop_at:
            return log
        trigger = log.last
        s = log.state()
        assert s.counts[P].discarded_attempts == i
        assert s.stops == DIRTY_EXPECTED.get(i, ())
        if i == 24:
            assert R_25 not in s.stops  # condition 3 false at 24
        if i in (25, 26):
            assert R_25 in s.stops  # true at 25, and again at 26 after the owner's resume
        if cause == "pre_run_dirty" and i != 25:
            log.rebuilt()  # order A (or no STOP at #1)
        if i in DIRTY_EXPECTED:
            assert s.required_stop.unit is None  # every reason here is campaign-global
            stop = log.stop([r.value for r in DIRTY_EXPECTED[i]], trigger=trigger)
            if i == 25:
                log.rebuilt()  # order B: after the STOP record, before its review
            log.review(stop, "resume")
        if i % 2 == 0:
            log.attempt("complete")
    return log


def test_the_25_discard_threshold_with_dirty_pre_runs() -> None:
    log = _twenty_five()
    s = log.state()
    c = s.counts[P]
    assert (c.attempts, c.discarded_attempts, c.canonical) == (39, 26, 13)
    assert c.by_cause[("pre_agent", "pre_run_dirty")] == 3
    assert [n.number for n in s.necessities] == [1, 2, 3] and s.obligation is None
    assert [x.reasons for x in s.stop_history] == list(DIRTY_EXPECTED.values())
    assert all(x.resolved_by is not None for x in s.stop_history)
    assert max(s.started.values()) == 3
    assert s.discard_report(P)["discard_rate"] == 26 / 39


# --- close gating ---------------------------------------------------------------------------------


def test_normal_close_waits_for_the_rebuild_obligation() -> None:
    log = Log()
    _phase_a_done(log)
    for _ in range(49):
        log.attempt("complete")
    log.attempt("complete", reset=False)  # seq 1200: the last do-nothing unit, a dirty reset
    s = log.state()
    assert s.unresolved(P) == [] and s.unresolved(D) == []
    assert s.next().action is Action.REBUILD_REQUIRED
    log.close()
    refused(log, "close while the rebuild obligation from event 1200 is outstanding")
    log.events.pop()
    log.rebuilt()
    log.close()
    assert log.state().closed["basis"] == "normal_completion"


def test_a_rebuild_never_makes_a_stop_disappear_and_a_review_never_discharges() -> None:
    log = Log()
    _phase_a_done(log)
    for _ in range(49):
        log.attempt("complete")
    log.rebuilt()  # seq 1197: #1 (path 2)
    log.attempt("complete", reset=False)  # seq 1201: #2: an obligation and a STOP
    log.rebuilt()  # discharges; the STOP is still required
    log.close()
    refused(log, "before the STOP event 1201 requires is recorded")
    log.events.pop()
    log.events.pop()  # undo the rebuild: STOP then review, obligation still outstanding
    log.stop("second_rebuild", trigger=1201)
    log.review(log.last, "resume")
    log.close()
    refused(log, "close while the rebuild obligation from event 1201 is outstanding")
    log.events.pop()
    log.rebuilt()
    log.close()
    assert log.state().closed["basis"] == "normal_completion"


def test_the_249_deadlock_closure_still_holds() -> None:
    log = Log()
    log.attempt("no_record", reason="operator_abort", entered=True)  # seq 4
    log.stop("post_agent_unretryable", trigger=4, role="phase_a", position=0)
    log.review(5, "resume", "leave_missing")
    for _ in range(249 + 50):
        log.attempt("complete")
    log.close()
    s = log.state()
    assert s.closed["phase_a_terminally_missing"] == [0] and s.counts[P].canonical == 249


# --- cluster-instance integrity on both paths -----------------------------------------------------


@pytest.mark.parametrize("obligation", [True, False])
def test_every_verified_rebuild_installs_a_new_instance(obligation) -> None:
    log = Log()
    if obligation:
        dirty(log)
    else:
        log.attempt("complete")
    log.rebuilt(instance=INSTANCE)  # the unchanged instance
    refused(log, "a rebuild is a new instance")
    log.events.pop()
    log.rebuilt(instance="c" * 64)
    s = log.state()
    assert s.cluster_instances == [(0, INSTANCE), (5, "c" * 64)]
    log.instance = INSTANCE  # reserving on the old instance after the rebuild
    log.reserve()
    refused(log, "an instance changes only by a recorded verified rebuild")


def test_a_failed_rebuild_never_installs_an_instance() -> None:
    log = Log()
    dirty(log)
    log.rebuilt(result="failed")
    assert log.state().cluster_instance == INSTANCE
    e = dict(log.events[-1], cluster_instance="c" * 64)
    with pytest.raises(mf.ManifestError, match="establishes no cluster_instance"):
        mf.check_event(e, e["seq"])


# --- condition 4's counting window (0047 §6.5 condition 4; A3; A16.3 "History start") ------------
# Condition 4 counts "from the first Phase-A attempt through the end of the do-nothing block". An
# attempt is an admitted, started reservation (A3). Only rebuild evidence can precede the first
# started attempt; it is retained, a failed one keeps its obligation and STOP (A17.1), but none of
# it is a condition-4 necessity.


def _refused_first_reservation_then_resume(log: Log) -> None:
    """The first reservation is refused at admission (e.g. credentials, A8), the control plane
    stops the campaign and the owner resumes. No experimental attempt exists yet (A3)."""
    log.refuse(log.reserve(), check="credentials")  # seq 1-2
    stop = log.stop("admission_or_budget")  # seq 3
    log.review(stop, "resume")  # seq 4


def _uncounted(s: st.CampaignState) -> list[tuple]:
    return [(n.seq, n.number, n.source, n.rebuilt_by, n.counted) for n in s.uncounted_rebuilds]


def test_a_rebuild_before_the_first_phase_a_attempt_is_outside_condition_4() -> None:
    log = Log()
    _refused_first_reservation_then_resume(log)
    log.rebuilt()  # seq 5: an A8 cluster-up credential refresh, before any attempt started
    s = _same(log)
    assert s.counts[P].attempts == 0 and s.rebuild_necessity_count == 0 and history(s) == []
    assert _uncounted(s) == [(5, 0, EVIDENCE, 5, False)]
    assert s.obligation is None and s.required_stops == [] and s.next().action is Action.RESERVE
    dirty(log)  # seq 9: the first started attempt; in-window necessity #1
    s = _same(log)
    assert history(s) == [(9, 1, RETAINED, None)] and s.required_stops == []
    log.rebuilt()  # seq 10: discharges #1
    dirty(log)  # seq 14: #2 -> condition 4
    s = _same(log)
    assert s.rebuild_necessity_count == 2
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 14, None)]


def test_a_failed_rebuild_before_the_first_attempt_obligates_and_stops_but_is_not_counted() -> None:
    log = Log()
    log.rebuilt(result="failed")  # seq 1: before any attempt
    s = _same(log)
    assert s.rebuild_necessity_count == 0 and _uncounted(s) == [(1, 0, EVIDENCE, None, False)]
    assert s.obligation is s.uncounted_rebuilds[0] and s.rebuild_required
    assert s.required_stops == [st.RequiredStop((R_HALTED,), 1, None)]  # A17.1 item 4, unchanged
    log.rebuilt(instance="c" * 64)
    refused(log, "rebuild retry before the owner review of the failed rebuild at event 1")
    log.events.pop()
    log.stop("quarantine_rebuild_failed", trigger=1)  # seq 2
    log.review(2, "resume")  # seq 3
    log.reserve()
    refused(log, "rebuild obligation from event 1 is outstanding")
    log.events.pop()
    log.rebuilt()  # seq 4: the retry discharges it, still uncounted
    s = _same(log)
    assert s.obligation is None and s.rebuild_necessity_count == 0
    assert _uncounted(s) == [(1, 0, EVIDENCE, 4, False)] and s.next().action is Action.RESERVE
    log.attempt("complete")  # seq 5-8: the window opens
    log.rebuilt()  # seq 9: path B, #1
    assert _same(log).required_stops == []
    log.rebuilt()  # seq 10: path B, #2
    s = _same(log)
    assert [n.number for n in s.necessities] == [1, 2]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 10, None)]


@pytest.mark.parametrize("before", ["refused", "abandoned_reserved", "abandoned_admitted"])
def test_the_window_opens_at_the_first_started_attempt_not_at_a_reservation(before) -> None:
    log = Log()
    rid = log.reserve()
    if before == "refused":
        log.refuse(rid)
    else:
        if before == "abandoned_admitted":
            log.admit(rid)
        log.abandon(rid)
    log.rebuilt()
    s = _same(log)
    assert s.rebuild_necessity_count == 0 and len(s.uncounted_rebuilds) == 1
    log.attempt("complete")
    log.rebuilt()
    s = _same(log)
    assert s.rebuild_necessity_count == 1 and len(s.uncounted_rebuilds) == 1


def test_a_pre_window_trigger_is_never_named_again() -> None:
    log = Log()
    rid = log.reserve()  # seq 1
    log.refuse(rid)  # seq 2
    log.rebuilt(result="failed", trigger=rid)  # seq 3: uncounted obligation naming rid
    log.stop("quarantine_rebuild_failed", trigger=3)  # seq 4
    log.review(4, "resume")  # seq 5
    log.rebuilt(trigger=rid)  # seq 6: discharges it
    assert _same(log).uncounted_rebuilds[0].rebuilt_by == 6
    log.rebuilt(trigger=rid)
    refused(log, "was already satisfied by the rebuild at event 6")
