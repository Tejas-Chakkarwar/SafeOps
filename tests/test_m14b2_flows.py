"""M14B-2 end-to-end control-plane flows through the real `admit` and B1's state (0047 A3, A8,
A15-A18): resume means re-evaluate, termination after a freeze mismatch, the first-start window,
coexisting STOPs, rebuild integration, fresh-process reconstruction and population isolation.
Offline; fabricated evidence only."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from m14b2_fakes import NOW, AnchoredLog, World, stamp
from test_m14b1_population import Campaign, sha

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign.manifest import StopReason, parse_manifest
from safeops.experiment.campaign.schedule import Role
from safeops.experiment.campaign.state import Action, StateError, load

C5, C6 = StopReason.ADMISSION_OR_BUDGET, StopReason.FREEZE_OR_PROVENANCE_MISMATCH
NOQ = frozenset()
H = timedelta(hours=1)


def creds(at):
    return [
        {"name": n, "issued_at": stamp(at - timedelta(days=7)), "expires_at": stamp(at)}
        for n in ("harness", "reader", "executor")
    ]


class Flow:
    def __init__(self, tmp_path) -> None:
        self.w = World(tmp_path)
        self.log = AnchoredLog(self.w.anchor)

    def state(self):
        return self.log.state()

    def admit(self, *, hours_left=None, now=NOW, proofs=None, role=None, **override):
        ev = self.w.evidence(**override)
        if hours_left is not None:
            ev["cluster_credentials"] = creds(now + timedelta(hours=hours_left))
        rid = self.log.reserve(role=role)
        old = self.log.write(self.w.manifest)
        result = ad.admit(
            self.w.manifest,
            old,
            rid,
            campaign_dir=self.w.campaign,
            evidence=ev,
            capacity_proofs=(self.w.proof,) if proofs is None else proofs,
            now=now,
            qualification_run_ids=NOQ,
        )
        self.log.events = list(parse_manifest(result.raw))
        return rid, result.decision

    def latest_stop(self) -> int:
        return self.state().unresolved_stops[-1].seq


@pytest.fixture
def f(tmp_path) -> Flow:
    return Flow(tmp_path)


# --- A3 + STOP: refusal -> STOP required -> campaign_stopped -> owner review ------------------


def test_a_refusal_requires_and_records_its_stop_before_any_review(f) -> None:
    rid, d = f.admit(hours_left=1)
    refusal, stopped = f.log.events[-2], f.log.events[-1]
    assert refusal["kind"] == "admission_refused" and refusal["check"] == "c6-freeze-or-provenance"
    assert stopped["kind"] == "campaign_stopped" and stopped["trigger_seq"] == refusal["seq"]
    assert stopped["reasons"] == ["freeze_or_provenance_mismatch"] and stopped["role"] is None
    assert stopped["detail"] == d.detail()
    s = f.state()
    c = s.counts[Role.PHASE_A]
    assert (c.attempts, c.discarded_attempts, sum(c.by_cause.values())) == (0, 0, 0)
    assert s.phase_a_attempt_started is False and not s.canonical
    assert s.next().action is Action.STOPPED and s.next().position is None


def test_resume_then_fixed_credentials_are_admitted_afresh(f) -> None:
    f.admit(hours_left=1)  # credential failure: condition 6
    f.log.review(f.latest_stop(), "resume")
    rid, d = f.admit(hours_left=48)  # credentials fixed: a new reservation, a new evaluation
    assert d.accepted and f.state().reservations[rid].stage.value == "admission_accepted"
    assert f.state().counts[Role.PHASE_A].refused_reservations == 1


def test_resume_with_credentials_still_invalid_refuses_again_with_a_new_stop(f) -> None:
    f.admit(hours_left=1)
    first = f.latest_stop()
    f.log.review(first, "resume")
    rid, d = f.admit(hours_left=1)
    assert not d.accepted and d.reasons == (C6,)
    second = f.latest_stop()
    assert second > first and [x.seq for x in f.state().unresolved_stops] == [second]
    assert f.state().stops_by_seq[first].resolved_by is not None  # history kept


def test_a_freeze_mismatch_then_terminate_ends_the_campaign(f) -> None:
    freeze = f.w.campaign / "freeze.json"
    tampered = f.w.freeze_raw.replace(b"2.8.8", b"2.8.9")
    freeze.write_bytes(tampered)
    rid, d = f.admit()
    assert d.reasons == (C6,) and d.failures[0].check is ad.Check.FREEZE
    stop = f.latest_stop()
    f.log.review(stop, "terminate")
    s = f.state()
    assert s.terminated_by == f.log.last and s.next().action is Action.CLOSE
    with pytest.raises(ad.AdmissionError, match="terminated"):
        ad.evaluate_campaign_admission(
            s, rid, campaign_dir=f.w.campaign, evidence={}, capacity_proofs=(), now=NOW
        )
    f.log.reserve()
    with pytest.raises(StateError, match="after the owner terminated"):
        f.state()
    f.log.events.pop()
    f.log.close(basis="owner_termination", termination=f.log.last)
    assert f.state().closed is not None
    assert freeze.read_bytes() == tampered  # nothing rewrote the freeze file


# --- coexisting STOPs (A15.5, A16.3, A17.2) ---------------------------------------------------


def test_a_condition_5_refusal_stop_coexists_with_an_overrun_stop(f) -> None:
    rid = f.log.reserve()
    f.log.admit(rid)
    f.log.start(rid)
    f.log.complete(rid)
    f.log.accounted(rid, "unreconciled", "0.10")  # PARTIAL, not yet an overrun
    _, d = f.admit()  # refused: UNRECONCILED (condition 5)
    assert [x.check for x in d.failures] == [ad.Check.LEDGER] and d.reasons == (C5,)
    x = f.latest_stop()
    f.log.accounted(rid, "reconciled", "0.40")  # reconciliation proves the overrun: STOP Y
    s = f.state()
    assert s.required_stop.reasons == (C5,) and s.required_stop.trigger_seq == f.log.last
    y = f.log.stop("admission_or_budget", trigger=f.log.last)
    f.log.review(x, "resume")
    s = f.state()
    assert [z.seq for z in s.unresolved_stops] == [y] and s.next().action is Action.STOPPED
    f.log.reserve()
    with pytest.raises(StateError, match="awaits its owner review"):
        f.state()
    f.log.events.pop()
    f.log.review(y, "resume")
    _, d = f.admit()  # every requirement cleared: evaluated afresh
    assert d.accepted and d.ledger.spent == Decimal("0.40")


def test_termination_with_a_refusal_stop_and_another_stop_needs_both_reviews(f) -> None:
    rid = f.log.reserve()
    f.log.admit(rid)
    f.log.start(rid)
    f.log.no_record(rid, reason="unknown", entered=True)  # unit STOP (condition 7)
    unit_stop = f.log.stop("post_agent_unretryable", trigger=f.log.last, role="phase_a", position=0)
    f.log.review(unit_stop, "resume", "reattempt_same_unit")
    f.log.accounted(rid, "reconciled", "0.05")
    _, d = f.admit(hours_left=0)  # refused: expired credentials (condition 6)
    assert d.reasons == (C6,)
    refusal_stop = f.latest_stop()
    other = f.log.stop("admission_or_budget")  # an independent signalled STOP
    first_terminate = f.log.review(refusal_stop, "terminate")
    s = f.state()
    assert [z.seq for z in s.unresolved_stops] == [other] and s.next().action is Action.STOPPED
    f.log.close(basis="owner_termination", termination=f.log.last)
    with pytest.raises(StateError):
        f.state()
    f.log.events.pop()
    f.log.review(other, "resume")  # after termination disposition only terminate
    with pytest.raises(StateError, match="only be resolved with terminate"):
        f.state()
    f.log.events.pop()
    f.log.review(other, "terminate")
    f.log.close(basis="owner_termination", termination=first_terminate)
    assert f.state().closed is not None


# --- the first-start window and the 24-hour boundary (A8, A16.3) ------------------------------


def test_first_start_window_and_credential_boundary_regression(f) -> None:
    # 1. open; 2. a B2 refusal; 3. its STOP and review
    _, d = f.admit(hours_left=23)
    assert d.reasons == (C6,) and d.credential_rule is ad.CredentialRule.FIRST_PHASE_A
    f.log.review(f.latest_stop(), "resume")
    assert f.state().counts[Role.PHASE_A].attempts == 0  # refusal attempt count = 0
    # 4. a valid pre-attempt A8-style rebuild (credential refresh): retained, uncounted
    f.log.rebuilt()
    s = f.state()
    assert s.rebuild_necessity_count == 0 and len(s.uncounted_rebuilds) == 1
    # 5. a successful admission; 6. no attempt start
    rid, d = f.admit(hours_left=30)
    assert d.accepted and f.state().counts[Role.PHASE_A].attempts == 0
    assert f.state().phase_a_attempt_started is False
    f.log.abandon(rid)
    # 7. another Phase-A admission, still under the pre-first-attempt 24-hour rule
    _, d = f.admit(hours_left=20, now=NOW + 10 * H)
    assert not d.accepted and d.credential_rule is ad.CredentialRule.FIRST_PHASE_A
    f.log.review(f.latest_stop(), "resume")
    rid, d = f.admit(hours_left=24, now=NOW + 10 * H)  # exactly 24 hours: admitted
    assert d.accepted
    s = f.state()
    assert s.rebuild_necessity_count == 0 and s.phase_a_attempt_started is False
    # 8. the first attempt_started
    f.log.start(rid)
    s = f.state()
    assert s.phase_a_attempt_started and s.counts[Role.PHASE_A].attempts == 1
    # 9. its outcome makes a rebuild necessary: the first in-window necessity is #1
    f.log.complete(rid, reset=False)
    s = f.state()
    assert s.rebuild_necessity_count == 1 and s.necessities[0].number == 1
    assert s.obligation is not None and not s.stopped()
    f.log.accounted(rid, "reconciled", "0.05")
    with pytest.raises(ad.AdmissionError, match="rebuild obligation"):
        ad.evaluate_campaign_admission(
            s, rid, campaign_dir=f.w.campaign, evidence={}, capacity_proofs=(), now=NOW
        )
    f.log.rebuilt(trigger=rid)
    # after the first retained start: valid/unexpired only, no rolling 24 hours
    _, d = f.admit(hours_left=12, now=NOW + 11 * H)
    assert d.accepted and d.credential_rule is ad.CredentialRule.VALID_UNEXPIRED
    assert f.state().rebuild_necessity_count == 1


def test_credential_evidence_never_discharges_a_rebuild_obligation(f) -> None:
    rid = f.log.reserve()
    f.log.admit(rid)
    f.log.start(rid)
    f.log.complete(rid, reset=False)
    f.log.accounted(rid, "reconciled", "0.05")
    s = f.state()
    for hours in (1, 200):
        with pytest.raises(ad.AdmissionError, match="rebuild obligation"):
            ad.evaluate_campaign_admission(
                s,
                rid,
                campaign_dir=f.w.campaign,
                evidence=f.w.evidence(cluster_credentials=creds(NOW + hours * H)),
                capacity_proofs=(f.w.proof,),
                now=NOW,
            )
    assert f.state().obligation is not None  # only a retained verified rebuild discharges it


def test_a_failed_rebuild_review_state_blocks_admission(f) -> None:
    f.log.rebuilt(result="failed")  # A17.1: STOP + outstanding obligation
    s = f.state()
    with pytest.raises(ad.AdmissionError):
        ad.evaluate_campaign_admission(
            s, "x", campaign_dir=f.w.campaign, evidence={}, capacity_proofs=(), now=NOW
        )
    stop = f.log.stop("quarantine_rebuild_failed", trigger=1)
    f.log.review(stop, "resume")
    s = f.state()
    assert s.next().action is Action.REBUILD_REQUIRED
    f.log.rebuilt()
    _, d = f.admit()
    assert d.accepted


# --- fresh-process reconstruction of admission state ------------------------------------------

_PROBE = r"""
import json, sys
from datetime import datetime
from pathlib import Path
from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign.evidence import read_capacity_proofs
from safeops.experiment.campaign.state import load
manifest, campaign, evidence, now = sys.argv[1:5]
s = load(Path(manifest).read_bytes(), qualification_run_ids=frozenset())
rid = s.pending().reservation_id
d = ad.evaluate_campaign_admission(
    s, rid, campaign_dir=Path(campaign), evidence=json.loads(Path(evidence).read_text()),
    capacity_proofs=read_capacity_proofs(Path(campaign)), now=datetime.fromisoformat(now))
print(json.dumps({"accepted": d.accepted, "rule": d.credential_rule.value, "detail": d.detail(),
                  "spent": str(d.ledger.spent), "anchor": s.freeze_sha256,
                  "started": s.phase_a_attempt_started}, sort_keys=True))
"""


def _fresh(f: Flow, evidence: dict, now) -> dict:
    (f.w.campaign / "provider-capacity.json").write_bytes(f.w.proof)
    ev = f.w.campaign.parent / "evidence.json"
    ev.write_text(json.dumps(evidence))
    f.log.write(f.w.manifest)
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            _PROBE,
            str(f.w.manifest),
            str(f.w.campaign),
            str(ev),
            now.isoformat(),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)


def test_a_fresh_process_reconstructs_the_pre_first_attempt_credential_rule(f) -> None:
    rid, d = f.admit(hours_left=30)
    f.log.abandon(rid)  # an accepted admission, but no attempt_started
    f.log.reserve()
    ev = f.w.evidence(cluster_credentials=creds(NOW + 20 * H))
    got = _fresh(f, ev, NOW)
    assert got["started"] is False and got["rule"] == "valid_unexpired_and_24h"
    assert got["accepted"] is False and got["anchor"] == f.w.anchor


def test_a_fresh_process_reconstructs_the_post_start_rule_and_the_ledger(f) -> None:
    rid, d = f.admit()
    f.log.start(rid)
    f.log.complete(rid)
    f.log.accounted(rid, "reconciled", "0.21")
    f.log.reserve()
    ev = f.w.evidence(cluster_credentials=creds(NOW + 12 * H))
    got = _fresh(f, ev, NOW)
    assert got["started"] is True and got["rule"] == "valid_unexpired"
    assert got["accepted"] is True and got["spent"] == "0.21"
    in_process = ad.evaluate_campaign_admission(
        f.state(),
        f.state().pending().reservation_id,
        campaign_dir=f.w.campaign,
        evidence=ev,
        capacity_proofs=(f.w.proof,),
        now=NOW,
    )
    assert in_process.detail() == got["detail"]


# --- population isolation ---------------------------------------------------------------------


def test_b2_evidence_never_enters_the_population(tmp_path) -> None:
    w = World(tmp_path / "w")
    plain = Campaign(tmp_path / "plain")
    plain.canonical()
    plain.canonical()
    plain.log.terminate_and_close()
    c = Campaign(tmp_path / "anchored")
    c.log = AnchoredLog(w.anchor)
    first = c.canonical()
    c.log.accounted(c.log.state().order[-1], "reconciled", "0.05")
    rid = c.log.reserve()  # a refused admission and its STOP
    c.log.refuse(rid, check="c5-c6-both")
    stop = c.log.stop(["admission_or_budget", "freeze_or_provenance_mismatch"], trigger=c.log.last)
    c.log.review(stop, "resume")
    rid = c.log.reserve()  # an accepted then abandoned admission
    c.log.admit(rid)
    c.log.abandon(rid)
    second = c.canonical()
    c.log.accounted(c.log.state().order[-1], "reconciled", "0.30")  # an overrun STOP
    over = c.log.stop("admission_or_budget", trigger=c.log.last)
    c.log.review(over, "terminate")
    c.log.close(basis="owner_termination", termination=c.log.last)
    result = c.build()
    expected = [(r, sha((c.runs / f"{r}.json").read_bytes())) for r in (first, second)]
    assert list(result.entries) == expected
    refused_runs = {e["run_id"] for e in c.log.events if e["kind"] == "attempt_reserved"} - {
        first,
        second,
    }
    assert len(refused_runs) == 2
    assert not any(r.encode() in result.data for r in refused_runs)
    for token in (b"freeze", b"admission", b"capacity", b"ledger", b"reservation", b"0.25"):
        assert token not in result.data
    assert sorted(json.loads(result.data)) == ["records"]
    base = plain.build()
    assert len(base.entries) == len(result.entries) == 2
    assert result.missing_positions == base.missing_positions
    assert result.report["close_basis"] == base.report["close_basis"] == "owner_termination"


def test_population_refuses_an_open_final_campaign(tmp_path) -> None:
    c = Campaign(tmp_path / "anchored")
    c.log = AnchoredLog("f" * 64)
    c.canonical()
    with pytest.raises(Exception, match="not closed"):
        c.build()


def test_load_ignores_nothing_it_should_not(tmp_path) -> None:
    """A reload of an anchored manifest gives back the same anchor and decisions."""
    f = Flow(tmp_path)
    f.admit(hours_left=1)
    raw = f.w.manifest.read_bytes()
    s = load(raw, qualification_run_ids=NOQ)
    assert s.freeze_sha256 == f.w.anchor and s.unresolved_stops[0].reasons == (C6,)
    assert Path(f.w.campaign / "freeze.json").read_bytes() == f.w.freeze_raw
