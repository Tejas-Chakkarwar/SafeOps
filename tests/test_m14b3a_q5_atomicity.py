"""M14B-3a step 1: an admission refusal and the condition-5/6 STOP it requires are retained in one
atomic whole-manifest publication, as two ordered logical events (decision 0047 A19.5, A18.3,
A18.6). Offline: fabricated freeze and evidence under tmp_path; the failures are injected at the
manifest's own publication primitives (tempfile, write, fsync, os.replace, directory fsync)."""

from __future__ import annotations

import os
import tempfile
from datetime import timedelta

import pytest
from m14b1_fakes import Log
from m14b2_fakes import NOW, AnchoredLog, World, capacity_proof, stamp

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign.manifest import (
    EventKind,
    ManifestDurabilityUncertain,
    ManifestError,
    StopReason,
    parse_manifest,
)
from safeops.experiment.campaign.state import Action, load

NOQ = frozenset()
C5, C6 = StopReason.ADMISSION_OR_BUDGET, StopReason.FREEZE_OR_PROVENANCE_MISMATCH
SECRET = "sk-ant-api03-QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ"  # fabricated; never a real key


def creds(at):
    return [
        {"name": n, "issued_at": stamp(at - timedelta(days=7)), "expires_at": stamp(at)}
        for n in ("harness", "reader", "executor")
    ]


class Rig:
    def __init__(self, tmp_path) -> None:
        self.w = World(tmp_path)
        self.log = AnchoredLog(self.w.anchor)

    def reserve(self) -> tuple[str, bytes]:
        rid = self.log.reserve()
        return rid, self.log.write(self.w.manifest)

    def admit(self, rid, old, *, proofs=None, **override):
        return ad.admit(
            self.w.manifest,
            old,
            rid,
            campaign_dir=self.w.campaign,
            evidence=self.w.evidence(**override),
            capacity_proofs=(self.w.proof,) if proofs is None else proofs,
            now=NOW,
            qualification_run_ids=NOQ,
        )


@pytest.fixture
def r(tmp_path) -> Rig:
    return Rig(tmp_path)


# --- the three refusal classes: both events, in order, one publication ---------------------------


REFUSALS = {
    "c6": ({"cluster_credentials": creds(NOW + timedelta(hours=1))}, None, [C6]),
    "c5": ({}, (), [C5]),
    "c5-c6": ({"cluster_credentials": creds(NOW + timedelta(hours=1))}, (), [C5, C6]),
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_a_refusal_and_its_stop_are_published_once_in_order(r, monkeypatch, case) -> None:
    override, proofs, reasons = REFUSALS[case]
    rid, old = r.reserve()
    calls = []
    real = mf.publish
    monkeypatch.setattr(ad, "publish", lambda *a, **k: calls.append(a) or real(*a, **k))
    replaces = []
    real_replace = os.replace
    monkeypatch.setattr(mf.os, "replace", lambda a, b: replaces.append(b) or real_replace(a, b))
    result = r.admit(rid, old, proofs=proofs, **override)
    assert not result.decision.accepted
    assert len(calls) == 1 and len(replaces) == 1  # exactly one whole-manifest publication
    raw = r.w.manifest.read_bytes()
    assert raw == result.raw and raw.startswith(old)
    events = parse_manifest(raw)
    refusal, stop = events[-2], events[-1]
    assert len(events) == len(parse_manifest(old)) + 2
    assert refusal["kind"] == "admission_refused" and refusal["reservation_id"] == rid
    assert refusal["check"] == result.decision.refusal_code.value
    assert stop["kind"] == "campaign_stopped" and stop["seq"] == refusal["seq"] + 1
    assert stop["trigger_seq"] == refusal["seq"]
    assert stop["reasons"] == [x.value for x in reasons]
    assert stop["role"] is None and stop["position"] is None
    assert stop["detail"] == result.decision.detail()
    s = load(raw, qualification_run_ids=NOQ)
    assert s.required_stop is None and [x.seq for x in s.unresolved_stops] == [stop["seq"]]
    assert s.next().action is Action.STOPPED


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_the_refusal_code_and_condition_mapping_are_unchanged(r, case) -> None:
    override, proofs, reasons = REFUSALS[case]
    rid, old = r.reserve()
    d = ad.evaluate_campaign_admission(
        load(old, qualification_run_ids=NOQ),
        rid,
        campaign_dir=r.w.campaign,
        evidence=r.w.evidence(**override),
        capacity_proofs=(r.w.proof,) if proofs is None else proofs,
        now=NOW,
    )
    assert list(d.reasons) == reasons
    assert mf.REFUSAL_STOP_REASONS[d.refusal_code] == tuple(reasons)
    result = r.admit(rid, old, proofs=proofs, **override)
    refusal, stop = parse_manifest(result.raw)[-2:]
    assert refusal["check"] == d.refusal_code.value
    assert stop["reasons"] == [x.value for x in reasons]
    assert stop["detail"] == d.detail()


def test_an_accepted_admission_is_still_one_acceptance_event(r) -> None:
    rid, old = r.reserve()
    result = r.admit(rid, old)
    assert result.decision.accepted
    (last,) = parse_manifest(result.raw)[-1:]
    assert last["kind"] == "admission_accepted"
    assert len(parse_manifest(result.raw)) == len(parse_manifest(old)) + 1


# --- failure before or during publication: the old log, or both events; never refusal-only -------


def test_a_failure_before_publication_retains_neither(r, monkeypatch) -> None:
    rid, old = r.reserve()

    def boom(*a, **k):
        raise ad.AdmissionError("injected: deriving the STOP failed")

    monkeypatch.setattr(ad, "_required_stop_event", boom)
    with pytest.raises(ad.AdmissionError, match="injected"):
        r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    assert r.w.manifest.read_bytes() == old


def _fail(kind, monkeypatch):
    def raiser(*a, **k):
        raise OSError(f"injected {kind} failure")

    if kind == "mkstemp":
        monkeypatch.setattr(mf.tempfile, "mkstemp", raiser)
    elif kind == "fsync":
        monkeypatch.setattr(mf.os, "fsync", raiser)
    elif kind == "replace":
        monkeypatch.setattr(mf.os, "replace", raiser)
    elif kind == "fdopen":
        monkeypatch.setattr(mf.os, "fdopen", raiser)
    else:
        raise AssertionError(kind)


@pytest.mark.parametrize("kind", ["mkstemp", "fdopen", "fsync", "replace"])
def test_a_publication_failure_leaves_exactly_the_old_log(r, monkeypatch, kind) -> None:
    rid, old = r.reserve()
    _fail(kind, monkeypatch)
    with pytest.raises(OSError, match="injected"):
        r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    assert r.w.manifest.read_bytes() == old
    leftovers = [p.name for p in r.w.manifest.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_a_failed_directory_fsync_after_the_rename_has_both_or_neither(r, monkeypatch) -> None:
    rid, old = r.reserve()

    def no_dir_sync(directory):
        raise OSError("injected directory fsync failure")

    monkeypatch.setattr(mf, "_sync_directory", no_dir_sync)
    with pytest.raises(ManifestDurabilityUncertain):
        r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    raw = r.w.manifest.read_bytes()
    kinds = [e["kind"] for e in parse_manifest(raw)[len(parse_manifest(old)) :]]
    assert kinds == ["admission_refused", "campaign_stopped"]  # both, never the refusal alone


@pytest.mark.parametrize("nth", [1, 2, 3])
def test_failing_any_one_rename_never_retains_a_refusal_alone(r, monkeypatch, nth) -> None:
    """A two-publication admit would fail here on its second rename with the refusal already
    durable; the atomic admit has one rename, so failing the nth gives the old log or both."""
    rid, old = r.reserve()
    real = os.replace
    count = {"n": 0}

    def replace(a, b):
        count["n"] += 1
        if count["n"] == nth:
            raise OSError("injected rename failure")
        return real(a, b)

    monkeypatch.setattr(mf.os, "replace", replace)
    try:
        r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    except OSError:
        pass
    raw = r.w.manifest.read_bytes()
    added = [e["kind"] for e in parse_manifest(raw)[len(parse_manifest(old)) :]]
    assert added in ([], ["admission_refused", "campaign_stopped"])
    load(raw, qualification_run_ids=NOQ)  # whatever is on disk is a valid history


def test_a_refusal_only_log_is_never_produced_and_a_retry_after_failure_is_fresh(
    r, monkeypatch
) -> None:
    rid, old = r.reserve()
    _fail("replace", monkeypatch)
    with pytest.raises(OSError):
        r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    monkeypatch.undo()
    # The reservation is still fresh (stage reserved): the restart re-evaluates it afresh.
    s = load(r.w.manifest.read_bytes(), qualification_run_ids=NOQ)
    assert s.pending().reservation_id == rid and s.pending().stage.value == "reserved"
    result = r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    kinds = [e["kind"] for e in parse_manifest(result.raw)[-2:]]
    assert kinds == ["admission_refused", "campaign_stopped"]


def test_a_stale_old_never_publishes(r) -> None:
    rid, old = r.reserve()
    with pytest.raises(ManifestError):
        ad.admit(
            r.w.manifest,
            old + b"x",  # not the bytes on disk
            rid,
            campaign_dir=r.w.campaign,
            evidence=r.w.evidence(cluster_credentials=creds(NOW + timedelta(hours=1))),
            capacity_proofs=(r.w.proof,),
            now=NOW,
            qualification_run_ids=NOQ,
        )
    assert r.w.manifest.read_bytes() == old


# --- historical reconstruction and the non-admission STOP path are unchanged --------------------


def test_a_historical_two_publication_refusal_history_still_reconstructs(r) -> None:
    """A manifest a pre-A19.5 admit wrote (refusal, then its STOP, published separately) has
    exactly the same bytes as the atomic one: both reconstruct to the same state."""
    rid, old = r.reserve()
    result = r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    events = parse_manifest(result.raw)
    two_step = old + mf.serialize_event(events[-2])
    # The intermediate (refusal-only) bytes are themselves a valid log, with the STOP required:
    mid = load(two_step, qualification_run_ids=NOQ)
    assert mid.required_stop is not None and mid.next().action is Action.RECORD_STOP
    rebuilt = two_step + mf.serialize_event(events[-1])
    assert rebuilt == result.raw
    a = load(rebuilt, qualification_run_ids=NOQ)
    assert [x.seq for x in a.unresolved_stops] == [events[-1]["seq"]]


def test_record_required_stop_still_records_a_refusal_only_historical_log(r) -> None:
    """The recovery primitive is unchanged: a refusal-only log (as a historical two-publication
    crash could have left) still takes its STOP from record_required_stop with its decision."""
    rid, old = r.reserve()
    ev = r.w.evidence(cluster_credentials=creds(NOW + timedelta(hours=1)))
    decision = ad.evaluate_campaign_admission(
        load(old, qualification_run_ids=NOQ),
        rid,
        campaign_dir=r.w.campaign,
        evidence=ev,
        capacity_proofs=(r.w.proof,),
        now=NOW,
    )
    r.log.add(EventKind.ADMISSION_REFUSED, reservation_id=rid, check=decision.refusal_code.value)
    mid = r.log.write(r.w.manifest)
    raw = ad.record_required_stop(
        r.w.manifest, mid, at=stamp(NOW), qualification_run_ids=NOQ, decision=decision
    )
    stop = parse_manifest(raw)[-1]
    assert stop["kind"] == "campaign_stopped" and stop["detail"] == decision.detail()


def test_historical_b1_refusals_keep_no_stop_meaning() -> None:
    log = Log()
    rid = log.reserve()
    log.refuse(rid, "budget")
    s = log.state()
    assert s.required_stop is None and not s.stopped()


def test_a_non_admission_stop_is_still_recorded_by_its_own_publication(r) -> None:
    """An overrun STOP (A18.4): record_required_stop appends exactly one event, as before."""
    rid = r.log.attempt("complete")
    r.log.accounted(rid, cost="0.30")
    old = r.log.write(r.w.manifest)
    raw = ad.record_required_stop(r.w.manifest, old, at=stamp(NOW), qualification_run_ids=NOQ)
    added = parse_manifest(raw)[len(parse_manifest(old)) :]
    assert [e["kind"] for e in added] == ["campaign_stopped"]
    assert added[0]["reasons"] == ["admission_or_budget"]


# --- retained-detail secrecy is unchanged on the atomic path ------------------------------------


def test_the_atomic_refusal_never_retains_supplied_secret_material(r) -> None:
    rid, old = r.reserve()
    ev_source = {"commit": SECRET, "tree_clean": SECRET}
    result = r.admit(
        rid,
        old,
        proofs=(capacity_proof(identity="anthropic-console-api-key-name:other"), SECRET.encode()),
        source=ev_source,
        provider={"name": "anthropic", "identity": SECRET},
        cluster_credentials=creds(NOW + timedelta(hours=1)),
    )
    raw = r.w.manifest.read_bytes()
    assert not result.decision.accepted
    assert SECRET.encode() not in raw and b"sk-ant" not in raw
    assert str(r.w.campaign).encode() not in raw  # no host path


def test_the_tempfile_lives_beside_the_manifest_and_is_removed(r, monkeypatch) -> None:
    rid, old = r.reserve()
    made = []
    real = tempfile.mkstemp

    def mkstemp(*a, **k):
        fd, name = real(*a, **k)
        made.append(name)
        return fd, name

    monkeypatch.setattr(mf.tempfile, "mkstemp", mkstemp)
    r.admit(rid, old, cluster_credentials=creds(NOW + timedelta(hours=1)))
    assert len(made) == 1 and not os.path.exists(made[0])
