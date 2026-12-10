"""M14B-2: the two narrow A18.7 extensions of the M14B-1 evidence core, through B1's own state.

- `campaign_opened.freeze_sha256` (A18.2): optional, validated, and the marker of a final-campaign
  manifest; a historical manifest without it reconstructs exactly as before.
- Persistent condition-5/6 STOP requirements from the new M14B-2 refusal codes (A18.3, A18.6) and
  from the first retained proof of a cost overrun (A18.4), never from a historical refusal.

Offline; fabricated manifests only. Every frozen value is written as a literal."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from m14b1_fakes import Log
from m14b2_fakes import AnchoredLog

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign.manifest import EventKind, ManifestError, StopReason
from safeops.experiment.campaign.schedule import Role
from safeops.experiment.campaign.state import Action, StateError

P, D = Role.PHASE_A, Role.DO_NOTHING
C5, C6 = StopReason.ADMISSION_OR_BUDGET, StopReason.FREEZE_OR_PROVENANCE_MISMATCH


def refused(log, match: str) -> None:
    with pytest.raises(StateError, match=match):
        log.state()


# --- the anchor field -------------------------------------------------------------------------


def test_the_anchor_is_optional_and_marks_a_final_campaign_manifest() -> None:
    assert Log().state().anchored is False and Log().state().freeze_sha256 is None
    s = AnchoredLog("ab" * 32).state()
    assert s.anchored is True and s.freeze_sha256 == "ab" * 32


@pytest.mark.parametrize(
    "bad", ["", "F" * 64, "f" * 63, "f" * 65, 5, None, ["f" * 64], "sha256:" + "f" * 64]
)
def test_a_malformed_anchor_is_refused(bad) -> None:
    e = AnchoredLog().events[0]
    e = {**e, "freeze_sha256": bad}
    with pytest.raises(ManifestError):
        mf.check_event(e, 0)


def test_the_anchor_belongs_to_campaign_opened_only() -> None:
    log = AnchoredLog()
    rid = log.reserve()
    e = {**log.events[1], "freeze_sha256": "f" * 64}
    assert e["reservation_id"] == rid
    with pytest.raises(ManifestError, match="exactly the fields"):
        mf.check_event(e, 1)


def test_an_anchored_manifest_round_trips_canonically() -> None:
    log = AnchoredLog("0" * 64)
    log.attempt("complete")
    raw = log.raw()
    assert mf.parse_manifest(raw) == tuple(log.events)
    assert b'"freeze_sha256":"' + b"0" * 64 + b'"' in raw.split(b"\n")[0]


# --- refusal codes: STOP required in a final-campaign manifest only (A18.6, A18.7) ------------


@pytest.mark.parametrize(
    ("code", "reasons"),
    [
        ("c5-admission-or-budget", (C5,)),
        ("c6-freeze-or-provenance", (C6,)),
        ("c5-c6-both", (C5, C6)),
    ],
)
def test_a_b2_refusal_requires_its_stop_and_is_not_an_attempt(code, reasons) -> None:
    log = AnchoredLog()
    rid = log.reserve()
    log.refuse(rid, check=code)
    s = log.state()
    assert s.next().action is Action.RECORD_STOP
    req = s.required_stop
    assert (req.reasons, req.trigger_seq, req.unit) == (reasons, 2, None)
    # A3: no attempt, no discard, no same-cause count, the unit stays the next position
    c = s.counts[P]
    assert (c.attempts, c.discarded_attempts, c.refused_reservations) == (0, 0, 1)
    assert not c.by_cause and not s.canonical and s.next_position(P).position == 0
    assert s.phase_a_attempt_started is False and s.rebuild_necessity_count == 0


def test_refusal_then_stop_then_review_then_resume() -> None:
    log = AnchoredLog()
    rid = log.reserve()
    log.refuse(rid, check="c6-freeze-or-provenance")
    log.review(2)  # before the STOP is retained: refused
    refused(log, "before the STOP event 2 requires is recorded")
    log.events.pop()
    stop = log.stop("freeze_or_provenance_mismatch", trigger=2, detail="credential expired")
    s = log.state()
    assert s.next().action is Action.STOPPED and s.next().stop_seq == stop == 3
    log.reserve()  # no reservation while the STOP awaits its review
    refused(log, "awaits its owner review")
    log.events.pop()
    log.review(stop, "resume")
    s = log.state()
    assert s.next().action is Action.RESERVE and s.next().position.position == 0
    assert s.next().attempt_number == 1  # the refused reservation consumed nothing


def test_the_stop_must_state_exactly_the_refusals_reasons_trigger_and_no_unit() -> None:
    for kw in (
        {"reasons": "admission_or_budget", "trigger": 2},  # wrong condition
        {"reasons": ["freeze_or_provenance_mismatch"], "trigger": None},  # untriggered
        {"reasons": "freeze_or_provenance_mismatch", "trigger": 1},  # wrong trigger
        {
            "reasons": "freeze_or_provenance_mismatch",
            "trigger": 2,
            "role": "phase_a",
            "position": 0,
        },
    ):
        log = AnchoredLog()
        rid = log.reserve()
        log.refuse(rid, check="c6-freeze-or-provenance")
        reasons = kw.pop("reasons")
        log.stop(reasons, **kw)
        refused(log, "requires")


def test_a_final_campaign_refusal_must_carry_a_b2_code() -> None:
    for check in ("budget", "credentials", "c5", "c7-other"):
        log = AnchoredLog()
        log.refuse(log.reserve(), check=check)
        refused(log, "must carry an M14B-2 refusal code")


def test_a_do_nothing_refusal_is_condition_6_only() -> None:
    log = AnchoredLog()
    for _ in range(250):
        log.attempt("complete")
    for code, ok in (("c6-freeze-or-provenance", True), ("c5-admission-or-budget", False)):
        trial = AnchoredLog()
        trial.events = list(log.events)
        trial.n = log.n
        rid = trial.reserve(role=D)
        trial.refuse(rid, check=code)
        if ok:
            s = trial.state()
            assert s.required_stop.reasons == (C6,) and s.counts[D].attempts == 0
        else:
            refused(trial, "do-nothing admission has no §12 budget gate")
    trial = AnchoredLog()
    trial.events = list(log.events)
    trial.n = log.n
    trial.refuse(trial.reserve(role=D), check="c5-c6-both")
    refused(trial, "do-nothing admission has no §12 budget gate")


# --- historical compatibility (A18.7) ---------------------------------------------------------


@pytest.mark.parametrize(
    "check", ["budget", "credentials", "c5-admission-or-budget", "c6-freeze-or-provenance"]
)
def test_a_historical_refusal_never_acquires_a_stop(check) -> None:
    """Without the anchor, any refusal code (even a B2 one) keeps its pre-A18 meaning."""
    log = Log()
    rid = log.reserve()
    log.refuse(rid, check=check)
    s = log.state()
    assert s.required_stops == [] and not s.stopped() and s.next().action is Action.RESERVE
    log.attempt("complete")  # and execution continues exactly as before A18
    assert log.state().counts[P].canonical == 1


def test_historical_and_final_histories_side_by_side() -> None:
    old, new = Log(), AnchoredLog()
    for log in (old, new):
        log.attempt("complete")
        log.refuse(log.reserve(), check="c5-admission-or-budget")
    so, sn = old.state(), new.state()
    assert so.next().action is Action.RESERVE and not so.stopped()
    assert sn.next().action is Action.RECORD_STOP and sn.required_stop.reasons == (C5,)
    assert so.counts[P] == sn.counts[P]  # identical accounting either way (A3)


def test_a_historical_overrun_never_acquires_a_stop() -> None:
    log = Log()
    rid = log.attempt("complete")
    log.add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled", cost_usd="9")
    s = log.state()
    assert not s.stopped() and s.reservations[rid].overrun_seq is None


def test_every_committed_b1_fake_history_is_unanchored() -> None:
    assert "freeze_sha256" not in Log().events[0]


# --- the cost overrun (A18.4) -----------------------------------------------------------------


def test_exactly_25_cents_is_no_overrun() -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    log.accounted(rid, "reconciled", "0.25")
    s = log.state()
    assert not s.stopped() and s.reservations[rid].overrun_seq is None


@pytest.mark.parametrize("cost", ["0.250000000001", "0.26", "1", "50.00"])
def test_cost_above_25_cents_requires_one_condition_5_stop_at_once(cost) -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    log.accounted(rid, "reconciled", cost)
    s = log.state()
    req = s.required_stop
    assert (req.reasons, req.trigger_seq, req.unit) == ((C5,), log.last, None)
    assert s.reservations[rid].overrun_seq == log.last
    assert s.next().action is Action.RECORD_STOP  # not deferred to the next admission


def test_a_partial_amount_above_25_cents_is_enough() -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    log.accounted(rid, "unreconciled", "0.30")
    s = log.state()
    assert s.required_stop.reasons == (C5,) and s.required_stop.trigger_seq == log.last


def test_a_partial_amount_at_or_below_25_cents_proves_nothing_yet() -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    log.accounted(rid, "unreconciled", "0.25")
    assert not log.state().stopped()
    log.accounted(rid, "reconciled", "0.31")  # the reconciliation is the first proof
    s = log.state()
    assert s.required_stop.trigger_seq == log.last and s.reservations[rid].overrun_seq == log.last


def test_one_overrun_stop_per_attempt_even_as_reconciliation_rises() -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    log.accounted(rid, "unreconciled", "0.30")
    first = log.last
    stop = log.stop("admission_or_budget", trigger=first)
    log.accounted(rid, "reconciled", "0.90")  # higher, same attempt: no second STOP
    s = log.state()
    assert s.required_stops == [] and s.reservations[rid].overrun_seq == first
    assert [x.seq for x in s.unresolved_stops] == [stop]
    log.review(stop, "resume")
    s = log.state()
    assert s.reservations[rid].cost_usd == "0.90"  # the review alters no cost history
    assert s.next().action is Action.RESERVE


def test_an_overrun_after_termination_is_retained_without_a_stop() -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    log.accounted(rid, "unreconciled", "0.10")
    stop = log.stop("admission_or_budget")
    log.review(stop, "terminate")
    log.accounted(rid, "reconciled", "0.40")  # truthful cost evidence, after termination
    s = log.state()
    assert s.required_stops == [] and s.reservations[rid].overrun_seq == log.last
    assert s.reservations[rid].cost_usd == "0.40" and s.next().action is Action.CLOSE
    log.close(basis="owner_termination", termination=stop + 1)
    assert log.state().closed is not None


def test_an_overrun_stop_coexists_with_another_stop() -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    other = log.stop("freeze_or_provenance_mismatch")  # an independent signalled STOP
    log.accounted(rid, "reconciled", "0.50")
    s = log.state()
    assert [x.seq for x in s.unresolved_stops] == [other] and s.required_stop.reasons == (C5,)
    overrun = log.stop("admission_or_budget", trigger=log.last)
    log.review(other, "resume")
    s = log.state()
    assert [x.seq for x in s.unresolved_stops] == [overrun]  # resolving one resolves no other
    assert s.next().action is Action.STOPPED and s.next().stop_seq == overrun


def test_cost_evidence_while_a_reservation_is_pending_is_refused_in_a_final_campaign() -> None:
    log = AnchoredLog()
    rid = log.attempt("complete")
    log.reserve()
    log.accounted(rid, "reconciled", "0.10")
    refused(log, "cost evidence while reservation")
    old = Log()  # the historical rule is unchanged
    rid = old.attempt("complete")
    old.reserve()
    old.add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled", cost_usd="1")
    assert old.state().pending() is not None


def test_do_nothing_attempts_have_no_accounting_and_so_no_overrun() -> None:
    log = AnchoredLog()
    for _ in range(250):
        log.attempt("complete")
    rid = log.reserve(role=D)
    log.admit(rid)
    log.start(rid)
    log.complete(rid)
    log.accounted(rid, "reconciled", "1.00")
    refused(log, "a do-nothing attempt has no provider accounting")


# --- reconstruction in a fresh process --------------------------------------------------------

_PROBE = r"""
import json, sys
from safeops.experiment.campaign.state import load
from safeops.experiment.campaign.schedule import Role
s = load(open(sys.argv[1], "rb").read(), qualification_run_ids=frozenset())
print(json.dumps({
    "anchor": s.freeze_sha256,
    "anchored": s.anchored,
    "phase_a_attempt_started": s.phase_a_attempt_started,
    "attempts": s.counts[Role.PHASE_A].attempts,
    "refused": s.counts[Role.PHASE_A].refused_reservations,
    "required": [[r.value for r in x.reasons] for x in s.required_stops],
    "unresolved": [x.seq for x in s.unresolved_stops],
    "resolved": [[x.seq, x.disposition and x.disposition.value] for x in s.stop_history],
    "terminated_by": s.terminated_by,
    "overruns": sorted(r.overrun_seq for r in s.reservations.values() if r.overrun_seq),
    "next": s.next().action.value,
}, sort_keys=True))
"""


def _fresh(raw: bytes, tmp_path: Path) -> dict:
    path = tmp_path / "m.jsonl"
    path.write_bytes(raw)
    out = subprocess.run(
        [sys.executable, "-c", _PROBE, str(path)], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)


def test_fresh_process_reconstruction_of_b2_state(tmp_path) -> None:
    log = AnchoredLog("ab" * 32)
    rid = log.reserve()
    log.refuse(rid, check="c5-c6-both")  # seq 2
    got = _fresh(log.raw(), tmp_path)
    assert got["required"] == [["admission_or_budget", "freeze_or_provenance_mismatch"]]
    assert (got["anchor"], got["anchored"], got["next"]) == ("ab" * 32, True, "record_stop")
    assert (got["attempts"], got["refused"], got["phase_a_attempt_started"]) == (0, 1, False)
    stop = log.stop(["admission_or_budget", "freeze_or_provenance_mismatch"], trigger=2)
    log.review(stop, "resume")
    rid = log.reserve()
    log.admit(rid)
    got = _fresh(log.raw(), tmp_path)  # an admission, no attempt start yet
    assert (got["attempts"], got["phase_a_attempt_started"]) == (0, False)
    log.start(rid)
    log.complete(rid)
    log.accounted(rid, "reconciled", "0.30")
    got = _fresh(log.raw(), tmp_path)
    assert (got["attempts"], got["phase_a_attempt_started"]) == (1, True)
    assert got["overruns"] == [log.last] and got["required"] == [["admission_or_budget"]]
    overrun = log.stop("admission_or_budget", trigger=log.last)
    log.review(overrun, "terminate")
    got = _fresh(log.raw(), tmp_path)
    assert got["terminated_by"] == log.last and got["next"] == "close"
    assert got["resolved"] == [[3, "resume"], [overrun, "terminate"]]
