"""M14B-1: decision 0047 clarification A17. A failed rebuild with no retained obligation and the
failed-rebuild retry gate (A17.1); termination with several unresolved STOPs and the event
boundary after termination (A17.2). A16 behaviour A17 does not override is checked beside each
new rule.

Every log is built event by event from literal inputs through the public reconstruction
boundary (`state.reconstruct`, and `state.load` or `state.append` for the reloads); every
expected count, seq, reason and position is a literal, never read back from the state under
test. Fabricated logs only; offline.
"""

from __future__ import annotations

import pytest

from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.manifest import EventKind, StopReason
from safeops.experiment.campaign.schedule import Role, phase_a_positions
from safeops.experiment.campaign.state import Action, NecessitySource, StateError, UnitStatus
from tests.m14b1_fakes import INSTANCE, Log

P = Role.PHASE_A
PA = phase_a_positions()

R_HALTED = StopReason.QUARANTINE_REBUILD_FAILED
R_REBUILD = StopReason.SECOND_REBUILD
R_BUDGET = StopReason.ADMISSION_OR_BUDGET
R_FREEZE = StopReason.FREEZE_OR_PROVENANCE_MISMATCH
R_SAME = StopReason.SAME_CAUSE_REPEATED
R_UNRETRYABLE = StopReason.POST_AGENT_UNRETRYABLE
R_NO_RECORD = StopReason.NO_RECORD_OWNER_REVIEW
RETAINED = NecessitySource.RETAINED_TRIGGER
EVIDENCE = NecessitySource.REBUILD_EVIDENCE
GATE = "rebuild retry before the owner review of the failed rebuild at event"
AFTER = "after the owner terminated the campaign at event"


def refused(log: Log, match: str) -> None:
    with pytest.raises(StateError, match=match):
        log.state()
    with pytest.raises(StateError, match=match):
        reload(log)


def reload(log: Log) -> st.CampaignState:
    """A process restart: the retained manifest bytes, parsed and reconstructed from scratch."""
    return st.load(log.raw(), qualification_run_ids=frozenset())


def dirty(log: Log) -> str:
    return log.attempt("discard", phase="pre_agent", cause="pre_run_dirty")


def history(s: st.CampaignState) -> list[tuple]:
    return [(n.seq, n.number, n.source, n.rebuilt_by) for n in s.necessities]


def unresolved(s: st.CampaignState) -> list[tuple]:
    return [(x.seq, x.reasons) for x in s.unresolved_stops]


def counts(s: st.CampaignState) -> tuple:
    c = s.counts[P]
    return (c.attempts, c.discarded_attempts, sum(c.by_cause.values()), c.owner_review_no_record)


def retry(log: Log, result: str) -> None:
    log.rebuilt(result=result, instance="f" * 64 if result == "verified" else None)


def fingerprint(s: st.CampaignState) -> tuple:
    """Every A16/A17 field a rejected event could have mutated."""
    return (
        history(s),
        None if s.obligation is None else (s.obligation.seq, s.obligation.rebuilt_by),
        s.required_stops,
        unresolved(s),
        [(x.seq, x.resolved_by, x.disposition) for x in s.stop_history],
        s.rebuild_events,
        s.cluster_instance,
        s.cluster_instances,
        s.terminated_by,
        counts(s),
        sorted(s.terminally_missing.items()),
        s.closed,
    )


def rejected_without_mutation(log: Log, add, match: str) -> None:
    """`add` appends one event; it is refused in-process and after a reload, and the state
    without it is exactly the state before it."""
    before = fingerprint(log.state())
    n, inst = len(log.events), log.instance
    add(log)
    refused(log, match)
    del log.events[n:]
    log.instance = inst
    assert fingerprint(log.state()) == before == fingerprint(reload(log))


# --- A17.1: a failed rebuild with no retained obligation -----------------------------------------


def _no_obligation_failed(cause: str) -> Log:
    """A failed lifecycle rebuild at seq 5 with no outstanding obligation and no STOP."""
    log = Log()
    if cause == "a8":  # a failed A8 credential refresh through cluster-up
        log.attempt("complete")  # seq 1-4
        assert log.state().obligation is None and log.state().stops == ()
        log.rebuilt(result="failed")  # seq 5
    else:  # a failed quarantine rebuild after a dirty pre-run whose record could not be written
        rid = log.attempt("no_record", reason="writer_failure", entered=False)  # seq 4
        assert log.state().obligation is None
        log.stop("no_record_owner_review", trigger=4, role="phase_a", position=0)  # seq 5
        log.review(5, "resume", "leave_missing")  # seq 6
        log.rebuilt(result="failed", trigger=rid)  # seq 7
    return log


@pytest.mark.parametrize("cause", ["a8", "unwritable_dirty_record"])
def test_a17_1_a_failed_rebuild_with_no_obligation_counts_obligates_and_stops(cause) -> None:
    log = _no_obligation_failed(cause)
    at = 5 if cause == "a8" else 7
    before = (1, 0, 0, 0) if cause == "a8" else (1, 0, 0, 1)
    s = log.state()
    # 1. exactly one new necessity, counted at the failed event (the first retained evidence)
    assert history(s) == [(at, 1, EVIDENCE, None)]
    # 3. an outstanding obligation for that same necessity
    assert s.obligation is s.necessities[0] and s.rebuild_required
    # no trigger record is fabricated: only an id the rebuild evidence itself names
    named = None if cause == "a8" else log.events[1]["reservation_id"]
    assert s.obligation.reservation_id == named
    assert counts(s) == before and s.counts[P].by_cause == {}
    assert [e["kind"] for e in log.events].count("attempt_outcome") == 1
    # 4. an immediate campaign-global owner-review STOP: one event, no unit
    assert s.required_stops == [st.RequiredStop((R_HALTED,), at, None)]
    # no verified instance is installed
    assert s.cluster_instance == INSTANCE and s.cluster_instances == [(0, INSTANCE)]
    assert s.next().action is Action.RECORD_STOP
    log.reserve()
    refused(log, f"before the STOP event {at} requires is recorded")
    log.events.pop()
    log.stop("quarantine_rebuild_failed", trigger=at)
    s = log.state()
    assert s.next() == st.Next(Action.STOPPED, stops=(R_HALTED,), stop_seq=at + 1)
    assert s.stop_history[-1].unit is None  # campaign-global: no unit disposition
    log.reserve()
    refused(log, f"STOP {at + 1} awaits its owner review")
    log.events.pop()
    log.review(at + 1, "resume", "leave_missing")
    refused(log, "campaign-global; it takes no unit disposition")
    log.events.pop()
    log.review(at + 1, "resume")
    s = log.state()
    assert s.next().action is Action.REBUILD_REQUIRED  # the review discharged nothing
    log.reserve()
    refused(log, f"the rebuild obligation from event {at} is outstanding")


@pytest.mark.parametrize("first", ["path_b", "path_a"])
def test_a17_1_condition_4_is_evaluated_at_the_failed_rebuild(first) -> None:
    """A failed rebuild that is necessity #2 fires condition 4 there; its reasons share the one
    STOP event of that one triggering event."""
    log = Log()
    if first == "path_b":
        log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
        log.rebuilt()  # seq 5: #1 (path B)
        log.rebuilt(result="failed")  # seq 6: no obligation: #2
        at, expected = 6, [(5, 1, EVIDENCE, 5), (6, 2, EVIDENCE, None)]
    else:
        dirty(log)  # seq 4: #1
        log.rebuilt()  # seq 5: discharged
        log.attempt("complete")  # seq 6-9
        log.rebuilt(result="failed")  # seq 10: no obligation: #2
        at, expected = 10, [(4, 1, RETAINED, 5), (10, 2, EVIDENCE, None)]
    s = log.state()
    assert history(s) == expected and s.obligation.seq == at
    assert s.required_stops == [st.RequiredStop((R_REBUILD, R_HALTED), at, None)]
    log.stop(["second_rebuild", "quarantine_rebuild_failed"], trigger=at)
    retry(log, "verified")
    refused(log, f"{GATE} {at}")
    log.events.pop()
    log.review(at + 1, "resume")
    retry(log, "verified")
    s = log.state()
    assert s.rebuild_necessity_count == 2 and s.obligation is None and s.stops == ()


def test_a17_1_a_failed_quarantine_rebuild_keeps_exactly_one_halted_worker_stop() -> None:
    """Path A: the frozen halted-worker STOP is the failed event's one STOP; no duplicate."""
    log = Log()
    dirty(log)  # seq 4: #1, obligation
    log.rebuilt(result="failed")  # seq 5
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, None)] and s.obligation.seq == 4  # no second necessity
    assert s.required_stops == [st.RequiredStop((R_HALTED,), 5, None)]
    log.stop("quarantine_rebuild_failed", trigger=5)
    s = log.state()
    assert s.required_stops == [] and unresolved(s) == [(6, (R_HALTED,))]
    log.stop("quarantine_rebuild_failed", trigger=5)  # a second STOP for the same event
    refused(log, "which the log does not support")


def test_a17_1_a_failed_rebuild_installs_no_instance_and_permits_no_reservation() -> None:
    log = _no_obligation_failed("a8")
    log.stop("quarantine_rebuild_failed", trigger=5)
    log.review(6, "resume")
    log.instance = "f" * 64  # a launch on an instance no verified rebuild installed
    log.reserve()
    refused(log, "rebuild obligation from event 5 is outstanding")
    log.events.pop()
    log.instance = INSTANCE
    log.reserve()
    refused(log, "rebuild obligation from event 5 is outstanding")


def test_a17_1_reasons_from_separate_events_stay_separate_stops() -> None:
    """The unwritable dirty record's unit STOP (seq 4) and its failed rebuild's STOP (seq 5) are
    two triggering events, so two STOP events, each with its own review, in trigger order."""
    log = Log()
    rid = log.attempt("no_record", reason="writer_failure", entered=False)  # seq 4
    log.rebuilt(result="failed", trigger=rid)  # seq 5: accepted while STOP 4 is required (A16)
    s = log.state()
    assert s.required_stops == [
        st.RequiredStop((R_NO_RECORD,), 4, (P, 0)),
        st.RequiredStop((R_HALTED,), 5, None),
    ]
    assert history(s) == [(5, 1, EVIDENCE, None)]
    retry(log, "verified")
    refused(log, f"{GATE} 5")
    log.events.pop()
    log.stop("quarantine_rebuild_failed", trigger=5)  # out of trigger order
    refused(log, "event 4 requires")
    log.events.pop()
    log.stop("no_record_owner_review", trigger=4, role="phase_a", position=0)  # seq 6
    log.stop("quarantine_rebuild_failed", trigger=5)  # seq 7
    log.review(6, "resume", "reattempt_same_unit")  # seq 8: resolves the unit STOP only
    retry(log, "verified")
    refused(log, f"{GATE} 5")
    log.events.pop()
    log.review(7, "resume")  # seq 9
    retry(log, "verified")  # seq 10
    s = log.state()
    assert history(s) == [(5, 1, EVIDENCE, 10)] and s.stops == ()
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[0], 2)


# --- A17.1: the same-obligation retry gate --------------------------------------------------------


def _failed(obligation: bool, recorded: bool) -> Log:
    """A failed rebuild at seq 5 (Path A: dirty obligation from seq 4; else no obligation), its
    STOP required, or recorded at seq 6."""
    log = Log()
    if obligation:
        dirty(log)
    else:
        log.attempt("complete")
    log.rebuilt(result="failed")  # seq 5
    if recorded:
        log.stop("quarantine_rebuild_failed", trigger=5)
    return log


@pytest.mark.parametrize("result", ["verified", "failed"])
@pytest.mark.parametrize("recorded", [False, True], ids=["required", "active"])
@pytest.mark.parametrize("obligation", [True, False], ids=["path_a", "no_obligation"])
def test_a17_1_no_retry_before_the_failed_rebuild_s_review(obligation, recorded, result) -> None:
    log = _failed(obligation, recorded)
    rejected_without_mutation(log, lambda lg: retry(lg, result), f"{GATE} 5")
    s = log.state()
    assert s.rebuild_necessity_count == 1 and s.obligation is not None
    assert s.next().action is (Action.STOPPED if recorded else Action.RECORD_STOP)


@pytest.mark.parametrize("obligation", [True, False], ids=["path_a", "no_obligation"])
def test_a17_1_resume_permits_the_retry_which_discharges_without_counting(obligation) -> None:
    log = _failed(obligation, recorded=True)
    log.review(6, "resume")  # seq 7
    s = log.state()
    assert unresolved(s) == [] and s.obligation is not None  # resolved, still outstanding
    assert s.next().action is Action.REBUILD_REQUIRED  # retry permitted, reservation not
    log.reserve()
    refused(log, "rebuild obligation from event")
    log.events.pop()
    log.rebuilt(instance="f" * 64)  # seq 8
    s = log.state()
    first = (4, 1, RETAINED, 8) if obligation else (5, 1, EVIDENCE, 8)
    assert history(s) == [first] and s.obligation is None and s.rebuild_necessity_count == 1
    assert [(x.seq, x.resolved_by, x.disposition) for x in s.stop_history] == [(6, 7, "resume")]
    assert s.cluster_instance == "f" * 64 and s.next().action is Action.RESERVE


@pytest.mark.parametrize("result", ["verified", "failed"])
def test_a17_1_terminate_forbids_the_retry(result) -> None:
    log = _failed(True, recorded=True)
    log.review(6, "terminate")  # seq 7
    rejected_without_mutation(log, lambda lg: retry(lg, result), f"{AFTER} 7")
    assert log.state().next().action is Action.CLOSE


def test_a17_1_a_failed_retry_after_resume_needs_a_new_review_not_a_new_necessity() -> None:
    log = Log()
    log.attempt("complete", reset=False)  # seq 4: necessity #1 (a cleanup failure)
    log.rebuilt(result="failed")  # seq 5
    log.stop("quarantine_rebuild_failed", trigger=5)  # seq 6
    log.review(6, "resume")  # seq 7
    log.rebuilt(result="failed")  # seq 8: the retry fails again
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, None)] and s.obligation.seq == 4  # not #2
    assert s.required_stops == [st.RequiredStop((R_HALTED,), 8, None)]  # a new STOP event
    for r in ("verified", "failed"):
        rejected_without_mutation(log, lambda lg, r=r: retry(lg, r), f"{GATE} 8")
    log.stop("quarantine_rebuild_failed", trigger=8)  # seq 9
    for r in ("verified", "failed"):
        rejected_without_mutation(log, lambda lg, r=r: retry(lg, r), f"{GATE} 8")
    log.review(9, "resume")  # seq 10
    log.rebuilt(result="failed")  # seq 11: and once more
    log.stop("quarantine_rebuild_failed", trigger=11)  # seq 12
    log.review(12, "resume")  # seq 13
    log.rebuilt(instance="f" * 64)  # seq 14
    s = reload(log)
    assert history(s) == [(4, 1, RETAINED, 14)] and s.obligation is None
    assert s.rebuild_events == [(5, "failed"), (8, "failed"), (11, "failed"), (14, "verified")]
    assert [(x.seq, x.trigger_seq, x.resolved_by) for x in s.stop_history] == [
        (6, 5, 7),
        (9, 8, 10),
        (12, 11, 13),
    ]
    # a genuinely distinct later necessity is still counted
    log.attempt("complete", reset=False)  # PA[1]: #2
    s = log.state()
    assert [n.number for n in s.necessities] == [1, 2]
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 18, None)]


@pytest.mark.parametrize("kind", ["condition_4_required", "condition_4_active", "signalled"])
def test_a16_an_unrelated_stop_never_blocks_a_rebuild_that_has_not_failed(kind) -> None:
    """A16.3 preserved: before any failure, a rebuild is accepted while another STOP is required
    or active (the A17.1 gate concerns only a failed rebuild's own STOP)."""
    log = Log()
    if kind == "signalled":
        dirty(log)  # seq 4: #1
        log.stop("admission_or_budget")  # seq 5
    else:
        log.attempt("complete", reset=False)  # seq 4: #1
        log.rebuilt(instance="r" * 64)  # seq 5
        dirty(log)  # seq 9: #2 -> condition-4 STOP required
        if kind == "condition_4_active":
            log.stop("second_rebuild", trigger=9)
    log.rebuilt(instance="s" * 64)
    s = log.state()
    assert s.obligation is None and s.stops != ()


def test_a17_1_a_failed_rebuild_s_review_while_an_unrelated_stop_is_active() -> None:
    """The gate is the failed rebuild's own STOP: resuming another STOP never authorizes the
    retry; resuming the failed rebuild's STOP does, while the other STOP stays unresolved."""
    log = Log()
    dirty(log)  # seq 4: #1
    x = log.stop("admission_or_budget")  # seq 5: X
    log.rebuilt(result="failed")  # seq 6: accepted while X is active (A16.3)
    assert log.state().required_stops == [st.RequiredStop((R_HALTED,), 6, None)]
    h = log.stop("quarantine_rebuild_failed", trigger=6)  # seq 7: H
    assert unresolved(log.state()) == [(5, (R_BUDGET,)), (7, (R_HALTED,))]
    rejected_without_mutation(log, lambda lg: retry(lg, "verified"), f"{GATE} 6")  # H not first
    log.review(x, "resume")  # seq 8: X only
    s = log.state()
    assert unresolved(s) == [(7, (R_HALTED,))]
    assert s.next() == st.Next(Action.STOPPED, stops=(R_HALTED,), stop_seq=7)
    rejected_without_mutation(log, lambda lg: retry(lg, "verified"), f"{GATE} 6")
    del log.events[h + 1 :]  # back to X and H both unresolved: review H first instead
    log.review(h, "resume")  # seq 8: H only
    s = log.state()
    assert unresolved(s) == [(5, (R_BUDGET,))] and s.obligation.seq == 4
    assert s.next().action is Action.REBUILD_REQUIRED
    log.rebuilt(instance="f" * 64)  # seq 9: accepted while X is still active
    s = log.state()
    assert s.obligation is None and unresolved(s) == [(5, (R_BUDGET,))]
    log.reserve()
    refused(log, "STOP 5 awaits its owner review")


def test_a17_1_a_reviewed_failed_rebuild_never_blocks_a_later_obligation() -> None:
    """A resolved failed-rebuild STOP belongs to history only: a later, distinct obligation's
    rebuild is accepted at once, while that obligation's own condition-4 STOP is required."""
    log = Log()
    dirty(log)  # seq 4: #1
    log.rebuilt(result="failed")  # seq 5
    log.stop("quarantine_rebuild_failed", trigger=5)  # seq 6
    log.review(6, "resume")  # seq 7
    log.rebuilt()  # seq 8: discharges #1
    dirty(log)  # seq 12: #2, a new obligation and a condition-4 STOP
    s = log.state()
    assert s.obligation.seq == 12 and s.required_stops == [st.RequiredStop((R_REBUILD,), 12, None)]
    log.rebuilt(instance="f" * 64)  # seq 13
    s = log.state()
    assert history(s) == [(4, 1, RETAINED, 8), (12, 2, RETAINED, 13)] and s.obligation is None


def test_next_never_proposes_a_retry_before_the_failed_rebuild_s_review() -> None:
    log = _failed(True, recorded=False)
    assert log.state().next().action is Action.RECORD_STOP
    log.stop("quarantine_rebuild_failed", trigger=5)
    assert log.state().next() == st.Next(Action.STOPPED, stops=(R_HALTED,), stop_seq=6)
    log.review(6, "resume")
    assert log.state().next() == st.Next(Action.REBUILD_REQUIRED)


# --- A17.1 reconstruction -------------------------------------------------------------------------


def test_reload_a17_a_no_obligation_failed_rebuild() -> None:
    log = _no_obligation_failed("a8")
    s = reload(log)
    assert history(s) == [(5, 1, EVIDENCE, None)] and s.obligation.seq == 5
    assert s.required_stops == [st.RequiredStop((R_HALTED,), 5, None)]
    assert s.cluster_instances == [(0, INSTANCE)]


def test_reload_a17_b_failed_rebuild_before_its_review() -> None:
    log = _failed(True, recorded=True)
    s = reload(log)
    assert s.obligation.seq == 4 and unresolved(s) == [(6, (R_HALTED,))]
    for r in ("verified", "failed"):
        rejected_without_mutation(log, lambda lg, r=r: retry(lg, r), f"{GATE} 5")


def test_reload_a17_c_failed_rebuild_reviewed_with_resume() -> None:
    log = _failed(True, recorded=True)
    log.review(6, "resume")
    s = reload(log)
    assert s.stop_history[0].resolved_by == 7 and s.obligation.seq == 4
    assert s.next().action is Action.REBUILD_REQUIRED
    log.reserve()
    refused(log, "rebuild obligation from event 4 is outstanding")
    log.events.pop()
    retry(log, "verified")
    reload(log)  # the retry is permitted after a restart


def test_reload_a17_d_verified_retry() -> None:
    log = _failed(False, recorded=True)
    log.review(6, "resume")
    retry(log, "verified")  # seq 8
    s = reload(log)
    assert history(s) == [(5, 1, EVIDENCE, 8)] and s.obligation is None
    assert [(x.seq, x.resolved_by, x.disposition) for x in s.stop_history] == [(6, 7, "resume")]


def test_reload_a17_e_failed_retry_after_resume(tmp_path) -> None:
    log = _failed(True, recorded=True)
    log.review(6, "resume")  # seq 7
    retry(log, "failed")  # seq 8
    log.stop("quarantine_rebuild_failed", trigger=8)  # seq 9
    path, raw = tmp_path / "manifest.jsonl", None
    for e in log.events:  # the real append path
        raw = st.append(path, raw, e, qualification_run_ids=frozenset())
    s = st.load(path.read_bytes(), qualification_run_ids=frozenset())
    assert s.rebuild_necessity_count == 1 and s.obligation.seq == 4
    assert unresolved(s) == [(9, (R_HALTED,))]
    with pytest.raises(StateError, match=f"{GATE} 8"):
        st.append(
            path,
            raw,
            {**log.events[8], "seq": 10, "at": "2027-01-01T00:00:10Z"},
            qualification_run_ids=frozenset(),
        )
    assert path.read_bytes() == raw  # nothing was written


# --- A17.2: termination disposition ---------------------------------------------------------------


def _x_and_y() -> tuple[Log, int, int]:
    """Two retained, unresolved, campaign-global STOPs: X (signalled, seq 6) and Y (condition 4
    from the path-B rebuild at seq 7, recorded at seq 8), after the first Phase-A attempt."""
    log = Log()
    log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
    log.rebuilt()  # seq 5: #1
    x = log.stop("admission_or_budget")  # seq 6
    log.rebuilt()  # seq 7: #2 -> Y required
    y = log.stop("second_rebuild", trigger=7)  # seq 8
    return log, x, y


def test_a17_2_the_first_terminate_begins_termination_disposition() -> None:
    log, x, y = _x_and_y()
    log.review(x, "terminate")  # seq 9
    s = log.state()
    assert s.terminated_by == 9 and unresolved(s) == [(8, (R_REBUILD,))]  # X only
    assert s.next() == st.Next(Action.STOPPED, stops=(R_REBUILD,), stop_seq=8)
    rejected_without_mutation(log, lambda lg: lg.review(y, "resume"), "only be resolved with")
    rejected_without_mutation(log, lambda lg: lg.reserve(), f"{AFTER} 9")
    rejected_without_mutation(log, lambda lg: lg.review(x, "terminate"), "already resolved")


@pytest.mark.parametrize("first", ["x", "y"])
def test_a17_2_each_retained_stop_needs_its_own_terminate_in_either_order(first) -> None:
    log, x, y = _x_and_y()
    a, b = (x, y) if first == "x" else (y, x)
    log.review(a, "terminate")  # seq 9
    s = reload(log)
    assert s.terminated_by == 9 and [z.seq for z in s.unresolved_stops] == [b]
    rejected_without_mutation(
        log, lambda lg: lg.close(basis="owner_termination", termination=9), f"STOP {b} awaits"
    )
    log.review(b, "terminate")  # seq 10
    s = log.state()
    assert s.terminated_by == 9 and s.unresolved_stops == ()
    assert [(z.seq, z.resolved_by) for z in s.stop_history] == sorted([(a, 9), (b, 10)])
    log.close(basis="owner_termination", termination=9)
    assert reload(log).closed["basis"] == "owner_termination"


def test_a17_2_a_stop_required_but_unrecorded_cannot_meet_a_first_terminate() -> None:
    """The A17 pending-unrecorded-at-terminate state is unreachable: an owner review is refused
    while any required STOP is unrecorded, so every STOP required before the first terminate is
    already recorded when it is retained, and nothing after it can require a new one."""
    log = Log()
    log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
    log.rebuilt()  # seq 5: #1
    x = log.stop("admission_or_budget")  # seq 6
    log.rebuilt()  # seq 7: #2 -> Y required, not recorded
    s = log.state()
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 7, None)]
    for d in ("terminate", "resume"):
        rejected_without_mutation(
            log, lambda lg, d=d: lg.review(x, d), "owner_review before the STOP event 7 requires"
        )
    assert log.state().terminated_by is None  # termination disposition did not begin
    log.stop("second_rebuild", trigger=7)  # seq 8: materialized first
    log.review(x, "terminate")  # seq 9
    log.review(8, "terminate")  # seq 10
    log.close(basis="owner_termination", termination=9)
    assert log.state().closed is not None


@pytest.mark.parametrize("stop", ["signalled", "derived", "duplicate"])
def test_a17_2_no_campaign_stopped_after_termination(stop) -> None:
    log, x, y = _x_and_y()
    log.review(x, "terminate")  # seq 9
    if stop == "signalled":
        add = lambda lg: lg.stop("freeze_or_provenance_mismatch")  # noqa: E731
    elif stop == "derived":
        add = lambda lg: lg.stop("second_rebuild", trigger=7)  # noqa: E731
    else:
        add = lambda lg: lg.stop("admission_or_budget")  # noqa: E731
    rejected_without_mutation(log, add, f"campaign_stopped {AFTER} 9")


@pytest.mark.parametrize(
    "event", ["verified_discharge", "failed_discharge", "verified_path_b", "failed_path_b"]
)
def test_a17_2_no_rebuild_evidence_after_termination(event) -> None:
    """Neither a discharging nor a path-B/A8-style rebuild, verified or failed, is accepted after
    termination; no necessity is counted and no STOP arises."""
    log = Log()
    if event.endswith("discharge"):
        dirty(log)  # seq 4: an outstanding obligation
    else:
        log.attempt("complete")  # seq 1-4: none
    log.stop("admission_or_budget")  # seq 5
    log.review(5, "terminate")  # seq 6
    count = log.state().rebuild_necessity_count
    result = event.split("_")[0]
    rejected_without_mutation(log, lambda lg: retry(lg, result), f"cluster_rebuilt {AFTER} 6")
    s = log.state()
    assert s.rebuild_necessity_count == count and s.required_stops == []


def test_a17_2_no_reservation_or_reattempt_after_termination() -> None:
    log = Log()
    log.attempt("no_record", reason="operator_abort", entered=True)  # seq 4
    log.stop("post_agent_unretryable", trigger=4, role="phase_a", position=0)  # seq 5
    log.review(5, "resume", "reattempt_same_unit")  # seq 6: authorized, not yet run
    log.stop("admission_or_budget")  # seq 7
    log.review(7, "terminate")  # seq 8
    s = log.state()
    assert s.unit_status(P, 0) is UnitStatus.REATTEMPT_AUTHORIZED  # the authorization is retained
    assert s.next().action is Action.CLOSE  # but never executed
    rejected_without_mutation(log, lambda lg: lg.reserve(), f"attempt_reserved {AFTER} 8")
    log.close(basis="owner_termination", termination=8)
    s = reload(log)
    assert s.closed["phase_a_unresolved"] == list(range(250)) and s.counts[P].attempts == 1


def test_a17_2_no_first_or_automatic_reservation_after_termination() -> None:
    log = Log()
    log.attempt("complete")  # PA[0], seq 1-4
    log.attempt("discard", phase="pre_agent", cause="no_steady_state")  # PA[1], seq 5-8
    log.stop("admission_or_budget")  # seq 9
    log.review(9, "terminate")  # seq 10
    s = log.state()
    assert s.unit_status(P, 1) is UnitStatus.REATTEMPT_ALLOWED and s.obligation is None
    rejected_without_mutation(log, lambda lg: lg.reserve(), f"attempt_reserved {AFTER} 10")
    log.close(basis="owner_termination", termination=10)
    s = reload(log)
    assert s.counts[P].attempts == 2 and s.closed["phase_a_canonical"] == 1


def test_a17_2_accounting_is_not_execution_after_termination() -> None:
    log = Log()
    rid = log.attempt("complete")
    log.stop("admission_or_budget")  # seq 5
    log.review(5, "terminate")  # seq 6
    log.add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled",
            cost_usd="0.04")  # fmt: skip
    s = log.state()
    assert s.reservations[rid].accounting == "reconciled" and s.next().action is Action.CLOSE


# --- A17.2: unit-specific STOPs under termination -------------------------------------------------


def _unit_and_global() -> Log:
    """A unit-specific STOP U (seq 5, PA[0] without a canonical record) and a campaign-global
    STOP G (seq 6), both unresolved."""
    log = Log()
    log.attempt("no_record", reason="operator_abort", entered=True)  # seq 4
    log.stop("post_agent_unretryable", trigger=4, role="phase_a", position=0)  # seq 5: U
    log.stop("admission_or_budget")  # seq 6: G
    return log


def test_a17_2_unit_dispositions_under_termination() -> None:
    log = _unit_and_global()
    log.review(6, "terminate")  # seq 7: G, no unit disposition
    rejected_without_mutation(
        log, lambda lg: lg.close(basis="owner_termination", termination=7), "STOP 5 awaits"
    )
    rejected_without_mutation(log, lambda lg: lg.review(5, "terminate"), "needs a unit disposition")
    rejected_without_mutation(
        log, lambda lg: lg.review(5, "terminate", "reattempt_same_unit"), "terminate cannot"
    )
    rejected_without_mutation(
        log, lambda lg: lg.review(5, "resume", "leave_missing"), "only be resolved with"
    )
    log.review(5, "terminate", "leave_missing")  # seq 8
    log.close(basis="owner_termination", termination=7)
    s = reload(log)
    assert s.closed["phase_a_terminally_missing"] == [0] and s.unit_status(P, 0) is (
        UnitStatus.TERMINALLY_MISSING
    )


def test_a17_2_a_global_stop_takes_no_unit_disposition_under_termination() -> None:
    log = _unit_and_global()
    log.review(5, "terminate", "leave_missing")  # seq 7: U first
    rejected_without_mutation(
        log, lambda lg: lg.review(6, "terminate", "leave_missing"), "campaign-global"
    )
    log.review(6, "terminate")
    log.close(basis="owner_termination", termination=7)
    assert reload(log).closed is not None


# --- A17.2: the termination close and the rebuild obligation --------------------------------------


@pytest.mark.parametrize("how", ["path_a_dirty", "failed_rebuild"])
def test_a17_2_a_termination_close_keeps_the_obligation_truthfully_outstanding(how) -> None:
    log = Log()
    if how == "path_a_dirty":
        dirty(log)  # seq 4: obligation
        log.stop("admission_or_budget")  # seq 5
        stop, obligation, rebuilt = 5, 4, []
    else:
        dirty(log)  # seq 4: obligation
        log.rebuilt(result="failed")  # seq 5
        stop, obligation, rebuilt = log.stop("quarantine_rebuild_failed", trigger=5), 4, [5]
    log.review(stop, "terminate")  # seq 6 or 7
    term = log.last
    s = reload(log)
    assert s.obligation.seq == obligation and s.obligation.rebuilt_by is None
    assert s.next().action is Action.CLOSE
    rejected_without_mutation(log, lambda lg: retry(lg, "verified"), AFTER)
    rejected_without_mutation(log, lambda lg: lg.reserve(), AFTER)
    log.close(basis="owner_termination", termination=term)
    s = reload(log)
    assert s.closed["basis"] == "owner_termination" and s.closed["phase_a_canonical"] == 0
    assert s.unresolved(P) == list(range(250))  # the schedule need not execute
    assert s.obligation.seq == obligation and s.obligation.rebuilt_by is None  # never discharged
    assert [n.rebuilt_by for n in s.necessities] == [None]  # no successful rebuild fabricated
    assert [x for x, r in s.rebuild_events if r == "verified"] == []
    assert [x for x, _ in s.rebuild_events] == rebuilt


def test_a17_2_normal_close_still_refuses_an_outstanding_obligation() -> None:
    log = Log()
    for _ in range(299):
        log.attempt("complete")
    log.attempt("complete", reset=False)  # the last unit: an obligation
    s = log.state()
    assert s.unresolved(P) == [] and s.obligation is not None and s.terminated_by is None
    rejected_without_mutation(
        log, lambda lg: lg.close(), "close while the rebuild obligation from event 1200"
    )
    rejected_without_mutation(
        log,
        lambda lg: lg.close(basis="owner_termination", termination=None),
        "close while the rebuild obligation",
    )


def test_a17_2_close_without_the_remaining_terminate_is_refused_after_reload() -> None:
    log, x, y = _x_and_y()
    log.review(y, "terminate")  # seq 9
    s = reload(log)
    assert s.terminated_by == 9 and unresolved(s) == [(6, (R_BUDGET,))]
    rejected_without_mutation(
        log, lambda lg: lg.close(basis="owner_termination", termination=9), "STOP 6 awaits"
    )
    rejected_without_mutation(log, lambda lg: lg.review(x, "resume"), "only be resolved with")
    rejected_without_mutation(
        log, lambda lg: lg.close(basis="normal_completion", termination=None), "STOP 6 awaits"
    )


def test_a17_2_the_termination_close_states_the_termination() -> None:
    log, x, y = _x_and_y()
    log.review(x, "terminate")  # seq 9
    log.review(y, "terminate")  # seq 10
    rejected_without_mutation(log, lambda lg: lg.close(), "close states")
    rejected_without_mutation(
        log, lambda lg: lg.close(basis="owner_termination", termination=10), "close states"
    )
    log.close(basis="owner_termination", termination=9)
    rejected_without_mutation(
        log, lambda lg: lg.stop("admission_or_budget"), "after campaign_closed"
    )


# --- A17.2 reconstruction (§18 A-E) ---------------------------------------------------------------


def test_reload_a17_2_a_first_terminate_with_another_unresolved_stop() -> None:
    log, x, y = _x_and_y()
    log.review(x, "terminate")  # seq 9
    s = reload(log)
    assert s.terminated_by == 9 and unresolved(s) == [(8, (R_REBUILD,))]
    rejected_without_mutation(log, lambda lg: lg.review(y, "resume"), "only be resolved with")
    rejected_without_mutation(
        log, lambda lg: lg.close(basis="owner_termination", termination=9), "STOP 8 awaits"
    )


def test_reload_a17_2_b_required_unrecorded_stop_at_attempted_terminate() -> None:
    log = Log()
    log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
    log.rebuilt()
    x = log.stop("admission_or_budget")
    log.rebuilt()  # Y required
    s = reload(log)
    assert s.required_stops == [st.RequiredStop((R_REBUILD,), 7, None)]
    rejected_without_mutation(log, lambda lg: lg.review(x, "terminate"), "requires")
    assert reload(log).terminated_by is None


def test_reload_a17_2_c_outstanding_obligation_at_terminate(tmp_path) -> None:
    log = Log()
    dirty(log)  # seq 4
    log.stop("admission_or_budget")  # seq 5
    log.review(5, "terminate")  # seq 6
    path, raw = tmp_path / "manifest.jsonl", None
    for e in log.events:
        raw = st.append(path, raw, e, qualification_run_ids=frozenset())
    s = st.load(path.read_bytes(), qualification_run_ids=frozenset())
    assert s.obligation.seq == 4 and s.terminated_by == 6
    for add in (lambda lg: retry(lg, "verified"), lambda lg: retry(lg, "failed"), Log.reserve):
        rejected_without_mutation(log, add, AFTER)
    log.close(basis="owner_termination", termination=6)
    raw = st.append(path, raw, log.events[-1], qualification_run_ids=frozenset())
    assert st.load(raw, qualification_run_ids=frozenset()).closed is not None


def test_reload_a17_2_d_all_pre_termination_stops_reviewed() -> None:
    log = _unit_and_global()
    log.review(6, "terminate")
    log.review(5, "terminate", "leave_missing")
    log.close(basis="owner_termination", termination=7)
    s = reload(log)
    assert s.closed["basis"] == "owner_termination" and s.obligation is None
    assert s.unresolved(P) == list(range(1, 250)) and s.terminally_missing == {(P, 0): 8}
    assert [(z.seq, z.resolved_by, z.disposition) for z in s.stop_history] == [
        (5, 8, "terminate"),
        (6, 7, "terminate"),
    ]


def test_reload_a17_2_e_illegal_post_termination_rebuild(tmp_path) -> None:
    log = Log()
    dirty(log)
    log.stop("admission_or_budget")
    log.review(5, "terminate")  # seq 6
    path, raw = tmp_path / "manifest.jsonl", None
    for e in log.events:
        raw = st.append(path, raw, e, qualification_run_ids=frozenset())
    for result in ("verified", "failed"):
        rejected_without_mutation(log, lambda lg, r=result: retry(lg, r), f"{AFTER} 6")
        retry(log, result)
        with pytest.raises(StateError, match=f"{AFTER} 6"):
            st.append(path, raw, log.events[-1], qualification_run_ids=frozenset())
        log.events.pop()
        assert path.read_bytes() == raw
