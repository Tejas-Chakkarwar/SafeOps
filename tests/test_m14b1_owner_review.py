"""M14B-1: STOP identity, retained owner reviews, unit dispositions, thresholds after `resume`,
close gating, the A15.1 post-agent no-record accounting, the discard phase/cause and no-record
reason taxonomies, and the cluster-instance evidence seam (decision 0047 §6, §7.1; clarification
A15.1-A15.11).

Every log is built event by event from literal inputs; every expected count, seq, reason and
position is a literal, never read back from the state under test. Fabricated logs only; offline.
"""

from __future__ import annotations

import pytest

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.manifest import EventKind, ManifestError, StopReason
from safeops.experiment.campaign.schedule import Role, do_nothing_positions, phase_a_positions
from safeops.experiment.campaign.state import (
    Action,
    Authorization,
    Disposition,
    StateError,
    UnitStatus,
)
from tests.m14b1_fakes import COMMIT, INSTANCE, MODEL, Log

P = Role.PHASE_A
D = Role.DO_NOTHING
PA = phase_a_positions()
DN = do_nothing_positions()

R_UNRETRYABLE = StopReason.POST_AGENT_UNRETRYABLE
R_SAME = StopReason.SAME_CAUSE_REPEATED
R_25 = StopReason.DISCARD_THRESHOLD
R_EXHAUSTED = StopReason.ATTEMPTS_EXHAUSTED
R_REBUILD = StopReason.SECOND_REBUILD
R_BUDGET = StopReason.ADMISSION_OR_BUDGET


def refused(log: Log, match: str) -> None:
    with pytest.raises(StateError, match=match):
        log.state()


def post_agent_no_record(log: Log, reason: str = "operator_abort") -> int:
    """One attempt of the next unit ending in a post-agent no-record; returns its outcome seq."""
    log.attempt("no_record", reason=reason, entered=True)
    return log.last


def counters(s: st.CampaignState) -> tuple:
    c = s.counts[P]
    return (
        c.attempts,
        c.discarded_attempts,
        sum(c.by_cause.values()),
        c.post_agent_no_record,
        c.canonical,
    )


# --- STOP identity -------------------------------------------------------------------------------


def test_a_stop_is_a_retained_event_whose_seq_is_its_identity() -> None:
    log = Log()
    log.attempt("discard", phase="post_agent", cause="infrastructure_failure")  # seq 1..4
    s = log.state()
    assert s.next().action is Action.RECORD_STOP and s.stops == (R_UNRETRYABLE,)
    assert (s.required_stop.trigger_seq, s.required_stop.unit) == (4, (P, 0))
    log.stop(["post_agent_unretryable"], trigger=4, role="phase_a", position=0)  # seq 5
    s = log.state()
    n = s.next()
    assert (n.action, n.stop_seq, n.stops) == (Action.STOPPED, 5, (R_UNRETRYABLE,))
    assert [x.seq for x in s.stop_history] == [5] and s.unresolved_stops == (s.stops_by_seq[5],)
    assert s.stops_by_seq[5].resolved_by is None


@pytest.mark.parametrize(
    "stated",
    [
        {"reasons": ["discard_threshold"], "trigger": 4, "role": "phase_a", "position": 0},
        {"reasons": ["post_agent_unretryable", "stub_abort"], "trigger": 4, "role": "phase_a",
         "position": 0},
        {"reasons": ["post_agent_unretryable"], "trigger": 3, "role": "phase_a", "position": 0},
        {"reasons": ["post_agent_unretryable"], "trigger": None, "role": "phase_a",
         "position": 0},
        {"reasons": ["post_agent_unretryable"], "trigger": 4, "role": None, "position": None},
        {"reasons": ["post_agent_unretryable"], "trigger": 4, "role": "phase_a", "position": 1},
        {"reasons": ["admission_or_budget"], "trigger": None, "role": None, "position": None},
    ],
)  # fmt: skip
def test_the_recorded_stop_must_be_exactly_the_one_the_log_requires(stated) -> None:
    log = Log()
    log.attempt("discard", phase="post_agent", cause="infrastructure_failure")
    log.stop(stated["reasons"], trigger=stated["trigger"], role=stated["role"],
             position=stated["position"])  # fmt: skip
    refused(log, "event 4 requires")


@pytest.mark.parametrize("kind", ["reserve", "review", "close", "signalled"])
def test_only_accounting_and_rebuild_evidence_precede_the_required_stop(kind) -> None:
    log = Log()
    rid = log.attempt("discard", phase="post_agent", cause="infrastructure_failure")
    log.add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled",
            cost_usd="0.01")  # fmt: skip
    assert log.state().next().action is Action.RECORD_STOP  # accounting is allowed
    log.rebuilt()  # rebuild evidence is accepted here too (A16.3); it records no STOP
    assert log.state().next().action is Action.RECORD_STOP
    if kind == "reserve":
        log.reserve(attempt=2)
    elif kind == "review":
        log.review(4)
    elif kind == "close":
        log.close()
    else:
        log.stop("admission_or_budget")
        refused(log, "event 4 requires")
        return
    refused(log, "before the STOP event 4 requires is recorded")


def test_a_second_stop_while_one_is_unresolved_is_retained_separately() -> None:
    log = Log()
    log.stop("admission_or_budget")  # seq 1
    log.stop("freeze_or_provenance_mismatch")  # seq 2: its own STOP (A16.3)
    s = log.state()
    assert [(x.seq, x.reasons) for x in s.unresolved_stops] == [
        (1, (R_BUDGET,)),
        (2, (StopReason.FREEZE_OR_PROVENANCE_MISMATCH,)),
    ]
    log.reserve()
    refused(log, "while STOP 1, 2 awaits its owner review")


def test_a_derivable_stop_with_no_qualifying_event_is_refused() -> None:
    log = Log()
    log.attempt("complete")
    log.stop("same_cause_repeated")
    refused(log, "does not support")


def test_stop_ids_are_distinct_increasing_and_survive_resolution() -> None:
    log = Log()
    ids = []
    for _ in range(3):
        ids.append(log.stop("admission_or_budget"))
        log.review(ids[-1], "resume")
    assert ids == [1, 3, 5]
    s = log.state()
    assert [(x.seq, x.resolved_by) for x in s.stop_history] == [(1, 2), (3, 4), (5, 6)]
    assert [r["stop_seq"] for r in s.reviews] == [1, 3, 5]


# --- owner-review references (A15.2, A15.5) ------------------------------------------------------


def test_a_review_resolves_exactly_the_active_stop() -> None:
    log = Log()
    stop = log.stop("admission_or_budget")  # seq 1
    review = log.review(stop, "resume", note="budget reconciled; continue")  # seq 2
    s = log.state()
    assert (stop, review) == (1, 2)
    assert s.unresolved_stops == () and s.stops == ()
    assert (s.stop_history[0].resolved_by, s.stop_history[0].disposition.value) == (2, "resume")
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[0], 1)


@pytest.mark.parametrize(("ref", "match"), [(2, "future event 2"), (9, "future event 9")])
def test_a_review_of_a_future_stop_is_refused(ref, match) -> None:
    log = Log()
    log.stop("admission_or_budget")  # seq 1
    log.review(ref)  # seq 2
    refused(log, match)


def test_a_review_of_an_event_that_is_not_a_stop_is_refused() -> None:
    log = Log()
    log.stop("admission_or_budget")  # seq 1
    log.review(0)  # campaign_opened
    refused(log, "references event 0, not a STOP")


def test_a_review_with_no_active_stop_is_refused() -> None:
    log = Log()
    log.attempt("complete")
    log.review(0)
    refused(log, "while no STOP is active")


def test_a_second_review_of_one_stop_is_refused() -> None:
    log = Log()
    stop = log.stop("admission_or_budget")
    log.review(stop, "resume")
    log.review(stop, "resume")  # duplicate resolution
    refused(log, "while no STOP is active")


def test_a_review_of_an_already_resolved_stop_cannot_resolve_the_active_one() -> None:
    log = Log()
    first = log.stop("admission_or_budget")  # seq 1
    log.review(first, "resume")  # seq 2
    second = log.stop("admission_or_budget")  # seq 3
    log.review(first, "resume")  # reuse: names the resolved STOP 1
    refused(log, "STOP 1 is already resolved by owner review 2")
    log.events.pop()
    s = log.state()
    assert [x.seq for x in s.unresolved_stops] == [second] and s.next().action is Action.STOPPED


def test_one_review_never_resolves_a_later_stop() -> None:
    log = Log()
    first = log.stop("admission_or_budget")
    log.review(first, "resume")
    log.stop("admission_or_budget")  # seq 3: needs its own review
    s = log.state()
    assert [x.resolved_by for x in s.stop_history] == [2, None]
    assert s.next().action is Action.STOPPED
    log.reserve()
    refused(log, "STOP 3 awaits its owner review")
    log.events.pop()
    log.close(basis="owner_termination", termination=2)
    refused(log, "STOP 3 awaits its owner review")


@pytest.mark.parametrize(
    "change",
    [
        {"stop_seq": [1, 3]},  # several STOPs
        {"stop_seq": None},  # no STOP
        {"stop_seq": -1},
        {"stop_seq": "1"},
        {"disposition": "continue"},
        {"disposition": None},
        {"unit_disposition": "skip"},
        {"unit_disposition": "replace_seed"},
        {"note": ""},
        {"note": "x" * 501},
        {"extra": 1},
    ],
)
def test_malformed_owner_reviews_are_refused(change) -> None:
    e = {
        "format": mf.MANIFEST_FORMAT,
        "format_version": 1,
        "seq": 4,
        "kind": "owner_review",
        "at": "2027-01-01T00:00:00Z",
        "stop_seq": 1,
        "disposition": "resume",
        "unit_disposition": None,
        "note": None,
    }
    e.update(change)
    with pytest.raises(ManifestError):
        mf.check_event(e, 4)


# --- unit dispositions (A15.11) ------------------------------------------------------------------


def _unit_stop(log: Log, attempts: int = 1) -> int:
    """Unit PA[0]: `attempts - 1` retryable pre-agent discards, then a post-agent no-record;
    the required unit-specific STOP is recorded. Returns its seq."""
    for _ in range(attempts - 1):
        log.attempt("discard", phase="pre_agent", cause="injection_failed")
    trigger = post_agent_no_record(log)
    reasons = (
        ["attempts_exhausted", "post_agent_unretryable"]
        if attempts == 3
        else ["post_agent_unretryable"]
    )
    return log.stop(reasons, trigger=trigger, role="phase_a", position=0)


@pytest.mark.parametrize(
    ("attempts", "disposition", "unit", "valid", "status"),
    [
        (1, "resume", "reattempt_same_unit", True, UnitStatus.REATTEMPT_AUTHORIZED),
        (2, "resume", "reattempt_same_unit", True, UnitStatus.REATTEMPT_AUTHORIZED),
        (1, "resume", "leave_missing", True, UnitStatus.TERMINALLY_MISSING),
        (1, "terminate", "leave_missing", True, UnitStatus.TERMINALLY_MISSING),
        (3, "resume", "leave_missing", True, UnitStatus.TERMINALLY_MISSING),
        (3, "terminate", "leave_missing", True, UnitStatus.TERMINALLY_MISSING),
        (1, "terminate", "reattempt_same_unit", "terminate cannot authorize", None),
        (3, "resume", "reattempt_same_unit", "used all 3 attempts", None),
        (1, "resume", None, "needs a unit disposition", None),
        (1, "terminate", None, "needs a unit disposition", None),
    ],
)
def test_the_unit_disposition_matrix(attempts, disposition, unit, valid, status) -> None:
    log = Log()
    stop = _unit_stop(log, attempts)
    log.review(stop, disposition, unit)
    if valid is not True:
        refused(log, valid)
        return
    s = log.state()
    assert s.unit_status(P, 0) is status and s.unresolved_stops == ()
    assert s.stop_history[0].unit_disposition.value == unit
    assert s.started[(P, 0)] == attempts  # history kept


@pytest.mark.parametrize("unit", ["leave_missing", "reattempt_same_unit"])
@pytest.mark.parametrize("disposition", ["resume", "terminate"])
def test_a_campaign_global_stop_takes_no_unit_disposition(disposition, unit) -> None:
    log = Log()
    log.attempt("discard")  # a retryable discard: the unit is not awaiting the owner
    stop = log.stop("admission_or_budget")
    log.review(stop, disposition, unit)
    refused(log, "campaign-global; it takes no unit disposition")


def test_reattempt_same_unit_is_the_exact_unit_and_the_next_attempt_number() -> None:
    log = Log()
    stop = _unit_stop(log, attempts=2)
    review = log.review(stop, "resume", "reattempt_same_unit")
    n = log.state().next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[0], 3)
    assert n.authorization is Authorization.OWNER_REVIEW
    other_seed = (PA[0].fault_id, PA[0].fault_seed + 100, PA[0].trial_index)
    other_trial = (PA[0].fault_id, PA[0].fault_seed, PA[0].trial_index + 1)
    for unit, position in ((other_seed, 0), (other_trial, 0), (PA[1].unit, 1)):
        log.reserve(unit=unit, position=position, attempt=3)
        refused(log, "next unresolved position")
        log.events.pop()
    log.reserve(attempt=2)
    refused(log, "attempt_number 2, expected 3")
    log.events.pop()
    rid = log.attempt("complete")
    s = log.state()
    r = s.reservations[rid]
    assert (r.unit, r.attempt_number, r.authorized_by) == (PA[0].unit, 3, review)
    assert s.authorized == {} and s.unit_status(P, 0) is UnitStatus.COMPLETE


def test_an_authorization_survives_a_refused_admission_and_is_consumed_by_one_attempt() -> None:
    log = Log()
    stop = _unit_stop(log)
    review = log.review(stop, "resume", "reattempt_same_unit")
    log.refuse(log.reserve())  # not an attempt (A3): the authorization stays
    assert log.state().authorized == {(P, 0): review}
    log.attempt("discard", phase="pre_agent", cause="no_steady_state")  # attempt 2 consumes it
    s = log.state()
    assert s.authorized == {} and s.started[(P, 0)] == 2
    n = s.next()  # the discard is retryable under the frozen rules: an automatic attempt 3
    assert (n.position, n.attempt_number, n.authorization) == (PA[0], 3, Authorization.AUTOMATIC)


def test_leave_missing_is_terminal_and_the_schedule_moves_on() -> None:
    log = Log()
    stop = _unit_stop(log)
    review = log.review(stop, "resume", "leave_missing")
    s = log.state()
    assert s.terminally_missing == {(P, 0): review}
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, PA[1], 1)
    log.reserve(unit=PA[0].unit, position=0, attempt=2)
    refused(log, "next unresolved position")


def test_an_awaiting_unit_is_never_reserved_after_its_stop_resolves_without_disposition() -> None:
    """Defensive: a unit whose last attempt stopped for review has no automatic re-attempt."""
    log = Log()
    _unit_stop(log)
    s = log.state()
    assert s.unit_status(P, 0) is UnitStatus.OWNER_REVIEW and (P, 0) in s.awaiting
    assert s._authorization((P, 0)) is None


# --- placement: automatic vs owner-authorized same-unit re-attempts (A15.11, §13) ---------------


def _later_unit_refused(log: Log) -> str:
    log.reserve(unit=PA[1].unit, position=1, attempt=1)
    with pytest.raises(StateError, match="next unresolved position") as exc:
        log.state()
    log.events.pop()
    return str(exc.value)


def test_owner_authorized_and_automatic_reattempts_take_the_same_place() -> None:
    auto = Log()
    auto.attempt("discard", phase="pre_agent", cause="injection_failed")  # frozen D4 retry
    owner = Log()
    stop = _unit_stop(owner)
    owner.review(stop, "resume", "reattempt_same_unit")
    a, o = auto.state().next(), owner.state().next()
    assert (a.action, a.position, a.attempt_number) == (Action.RESERVE, PA[0], 2)
    assert (o.action, o.position, o.attempt_number) == (Action.RESERVE, PA[0], 2)
    assert (a.authorization, o.authorization) == (
        Authorization.AUTOMATIC,
        Authorization.OWNER_REVIEW,
    )
    # Neither lets a later planned unit go first, and both refuse it identically.
    a_msg, o_msg = _later_unit_refused(auto), _later_unit_refused(owner)
    assert a_msg.split(": ", 1)[1] == o_msg.split(": ", 1)[1]
    for log in (auto, owner):
        log.attempt("complete")
        n = log.state().next()
        assert (n.position, n.attempt_number, n.authorization) == (
            PA[1],
            1,
            Authorization.FIRST,
        )


# --- N1: post-agent no-record accounting (A15.1, A15.8) ----------------------------------------


def test_a_raw_post_agent_no_record_is_a_non_discard_attempt_and_a_stop() -> None:
    log = Log()
    trigger = post_agent_no_record(log)
    s = log.state()
    # attempts, discarded, same-cause total, post-agent no-record, canonical
    assert counters(s) == (1, 0, 0, 1, 0)
    report = s.discard_report(P)
    assert (report["attempts"], report["discarded_attempts"], report["discard_rate"]) == (1, 0, 0.0)
    assert report["by_cause"] == {} and report["post_agent_no_record_attempts"] == 1
    assert report["units_needing_a_discard"] == []
    assert s.required_stop == st.RequiredStop((R_UNRETRYABLE,), trigger, (P, 0))
    assert s.unit_status(P, 0) is UnitStatus.OWNER_REVIEW
    log.stop("post_agent_unretryable", trigger=trigger, role="phase_a", position=0)
    log.reserve(attempt=2)  # never retried automatically
    refused(log, "awaits its owner review")


@pytest.mark.parametrize(
    ("disposition", "unit", "after"),
    [
        ("resume", "reattempt_same_unit", (2, 0, 0, 1, 1)),
        ("resume", "leave_missing", (2, 0, 0, 1, 1)),
        ("terminate", "leave_missing", (1, 0, 0, 1, 0)),
    ],
)
def test_no_owner_disposition_reclassifies_the_post_agent_no_record(
    disposition, unit, after
) -> None:
    log = Log()
    trigger = post_agent_no_record(log)
    stop = log.stop("post_agent_unretryable", trigger=trigger, role="phase_a", position=0)
    rid = log.events[1]["reservation_id"]
    log.review(stop, disposition, unit)
    s = log.state()
    assert counters(s) == (1, 0, 0, 1, 0)  # unchanged by the review
    assert s.reservations[rid].disposition is Disposition.STOP_NO_RECORD
    assert s.reservations[rid].cause_key is None
    if disposition == "resume":
        log.attempt("complete")  # the re-attempt (attempt 2) or the next unit (PA[1])
    s = log.state()
    assert counters(s) == after
    assert s.reservations[rid].disposition is Disposition.STOP_NO_RECORD
    assert s.discard_report(P)["discarded_attempts"] == 0
    if unit == "reattempt_same_unit":
        assert s.canonical_reservation(P, 0).attempt_number == 2
    else:
        assert s.unit_status(P, 0) is UnitStatus.TERMINALLY_MISSING


# --- thresholds after resume (A15.4) ----------------------------------------------------------


def test_same_cause_3_resume_4_stops_resume_5_stops() -> None:
    log = Log()
    fired = []
    for n in range(1, 6):
        log.attempt("discard", cause="no_steady_state")
        s = log.state()
        assert s.counts[P].by_cause[("pre_agent", "no_steady_state")] == n
        if n < 3:
            assert s.stops == ()
        else:
            assert s.stops == (R_SAME,) and s.required_stop.unit is None  # campaign-global
            stop = log.stop("same_cause_repeated", trigger=log.last)
            fired.append(stop)
            log.review(stop, "resume")
        log.attempt("complete")  # the automatic re-attempt of the same unit
    s = log.state()
    # seq 0 opens; each attempt is 4 events; each STOP and its review are one event each
    assert fired == [21, 31, 41]
    assert [(x.seq, x.reasons, x.resolved_by) for x in s.stop_history] == [
        (21, (R_SAME,), 22),
        (31, (R_SAME,), 32),
        (41, (R_SAME,), 42),
    ]
    assert s.counts[P].by_cause[("pre_agent", "no_steady_state")] == 5  # never reset


def test_25_resume_26_stops_with_condition_3_alone(monkeypatch) -> None:
    """Condition 3 isolated (the same-cause limit raised); its cumulative edge after resume."""
    monkeypatch.setattr(st, "SAME_CAUSE_LIMIT", 10**6)
    log = Log()
    for _ in range(24):
        log.attempt("discard")
        log.attempt("complete")
    assert log.state().stops == () and log.state().counts[P].discarded_attempts == 24
    log.attempt("discard")
    assert log.state().stops == (R_25,)
    stop = log.stop("discard_threshold", trigger=log.last)
    log.review(stop, "resume")
    log.attempt("complete")
    assert log.state().stops == ()  # a completed record is not a qualifying event
    log.attempt("no_record", reason="preflight_failure")  # an R1 no-record: the 26th discard
    s = log.state()
    assert s.stops == (R_25,) and s.counts[P].discarded_attempts == 26


# The production-representable, retryable Phase-A discard keys the record taxonomy admits,
# except pre_run_dirty (whose quarantine rebuild is a separate lifecycle, 0031 §8.5).
VALID_KEYS = [
    ("discard", "pre_agent", "workload_generator_busy"),
    ("discard", "pre_agent", "no_steady_state"),
    ("discard", "pre_agent", "injection_failed"),
    ("discard", "pre_agent", "detection_unmeasurable"),
    ("discard", "pre_agent", "silent_non_injection"),
    ("discard", "pre_agent", "attribution_unverified"),
    ("discard", "pre_agent", "infrastructure_failure"),
    ("discard", "post_agent", "provider_failure"),
    ("no_record", None, "preflight_failure"),
    ("no_record", None, "provenance_capture_failure"),
]


def test_the_25_discard_threshold_on_a_methodology_valid_sequence() -> None:
    """26 individually valid, retryable discards with the real limits. Each unit takes two
    discards and then completes (3 attempts, never exhausted). Ten keys allow 20 discards before
    any cause repeats three times; from the 21st on every discard also meets condition 2, so each
    STOP is recorded and resumed by its own review. Condition 3 joins at exactly 25, and again
    at 26 after the owner's resume."""
    keys = VALID_KEYS + VALID_KEYS + VALID_KEYS[:6]  # 26 discards: 10 + 10 + 6
    expected_reasons = {
        21: (R_SAME,),
        22: (R_SAME,),
        23: (R_SAME,),
        24: (R_SAME,),
        25: (R_SAME, R_25),
        26: (R_SAME, R_25),
    }
    log = Log()
    stops = []
    for i, (kind, phase, cause) in enumerate(keys, start=1):
        if kind == "no_record":
            log.attempt("no_record", reason=cause, entered=False)
        else:
            log.attempt("discard", phase=phase, cause=cause)
        s = log.state()
        assert s.counts[P].discarded_attempts == i
        assert s.stops == expected_reasons.get(i, ())
        if i in expected_reasons:
            assert s.required_stop.unit is None  # global: the unit re-attempts automatically
            stop = log.stop([r.value for r in expected_reasons[i]], trigger=log.last)
            assert [x.seq for x in log.state().unresolved_stops] == [stop]
            log.review(stop, "resume")
            stops.append(stop)
        if i % 2 == 0:
            log.attempt("complete")
    s = log.state()
    assert len(stops) == 6 and len(set(stops)) == 6
    assert [x.reasons for x in s.stop_history] == list(expected_reasons.values())
    assert all(x.resolved_by == x.seq + 1 for x in s.stop_history)
    assert [r["stop_seq"] for r in s.reviews] == stops
    c = s.counts[P]
    assert (c.attempts, c.discarded_attempts, c.canonical) == (39, 26, 13)
    assert sorted(c.by_cause.values()) == [2, 2, 2, 2, 3, 3, 3, 3, 3, 3]
    assert s.discard_report(P)["discard_rate"] == 26 / 39


def test_rebuild_history_is_cumulative_across_resumes() -> None:
    log = Log()
    log.attempt("complete", reset=False)  # the first rebuild becomes necessary: no STOP
    assert log.state().stops == ()
    log.rebuilt()
    log.attempt("complete", reset=False)  # the second becomes necessary: STOP
    assert log.state().stops == (R_REBUILD,)
    stop = log.stop("second_rebuild", trigger=log.last)
    log.review(stop, "resume")
    assert log.state().next().action is Action.REBUILD_REQUIRED
    log.rebuilt()  # performing the reviewed rebuild is not a new qualifying event
    assert log.state().stops == () and log.state().rebuild_necessity_count == 2
    log.attempt("complete", reset=False)  # a third becomes necessary: a new STOP
    s = log.state()
    assert s.stops == (R_REBUILD,) and s.rebuild_necessity_count == 3
    assert [x.reasons for x in s.stop_history] == [(R_REBUILD,)]


# --- termination ---------------------------------------------------------------------------------


@pytest.mark.parametrize("after", ["reserve", "rebuilt", "signalled", "review"])
def test_nothing_that_implies_execution_follows_a_termination(after) -> None:
    log = Log()
    rid = log.attempt("complete")
    stop = log.stop("admission_or_budget")
    log.review(stop, "terminate")  # seq 6
    log.add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled",
            cost_usd="0.04")  # fmt: skip
    assert log.state().next().action is Action.CLOSE  # accounting is not execution
    if after == "reserve":
        log.reserve()
    elif after == "rebuilt":
        log.rebuilt()
    elif after == "signalled":
        log.stop("admission_or_budget")
    else:
        log.review(stop, "resume")
    refused(log, "after the owner terminated the campaign at event 6")


# --- close gating (A15.7, A15.11) ---------------------------------------------------------------


def _complete(log: Log, n: int) -> None:
    for _ in range(n):
        log.attempt("complete")


def test_the_reviewed_truncation_n3_247_missing_is_refused_without_owner_evidence(
    tmp_path,
) -> None:
    """The independent review's reproduction: 3 canonical units, next() is RESERVE, then a close.
    Refused by state reconstruction, so the population library refuses it too."""
    log = Log()
    _complete(log, 3)
    assert log.state().next().action is Action.RESERVE
    log.close()
    refused(log, "close of an incomplete schedule")
    log.events.pop()
    log.close(basis="owner_termination", termination=None)  # claiming a termination is not one
    refused(log, "close of an incomplete schedule")
    with pytest.raises(pop.PopulationError, match="not a valid history"):
        pop.build_population(
            manifest=log.raw(),
            runs=tmp_path,
            expected_campaign_commit=COMMIT,
            expected_model_id=MODEL,
            qualification_run_ids=frozenset(),
        )


def test_close_while_a_stop_is_unresolved_is_refused() -> None:
    log = Log()
    log.attempt("complete")
    log.stop("admission_or_budget")
    log.close(basis="owner_termination", termination=None)
    refused(log, "awaits its owner review")


@pytest.mark.parametrize("stop", ["signalled", "required"])
def test_a_complete_schedule_does_not_close_past_a_stop(stop) -> None:
    log = Log()
    _complete(log, 299)
    if stop == "signalled":
        log.attempt("complete")
        log.stop("freeze_or_provenance_mismatch")
        match = "awaits its owner review"
    else:
        log.attempt("complete", reset=False)  # cleanup failed: a rebuild becomes necessary
        log.rebuilt()  # the first: no STOP
        assert log.state().stops == ()
        log.close()
        assert log.state().closed is not None  # complete and unstopped: normal completion
        log.events.pop()  # the close
        log.events.pop()  # the verified rebuild: replaced by a failed one, a qualifying event
        log.add(EventKind.CLUSTER_REBUILT, result="failed", cluster_instance=None,
                trigger_reservation_id=None)  # fmt: skip
        match = "before the STOP event"
    assert log.state().unresolved(P) == [] and log.state().unresolved(D) == []
    log.close()
    refused(log, match)


def test_post_agent_no_records_never_reach_the_25(monkeypatch) -> None:
    """A15.1: never in the 25-discard count, however many there are."""
    monkeypatch.setattr(st, "SAME_CAUSE_LIMIT", 10**6)
    log = Log()
    for _ in range(3):
        trigger = post_agent_no_record(log)
        position = log.state().required_stop.unit[1]
        stop = log.stop("post_agent_unretryable", trigger=trigger, role="phase_a",
                        position=position)  # fmt: skip
        log.review(stop, "resume", "reattempt_same_unit")
        log.attempt("complete")
    for _ in range(24):
        log.attempt("discard")
        log.attempt("complete")
    s = log.state()
    assert (s.counts[P].discarded_attempts, s.counts[P].post_agent_no_record) == (24, 3)
    assert s.stops == () and s.counts[P].attempts == 54


def test_close_after_resume_with_work_left_is_refused() -> None:
    log = Log()
    log.attempt("complete")
    stop = log.stop("admission_or_budget")
    log.review(stop, "resume")  # never standing permission to close
    log.close()
    refused(log, "close of an incomplete schedule")


def test_close_with_a_pending_reattempt_authorization_is_refused() -> None:
    log = Log()
    stop = _unit_stop(log)
    log.review(stop, "resume", "reattempt_same_unit")
    log.close()
    refused(log, "reattempt_same_unit authorization is pending")


def test_a_unit_stop_without_its_disposition_never_closes() -> None:
    log = Log()
    stop = _unit_stop(log)
    log.review(stop, "terminate")  # no unit disposition: invalid, so the STOP stays active
    refused(log, "needs a unit disposition")
    log.events.pop()
    log.close(basis="owner_termination", termination=None)
    refused(log, "awaits its owner review")


def test_one_unresolved_unit_at_the_end_blocks_normal_close() -> None:
    log = Log()
    _complete(log, 249)
    log.attempt("discard")  # the last Phase-A unit: retryable, unresolved
    assert log.state().unresolved(P) == [249]
    log.close()
    refused(log, "close of an incomplete schedule")


def test_a_terminated_campaign_closes_with_its_units_missing() -> None:
    log = Log()
    _complete(log, 2)
    stop = _unit_stop_at(log, position=2)
    review = log.review(stop, "terminate", "leave_missing")
    log.close(basis="owner_termination", termination=review)
    s = log.state()
    assert s.next().action is Action.CLOSED and s.counts[P].canonical == 2
    assert s.terminally_missing_positions(P) == [2]
    assert s.unresolved(P) == list(range(3, 250)) and s.unresolved(D) == list(range(50))


def _unit_stop_at(log: Log, position: int) -> int:
    trigger = post_agent_no_record(log)
    return log.stop("post_agent_unretryable", trigger=trigger, role="phase_a", position=position)


def test_deadlock_closure_resume_leave_missing_then_normal_completion() -> None:
    """A15.11's deadlock, closed: a unit-specific STOP leaves PA[0] without a canonical record;
    the owner records resume + leave_missing; every other scheduled unit then completes; no STOP
    is unresolved and no re-attempt is pending; the campaign closes normally; PA[0] stays
    missing."""
    log = Log()
    trigger = post_agent_no_record(log)  # 1. the unit-specific STOP (seq 5)
    stop = log.stop("post_agent_unretryable", trigger=trigger, role="phase_a", position=0)
    review = log.review(stop, "resume", "leave_missing")  # 2.
    assert (stop, review) == (5, 6)
    assert log.state().unit_status(P, 0) is UnitStatus.TERMINALLY_MISSING  # 3.
    _complete(log, 249 + 50)  # 4. every other scheduled unit
    s = log.state()
    assert s.unresolved_stops == () and s.required_stops == []  # 5.
    assert s.authorized == {} and s.awaiting == set()  # 6.
    assert s.next().action is Action.CLOSE
    log.close()  # 7. normal completion
    s = log.state()
    assert s.closed["basis"] == "normal_completion" and s.closed["termination_review_seq"] is None
    assert s.closed["phase_a_terminally_missing"] == [0] and s.closed["phase_a_unresolved"] == []
    assert (s.counts[P].canonical, s.counts[D].canonical) == (249, 50)
    assert s.canonical_reservation(P, 0) is None  # 8. missing, never filled
    assert s.missing(P) == [0] and s.terminally_missing == {(P, 0): 6}


def test_normal_completion_needs_every_position_resolved_in_both_blocks() -> None:
    log = Log()
    _complete(log, 250)
    log.close()
    refused(log, "close of an incomplete schedule")


# --- the discard phase/cause taxonomy (record grammar) -------------------------------------------

VALID_PAIRS = {
    ("pre_agent", "pre_run_dirty"): True,
    ("pre_agent", "workload_generator_busy"): True,
    ("pre_agent", "no_steady_state"): True,
    ("pre_agent", "injection_failed"): True,
    ("pre_agent", "detection_unmeasurable"): True,
    ("pre_agent", "silent_non_injection"): True,
    ("pre_agent", "attribution_unverified"): True,
    ("pre_agent", "infrastructure_failure"): True,
    ("post_agent", "provider_failure"): True,
    ("post_agent", "infrastructure_failure"): False,
    ("post_agent", "operator_abort"): False,
    ("post_agent", "not_implemented"): False,
}  # (phase, cause) -> re-attempt eligible (§6.2); every other pair is refused
CAUSES = sorted({c for _, c in VALID_PAIRS})


def test_the_admitted_pairs_are_exactly_the_record_taxonomys() -> None:
    assert mf.PHASE_A_DISCARD_PAIRS == set(VALID_PAIRS)
    for (phase, cause), retry in VALID_PAIRS.items():
        assert mf.phase_a_discard_retryable(phase, cause) is retry


@pytest.mark.parametrize(
    ("phase", "cause"),
    sorted(
        (phase, cause)
        for phase in ("pre_agent", "post_agent")
        for cause in CAUSES
        if (phase, cause) not in VALID_PAIRS
    ),
)
def test_impossible_phase_cause_pairs_are_refused(phase, cause) -> None:
    log = Log()
    rid = log.reserve()
    log.admit(rid)
    log.start(rid)
    log.discard(rid, phase=phase, cause=cause, reset=True if phase == "post_agent" else None)
    refused(log, f"{phase}/{cause} is not a record discard reason")


@pytest.mark.parametrize(("phase", "cause"), sorted(VALID_PAIRS))
def test_every_admitted_pair_reconstructs_with_its_frozen_retry_rule(phase, cause) -> None:
    log = Log()
    rid = log.attempt("discard", phase=phase, cause=cause)
    s = log.state()
    retry = VALID_PAIRS[(phase, cause)]
    assert s.reservations[rid].disposition is (
        Disposition.RETRYABLE_DISCARD if retry else Disposition.STOP_DISCARD
    )
    assert s.stops == (() if retry else (R_UNRETRYABLE,))
    assert s.counts[P].discarded_attempts == 1


@pytest.mark.parametrize(
    ("phase", "reset", "match"),
    [
        ("pre_agent", True, "pre-agent discard runs no post-run reset"),
        ("pre_agent", False, "pre-agent discard runs no post-run reset"),
        ("post_agent", None, "post-agent discard is cleaned up first"),
    ],
)
def test_a_discards_reset_verdict_follows_its_phase(phase, reset, match) -> None:
    log = Log()
    cause = "infrastructure_failure"
    log.attempt("discard", phase=phase, cause=cause, reset=reset)
    refused(log, match)


# --- the no-record reason taxonomy ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "entered", "expected"),
    [
        ("preflight_failure", False, ("discard", None)),
        ("provenance_capture_failure", False, ("discard", None)),
        ("operator_abort", False, ("stop", (StopReason.NO_RECORD_OWNER_REVIEW,))),
        ("writer_failure", False, ("stop", (StopReason.NO_RECORD_OWNER_REVIEW,))),
        ("unknown", False, ("stop", (StopReason.NO_RECORD_OWNER_REVIEW,))),
        ("stub_abort", False, ("stop", (StopReason.STUB_ABORT,))),
        ("operator_abort", True, ("stop", (R_UNRETRYABLE,))),
        ("writer_failure", True, ("stop", (R_UNRETRYABLE,))),
        ("unknown", True, ("stop", (R_UNRETRYABLE,))),
        ("stub_abort", True, ("stop", (R_UNRETRYABLE, StopReason.STUB_ABORT))),
    ],
)
def test_the_no_record_reason_matrix(reason, entered, expected) -> None:
    log = Log()
    rid = log.attempt("no_record", reason=reason, entered=entered)
    s = log.state()
    kind, reasons = expected
    if kind == "discard":
        assert s.reservations[rid].disposition is Disposition.RETRYABLE_DISCARD
        assert (s.counts[P].discarded_attempts, s.stops) == (1, ())
        assert s.next().authorization is Authorization.AUTOMATIC
    else:
        assert s.reservations[rid].disposition is Disposition.STOP_NO_RECORD
        assert s.counts[P].discarded_attempts == 0 and s.stops == reasons
        assert s.counts[P].post_agent_no_record == (1 if entered else 0)
        assert s.required_stop.unit == (P, 0)


@pytest.mark.parametrize("reason", ["preflight_failure", "provenance_capture_failure"])
def test_a_pre_agent_r1_reason_is_refused_after_the_agent_stage(reason) -> None:
    """A post-agent no-record can never carry an R1 reason, so it can never become a retryable
    discard by choosing its reason."""
    log = Log()
    rid = log.reserve()
    log.admit(rid)
    log.start(rid)
    with pytest.raises(ManifestError, match="only before the agent stage"):
        log.no_record(rid, reason=reason, entered=True)


def test_a_do_nothing_attempt_has_no_agent_stage() -> None:
    log = Log()
    _complete(log, 250)
    log.attempt("no_record", reason="unknown", entered=True)
    refused(log, "a do-nothing attempt has no agent stage")


# --- the cluster-instance evidence seam (§7.1) ---------------------------------------------------


def test_the_initial_instance_is_retained_and_every_attempt_names_it() -> None:
    log = Log()
    rid = log.attempt("complete")
    s = log.state()
    assert s.opened["cluster_instance"] == INSTANCE == s.cluster_instance
    assert s.reservations[rid].cluster_instance == INSTANCE
    assert s.cluster_instances == [(0, INSTANCE)]


def test_a_silent_instance_change_is_refused() -> None:
    log = Log()
    log.attempt("complete")
    log.instance = "b" * 64  # observed without any recorded rebuild
    log.reserve()
    refused(log, "an instance changes only by a recorded verified rebuild")


def test_only_a_verified_rebuild_changes_the_instance_and_always_to_a_new_one() -> None:
    log = Log()
    log.attempt("complete", reset=False)
    log.rebuilt(instance=INSTANCE)  # "rebuilt" onto the same instance
    refused(log, "a rebuild is a new instance")
    log.events.pop()
    log.rebuilt(instance="c" * 64)  # seq 5
    s = log.state()
    assert s.cluster_instance == "c" * 64 and s.cluster_instances == [(0, INSTANCE), (5, "c" * 64)]
    rid = log.attempt("complete")
    assert log.state().reservations[rid].cluster_instance == "c" * 64
    log.instance = INSTANCE  # the old instance again, silently
    log.reserve()
    refused(log, "an instance changes only by a recorded verified rebuild")


@pytest.mark.parametrize(
    ("result", "instance"), [("verified", None), ("failed", "d" * 64), ("verified", "Not-Ok")]
)
def test_rebuild_instance_evidence_is_checked(result, instance) -> None:
    e = {
        "format": mf.MANIFEST_FORMAT,
        "format_version": 1,
        "seq": 3,
        "kind": "cluster_rebuilt",
        "at": "2027-01-01T00:00:00Z",
        "result": result,
        "cluster_instance": instance,
        "trigger_reservation_id": None,
    }
    with pytest.raises(ManifestError):
        mf.check_event(e, 3)


def test_a_failed_rebuild_keeps_the_instance_and_a_later_verified_one_replaces_it() -> None:
    log = Log()
    log.attempt("complete", reset=False)
    log.rebuilt(result="failed")  # seq 5: the same obligation, retried (A16.2)
    stop = log.stop(["quarantine_rebuild_failed"], trigger=5)
    log.review(stop, "resume")
    assert log.state().cluster_instance == INSTANCE
    log.rebuilt(instance="e" * 64)
    s = log.state()
    assert s.cluster_instance == "e" * 64 and s.rebuild_necessity_count == 1 and s.stops == ()
    assert s.rebuild_events == [(5, mf.RebuildResult.FAILED), (8, mf.RebuildResult.VERIFIED)]


def test_the_opening_event_needs_an_instance() -> None:
    log = Log()
    log.events[0] = {**log.events[0], "cluster_instance": None}
    with pytest.raises(ManifestError):
        mf.check_event(log.events[0], 0)


def test_do_nothing_positions_are_ordered_by_their_own_schedule() -> None:
    """A sanity anchor for the literals above: the do-nothing block has 50 positions."""
    assert len(DN) == 50 and DN[0].position == 0
