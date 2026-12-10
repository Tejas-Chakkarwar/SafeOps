"""M14B-1: campaign state reconstruction, the retry/canonical rules and the stop conditions
(decision 0047 §6, §7, §13; amendment A3, A4; clarification A15). Fabricated logs only; offline.
STOP identity, owner review, unit dispositions and close gating are in test_m14b1_owner_review."""

from __future__ import annotations

import pytest

from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.manifest import EventKind, StopReason
from safeops.experiment.campaign.schedule import Role, do_nothing_positions, phase_a_positions
from safeops.experiment.campaign.state import Action, Disposition, StateError, UnitStatus
from tests.m14b1_fakes import Log, run_id

P = Role.PHASE_A
D = Role.DO_NOTHING
FIRST = phase_a_positions()[0]


COMMON = ("format", "format_version", "seq", "kind", "at")


def account(log: Log, rid: str, accounting: str, cost) -> None:
    log.add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting=accounting, cost_usd=cost)


def refused(log: Log, match: str | None = None) -> None:
    with pytest.raises(StateError, match=match):
        log.state()


def complete_phase_a(log: Log) -> None:
    for _ in range(250):
        log.attempt("complete")


# --- lifecycle and the A3 boundary -------------------------------------------------------------


def test_a_fresh_campaign_reserves_position_zero_attempt_one() -> None:
    n = Log().state().next()
    assert n.action is Action.RESERVE and n.position == FIRST and n.attempt_number == 1


def test_reserved_admitted_started_is_the_only_way_to_an_attempt() -> None:
    log = Log()
    rid = log.reserve()
    s = log.state()
    assert s.counts[P].attempts == 0 and s.started[(P, 0)] == 0
    log.admit(rid)
    assert log.state().counts[P].attempts == 0
    log.start(rid)
    assert log.state().counts[P].attempts == 1


@pytest.mark.parametrize("end", ["refuse", "abandon_reserved", "abandon_admitted"])
def test_a_reservation_that_never_started_is_audit_evidence_not_an_attempt(end) -> None:
    """A3/O2: neither the attempt limit, the same-cause count, the 25-discard threshold nor
    either side of the discard rate sees it."""
    log = Log()
    for _ in range(5):
        rid = log.reserve()
        if end == "refuse":
            log.refuse(rid)
        else:
            if end == "abandon_admitted":
                log.admit(rid)
            log.abandon(rid)
    s = log.state()
    c = s.counts[P]
    assert (c.attempts, c.discarded_attempts, sum(c.by_cause.values())) == (0, 0, 0)
    assert s.started[(P, 0)] == 0 and s.stops == ()
    report = s.discard_report(P)
    assert report["attempts"] == 0 and report["discarded_attempts"] == 0
    assert report["discard_rate"] is None
    if end == "refuse":
        assert report["refused_reservations_not_attempts"] == 5
    else:
        assert report["abandoned_reservations_not_attempts"] == 5
    assert len(s.reservations) == 5  # every reservation retained
    n = s.next()
    assert n.action is Action.RESERVE and n.position == FIRST and n.attempt_number == 1


def test_refused_reservations_never_inflate_the_discard_rate() -> None:
    log = Log()
    log.attempt("discard")  # 1 discarded attempt of 1
    for _ in range(4):
        log.refuse(log.reserve())
    log.attempt("complete")
    r = log.state().discard_report(P)
    assert (r["attempts"], r["discarded_attempts"], r["discard_rate"]) == (2, 1, 0.5)


def test_an_admitted_pre_agent_no_record_is_a_discarded_attempt() -> None:
    """A4/O3: it consumes an attempt, counts as discarded, toward the same cause and toward
    the 25-attempt threshold, and allows only the same unit again."""
    log = Log()
    log.attempt("no_record", reason="preflight_failure", entered=False)
    s = log.state()
    c = s.counts[P]
    assert (c.attempts, c.discarded_attempts) == (1, 1)
    assert c.by_cause[("no_record", "preflight_failure")] == 1
    assert s.discard_report(P)["discard_rate"] == 1.0
    assert s.unit_status(P, 0) is UnitStatus.REATTEMPT_ALLOWED
    n = s.next()
    assert n.position == FIRST and n.attempt_number == 2


@pytest.mark.parametrize("reason", ["provenance_capture_failure", "preflight_failure"])
def test_both_r1_reasons_are_retryable(reason) -> None:
    log = Log()
    log.attempt("no_record", reason=reason, entered=False)
    assert log.state().reservations[log.events[1]["reservation_id"]].disposition is (
        Disposition.RETRYABLE_DISCARD
    )


# --- canonical results -------------------------------------------------------------------------


def test_the_first_completed_record_is_canonical_and_the_schedule_advances() -> None:
    log = Log()
    log.attempt("discard")
    rid = log.attempt("complete")
    s = log.state()
    assert s.canonical_reservation(P, 0).reservation_id == rid
    assert s.unit_status(P, 0) is UnitStatus.COMPLETE
    assert s.next().position == phase_a_positions()[1]


@pytest.mark.parametrize(
    "agent_outcome",
    [
        "invalid_output",
        "no_action",
        "model_refusal",
        "step_limit",
        "response_budget",
        "refused_by_envelope",
        "rejected_invalid_action",
    ],
)
def test_agent_outcomes_are_never_discards(agent_outcome) -> None:
    """An agent-side outcome can't be written as a discard cause: only a completed record."""
    log = Log()
    rid = log.reserve()
    log.admit(rid)
    log.start(rid)
    for phase in ("pre_agent", "post_agent"):
        log.discard(rid, phase=phase, cause=agent_outcome)
        refused(log, "agent outcome is a completed result")
        log.events.pop()
    log.complete(rid)
    s = log.state()
    assert s.unit_status(P, 0) is UnitStatus.COMPLETE and s.counts[P].discarded_attempts == 0


def test_no_reattempt_after_a_canonical_result() -> None:
    log = Log()
    log.attempt("complete")
    log.reserve(position=0, unit=FIRST.unit, attempt=2)
    refused(log, "next unresolved position")


def test_a_completed_record_with_a_failed_reset_stays_canonical() -> None:
    log = Log()
    rid = log.attempt("complete", reset=False)
    s = log.state()
    assert s.canonical_reservation(P, 0).reservation_id == rid
    assert s.next().action is Action.REBUILD_REQUIRED
    log.reserve()
    refused(log, "before the required rebuild")
    log.events.pop()
    log.rebuilt(trigger=rid)
    s = log.state()
    assert s.canonical_reservation(P, 0).reservation_id == rid  # unchanged by the rebuild
    assert s.next().action is Action.RESERVE and s.next().position == phase_a_positions()[1]


# --- retries -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phase", "cause"),
    [
        ("pre_agent", "pre_run_dirty"),
        ("pre_agent", "no_steady_state"),
        ("pre_agent", "attribution_unverified"),
        ("pre_agent", "infrastructure_failure"),
        ("post_agent", "provider_failure"),
    ],
)
def test_retryable_discards_allow_only_the_same_unit(phase, cause) -> None:
    log = Log()
    log.attempt("discard", phase=phase, cause=cause)
    s = log.state()
    assert s.unit_status(P, 0) is UnitStatus.REATTEMPT_ALLOWED
    if cause == "pre_run_dirty":  # its rebuild comes first (A16.2), then the same re-attempt
        assert s.next().action is Action.REBUILD_REQUIRED
        log.rebuilt()
        s = log.state()
    n = s.next()
    assert (n.action, n.position, n.attempt_number) == (Action.RESERVE, FIRST, 2)


def test_a_reattempt_with_another_seed_or_unit_is_refused() -> None:
    other_seed = (FIRST.fault_id, 99, FIRST.trial_index)
    other_trial = (FIRST.fault_id, FIRST.fault_seed, 4)
    other = phase_a_positions()[1]
    for unit, position in ((other_seed, 0), (other_trial, 0), (other.unit, 1), (other.unit, 0)):
        log = Log()
        log.attempt("discard")
        log.reserve(unit=unit, position=position, attempt=2)
        refused(log, "next unresolved position")


def test_attempt_numbers_must_follow_started_attempts() -> None:
    log = Log()
    log.attempt("discard")
    log.reserve(attempt=1)
    refused(log, "attempt_number 1, expected 2")


def test_at_most_three_attempts_then_stop() -> None:
    log = Log()
    log.attempt("discard", cause="no_steady_state")
    log.attempt("discard", cause="injection_failed")
    assert log.state().stops == ()
    log.attempt("no_record")
    s = log.state()
    assert s.stops == (StopReason.ATTEMPTS_EXHAUSTED,)
    assert s.unit_status(P, 0) is UnitStatus.OWNER_REVIEW and (P, 0) in s.exhausted
    assert s.next().action is Action.RECORD_STOP
    log.reserve(attempt=3)
    refused(log, "before the STOP event 12 requires is recorded")


def test_the_third_attempt_in_flight_is_not_yet_exhausted() -> None:
    log = Log()
    log.attempt("discard", cause="no_steady_state")
    log.attempt("discard", cause="injection_failed")
    rid = log.reserve()
    log.admit(rid)
    log.start(rid)
    assert log.state().stops == ()
    log.complete(rid)
    assert log.state().stops == () and log.state().unit_status(P, 0) is UnitStatus.COMPLETE


# --- stop conditions ---------------------------------------------------------------------------


def test_the_same_cause_three_times_across_units_stops() -> None:
    log = Log()
    for _ in range(2):
        log.attempt("discard", cause="no_steady_state")
        log.attempt("complete")
    assert log.state().stops == ()
    log.attempt("discard", cause="no_steady_state")
    assert log.state().stops == (StopReason.SAME_CAUSE_REPEATED,)


def test_same_cause_is_keyed_by_phase_and_cause() -> None:
    log = Log()
    log.attempt("discard", phase="pre_agent", cause="infrastructure_failure")
    log.attempt("complete")
    log.attempt("discard", phase="pre_agent", cause="infrastructure_failure")
    log.attempt("complete")
    log.attempt("discard", phase="post_agent", cause="provider_failure")
    log.attempt("complete")
    log.attempt("no_record", reason="preflight_failure")
    assert log.state().stops == ()


def test_one_cause_in_two_phases_is_two_keys() -> None:
    log = Log()
    for _ in range(2):
        log.attempt("discard", phase="pre_agent", cause="infrastructure_failure")
        log.attempt("complete")
    log.attempt("discard", phase="post_agent", cause="infrastructure_failure")
    assert log.state().stops == (StopReason.POST_AGENT_UNRETRYABLE,)  # not condition 2


def test_do_nothing_discards_never_reach_the_phase_a_threshold(monkeypatch) -> None:
    monkeypatch.setattr(st, "SAME_CAUSE_LIMIT", 10**6)
    log = Log()
    for i in range(250):
        if i < 24:
            log.attempt("discard")
        log.attempt("complete")
    log.attempt("discard", phase="observation", cause="infrastructure_failure")
    s = log.state()
    assert s.counts[P].discarded_attempts == 24 and s.counts[D].discarded_attempts == 1
    assert s.stops == ()


def test_the_discard_threshold_counts_exactly_25(monkeypatch) -> None:
    """Condition 3 alone (the same-cause limit raised so only the 25 can fire)."""
    monkeypatch.setattr(st, "SAME_CAUSE_LIMIT", 10**6)
    log = Log()
    for _ in range(24):
        log.attempt("discard")
        log.attempt("complete")
    assert log.state().stops == ()
    assert log.state().counts[P].discarded_attempts == 24
    log.attempt("no_record", reason="preflight_failure")  # an R1 no-record counts (A4)
    s = log.state()
    assert s.counts[P].discarded_attempts == 25
    assert s.stops == (StopReason.DISCARD_THRESHOLD,)


def test_refusals_never_reach_the_discard_threshold(monkeypatch) -> None:
    monkeypatch.setattr(st, "SAME_CAUSE_LIMIT", 10**6)
    log = Log()
    for _ in range(24):
        log.attempt("discard")
        log.refuse(log.reserve())
        log.abandon(log.reserve())
        log.attempt("complete")
    s = log.state()
    assert s.stops == () and s.counts[P].discarded_attempts == 24


@pytest.mark.parametrize(
    ("phase", "cause"),
    [
        ("post_agent", "infrastructure_failure"),
        ("post_agent", "operator_abort"),
        ("post_agent", "not_implemented"),
    ],
)
def test_post_agent_discards_other_than_provider_failure_stop(phase, cause) -> None:
    log = Log()
    rid = log.attempt("discard", phase=phase, cause=cause)
    s = log.state()
    assert s.reservations[rid].disposition is Disposition.STOP_DISCARD
    assert s.stops == (StopReason.POST_AGENT_UNRETRYABLE,)
    assert s.unit_status(P, 0) is UnitStatus.OWNER_REVIEW
    assert s.counts[P].discarded_attempts == 1  # a discarded record is a discarded attempt


@pytest.mark.parametrize("reason", ["operator_abort", "unknown", "writer_failure"])
def test_a_post_agent_no_record_stops_for_owner_review(reason) -> None:
    log = Log()
    log.attempt("no_record", reason=reason, entered=True)
    s = log.state()
    assert s.stops == (StopReason.POST_AGENT_UNRETRYABLE,)
    assert s.counts[P].discarded_attempts == 0 and s.counts[P].owner_review_no_record == 1
    assert s.counts[P].post_agent_no_record == 1 and s.counts[P].attempts == 1
    assert s.required_stop.unit == (P, 0)  # unit-specific (A15.11)


def test_a_post_agent_stub_abort_is_condition_7_and_the_immediate_stop() -> None:
    log = Log()
    log.attempt("no_record", reason="stub_abort", entered=True)
    s = log.state()
    assert s.stops == (StopReason.POST_AGENT_UNRETRYABLE, StopReason.STUB_ABORT)
    assert (s.counts[P].discarded_attempts, s.counts[P].post_agent_no_record) == (0, 1)


@pytest.mark.parametrize(
    ("reason", "stop"),
    [
        ("operator_abort", StopReason.NO_RECORD_OWNER_REVIEW),
        ("writer_failure", StopReason.NO_RECORD_OWNER_REVIEW),
        ("unknown", StopReason.NO_RECORD_OWNER_REVIEW),
        ("stub_abort", StopReason.STUB_ABORT),
    ],
)
def test_non_r1_pre_agent_no_records_stop(reason, stop) -> None:
    log = Log()
    log.attempt("no_record", reason=reason, entered=False)
    s = log.state()
    assert s.stops == (stop,)
    assert s.counts[P].discarded_attempts == 0 and s.counts[P].attempts == 1


def test_one_rebuild_is_allowed_and_the_second_stops() -> None:
    log = Log()
    log.attempt("complete", reset=False)
    assert log.state().stops == ()
    log.rebuilt()
    assert log.state().stops == ()
    log.attempt("complete", reset=False)  # a second rebuild becomes necessary
    assert log.state().stops == (StopReason.SECOND_REBUILD,)


def test_an_unrequested_rebuild_counts_too() -> None:
    log = Log()
    log.attempt("complete")  # the first Phase-A attempt opens condition 4's window
    log.rebuilt()  # e.g. a credential refresh through cluster-up (amendment A8)
    log.attempt("complete", reset=False)
    assert log.state().stops == (StopReason.SECOND_REBUILD,)


def test_an_unrequested_second_rebuild_stops_after_it() -> None:
    log = Log()
    log.attempt("complete")  # seq 1-4: the first Phase-A attempt opens condition 4's window
    log.rebuilt()
    assert log.state().stops == ()
    log.rebuilt()
    s = log.state()
    assert s.stops == (StopReason.SECOND_REBUILD,) and s.required_stop.trigger_seq == 6


def test_a_failed_rebuild_is_an_immediate_stop() -> None:
    log = Log()
    log.attempt("complete", reset=False)  # necessity 1
    log.rebuilt(result="failed")  # the same obligation, not a second necessity (A16.2)
    s = log.state()
    assert s.stops == (StopReason.QUARANTINE_REBUILD_FAILED,)
    assert s.rebuild_required and s.cluster_instance == "a" * 64  # still the old instance
    assert s.rebuild_necessity_count == 1


@pytest.mark.parametrize("reason", ["admission_or_budget", "freeze_or_provenance_mismatch"])
def test_signalled_stops_stop_the_campaign(reason) -> None:
    log = Log()
    log.attempt("complete")
    rid = log.reserve()
    log.refuse(rid, check="budget")
    stop = log.stop(reason)
    s = log.state()
    assert s.stops == (StopReason(reason),) and s.next().action is Action.STOPPED
    assert s.next().stop_seq == stop == 7 and s.unresolved_stops[0].unit is None
    assert s.counts[P].attempts == 1  # the refusal is still not an attempt
    log.reserve()
    refused(log, "awaits its owner review")


@pytest.mark.parametrize(
    "reason",
    [
        "attempts_exhausted",
        "same_cause_repeated",
        "discard_threshold",
        "second_rebuild",
        "post_agent_unretryable",
        "stub_abort",
    ],
)
def test_a_recorded_derived_stop_must_be_supported_by_the_log(reason) -> None:
    log = Log()
    log.attempt("complete")
    log.stop(reason)
    refused(log, "does not support")


def test_a_persisted_supported_stop_reconstructs() -> None:
    log = Log()
    log.attempt("discard", phase="post_agent", cause="infrastructure_failure")
    log.stop("post_agent_unretryable", trigger=4, role="phase_a", position=0)
    s = log.state()
    assert s.stops == (StopReason.POST_AGENT_UNRETRYABLE,)
    assert [x.seq for x in s.unresolved_stops] == [5]


# --- do-nothing --------------------------------------------------------------------------------


def test_do_nothing_waits_for_phase_a_and_follows_its_own_schedule() -> None:
    log = Log()
    log.attempt("complete")
    log.reserve(role=D)
    refused(log, "before Phase A is complete")
    log = Log()
    complete_phase_a(log)
    n = log.state().next()
    assert n.action is Action.RESERVE and n.position == do_nothing_positions()[0]
    log.attempt("complete")
    s = log.state()
    assert s.counts[D].canonical == 1 and s.counts[P].canonical == 250


def test_do_nothing_counters_stay_separate() -> None:
    log = Log()
    complete_phase_a(log)
    for _ in range(2):
        log.attempt("discard", phase="observation", cause="infrastructure_failure")
        log.attempt("complete")
    s = log.state()
    assert s.counts[P].discarded_attempts == 0 and s.counts[D].discarded_attempts == 2
    assert s.stops == ()
    log.attempt("discard", phase="observation", cause="infrastructure_failure")
    assert log.state().stops == (StopReason.DO_NOTHING_SAME_CAUSE_REPEATED,)


def test_do_nothing_attempts_are_capped_at_three() -> None:
    log = Log()
    complete_phase_a(log)
    for cause in ("a", "b", "c"):
        log.attempt("discard", phase="observation", cause=cause)
    assert log.state().stops == (StopReason.DO_NOTHING_ATTEMPTS_EXHAUSTED,)


def test_do_nothing_records_never_live_under_runs_and_have_no_accounting() -> None:
    log = Log()
    complete_phase_a(log)
    rid = log.attempt("complete")
    log.events[-1]["record_path"] = f"runs/{log._run(rid)}.json"
    refused(log, "never lives under runs/")
    log.events[-1]["record_path"] = f"do-nothing/{log._run(rid)}.json"
    log.add(
        EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="unreconciled", cost_usd=None
    )
    refused(log, "no provider accounting")


# --- reconstruction fails closed ---------------------------------------------------------------


def test_the_first_event_must_open_the_campaign_with_the_frozen_schedules() -> None:
    log = Log()
    log.events[0]["phase_a_schedule_sha256"] = "0" * 64
    refused(log, "frozen schedule")
    log = Log()
    log.events = log.events[1:]
    with pytest.raises(StateError):
        st.reconstruct((), qualification_run_ids=frozenset())


def test_qualification_run_ids_must_be_explicit() -> None:
    with pytest.raises(StateError, match="explicit"):
        st.reconstruct(tuple(Log().events), qualification_run_ids=set())


@pytest.mark.parametrize(
    ("corrupt", "match"),
    [
        ("second_open", "second campaign_opened"),
        ("duplicate_reservation", "is reused"),
        ("duplicate_start", "in stage started"),
        ("duplicate_run_id", "run id .* is reused"),
        ("unknown_reservation", "unknown reservation"),
        ("outcome_before_start", "in stage admission_accepted"),
        ("start_before_admission", "in stage reserved"),
        ("admit_after_refusal", "in stage admission_refused"),
        ("two_pending", "another is unresolved"),
        ("wrong_commit", "differs from campaign_opened"),
        ("wrong_model", "differs from campaign_opened"),
        ("qualification_run_id", "is a qualification run"),
        ("wrong_record_path", "must be runs/"),
        ("accounting_before_outcome", "before the attempt's outcome"),
        ("accounting_after_final", "already final"),
        ("rebuild_while_pending", "a rebuild while an attempt or reservation"),
        ("unknown_trigger", "unknown trigger"),
    ],
)
def test_contradictory_histories_are_refused(corrupt, match) -> None:
    log = Log(qualification={run_id(777)})
    if corrupt == "second_open":
        log.events.append({**log.events[0], "seq": 1})
    elif corrupt == "duplicate_reservation":
        rid = log.reserve()
        log.refuse(rid)
        fields = {k: v for k, v in log.events[1].items() if k not in COMMON}
        log.add(EventKind.ATTEMPT_RESERVED, **fields)
    elif corrupt == "duplicate_start":
        rid = log.reserve()
        log.admit(rid)
        log.start(rid)
        log.start(rid)
    elif corrupt == "duplicate_run_id":
        rid = log.reserve(run=run_id(5))
        log.refuse(rid)
        log.reserve(run=run_id(5))
    elif corrupt == "unknown_reservation":
        log.start("00000000-0000-4000-8000-0000000000ff")
    elif corrupt == "outcome_before_start":
        rid = log.reserve()
        log.admit(rid)
        log.complete(rid)
    elif corrupt == "start_before_admission":
        log.start(log.reserve())
    elif corrupt == "admit_after_refusal":
        rid = log.reserve()
        log.refuse(rid)
        log.admit(rid)
    elif corrupt == "two_pending":
        log.reserve()
        log.reserve()
    elif corrupt in ("wrong_commit", "wrong_model"):
        log.reserve()
        log.events[-1]["campaign_commit" if corrupt == "wrong_commit" else "model_id"] = (
            "2" * 40 if corrupt == "wrong_commit" else "claude-other"
        )
    elif corrupt == "qualification_run_id":
        log.reserve(run=run_id(777))
    elif corrupt == "wrong_record_path":
        rid = log.attempt("complete")
        log.events[-1]["record_path"] = "runs/other.json"
    elif corrupt == "accounting_before_outcome":
        rid = log.reserve()
        log.admit(rid)
        log.start(rid)
        account(log, rid, "unreconciled", None)
    elif corrupt == "accounting_after_final":
        rid = log.attempt("complete")
        for _ in range(2):
            account(log, rid, "reconciled", "0.04")
    elif corrupt == "rebuild_while_pending":
        log.reserve()
        log.rebuilt()
    elif corrupt == "unknown_trigger":
        log.rebuilt(trigger="00000000-0000-4000-8000-0000000000ff")
    refused(log, match)


def test_accounting_progresses_from_unreconciled_to_final() -> None:
    log = Log()
    rid = log.attempt("complete")
    account(log, rid, "unreconciled", "0.01")
    account(log, rid, "reconciled", "0.0448730")
    r = log.state().reservations[rid]
    assert (r.accounting.value, r.cost_usd) == ("reconciled", "0.0448730")


# --- crash and restart -------------------------------------------------------------------------


def test_crash_after_reservation_before_admission() -> None:
    log = Log()
    rid = log.reserve()
    n = log.state().next()
    assert n.action is Action.RESOLVE_PENDING and n.reservation_id == rid
    log.abandon(rid)
    s = log.state()
    assert s.counts[P].attempts == 0 and s.next().attempt_number == 1


def test_crash_after_admission_before_start() -> None:
    log = Log()
    rid = log.reserve()
    log.admit(rid)
    assert log.state().next().action is Action.RESOLVE_PENDING
    log.abandon(rid)
    assert log.state().started[(P, 0)] == 0


def test_crash_after_start_with_no_later_record() -> None:
    log = Log()
    rid = log.reserve()
    log.admit(rid)
    log.start(rid)
    s = log.state()
    n = s.next()
    assert (n.action, n.reservation_id, n.run_id) == (Action.RESOLVE_PENDING, rid, log._run(rid))
    assert s.unit_status(P, 0) is UnitStatus.IN_FLIGHT
    log.close()
    refused(log, "unresolved")
    log.events.pop()
    log.abandon(rid)  # a started attempt can't be un-started
    refused(log, "stage started")


def test_a_record_found_after_a_crash_is_recorded_as_recovered_canonical() -> None:
    log = Log()
    rid = log.reserve()
    log.admit(rid)
    log.start(rid)
    log.complete(rid, recovered=True)
    s = log.state()
    assert s.canonical_reservation(P, 0).reservation_id == rid
    assert s.reservations[rid].outcome["recovered"] is True


def test_a_persisted_stop_terminate_and_close_reconstruct() -> None:
    log = Log()
    log.attempt("complete")
    log.terminate_and_close()
    s = log.state()
    assert s.closed is not None and s.next().action is Action.CLOSED
    assert s.missing(P) == list(range(1, 250)) and s.counts[P].canonical == 1
    assert s.unresolved(P) == list(range(1, 250)) and s.terminally_missing_positions(P) == []
    assert s.closed["basis"] == "owner_termination" and s.closed["termination_review_seq"] == 6


# --- close -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "override",
    [
        {"phase_a_canonical": 2},
        {"phase_a_unresolved": list(range(2, 250))},
        {"phase_a_terminally_missing": [1]},
        {"do_nothing_canonical": 1},
        {"do_nothing_unresolved": []},
        {"do_nothing_terminally_missing": [0]},
        {"basis": "normal_completion"},
        {"termination_review_seq": None},
        {"termination_review_seq": 5},
    ],
)
def test_a_close_that_contradicts_the_log_is_refused(override) -> None:
    log = Log()
    log.attempt("complete")
    stop = log.stop("admission_or_budget")
    review = log.review(stop, "terminate")
    log.close(**{"basis": "owner_termination", "termination": review, **override})
    refused(log, "the log shows")


def test_nothing_follows_close() -> None:
    for after in ("reserve", "rebuilt", "stop", "close"):
        log = Log()
        log.terminate_and_close()
        if after == "stop":
            log.stop("admission_or_budget")
        elif after == "close":
            log.close(basis="owner_termination", termination=2)
        else:
            getattr(log, after)()
        refused(log, "after campaign_closed")


def test_a_full_campaign_closes_with_nothing_missing() -> None:
    log = Log()
    complete_phase_a(log)
    for _ in range(50):
        log.attempt("complete")
    assert log.state().next().action is Action.CLOSE
    log.close()
    s = log.state()
    assert s.missing(P) == [] and s.missing(D) == [] and s.counts[P].canonical == 250
