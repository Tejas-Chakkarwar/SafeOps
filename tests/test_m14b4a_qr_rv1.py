"""M14B-4a, QR-RV1: `safeops campaign reconcile --manifest qualification` never leaves
reconciliation evidence without its `attempt_accounted` event.

The owner's ruling (M14B-4, QR-RV1), word for word: "Owner ruling for M14B-4 (QR-RV1): apply the
RV-F1 behaviour to `campaign reconcile --manifest qualification`. Before retaining evidence, B1's
fold must accept the `accounted` event; otherwise refuse with exit 12 and write nothing. Retrying
the same reconciliation completes it from the stored evidence without stamping a new
`recorded_at`. Input that differs from stored evidence is refused with exit 14, and corrupted or
unverifiable stored evidence with exit 16; both write nothing. The change is limited to the
qualification reconcile path in `reconciliation.py` and `commands.reconcile`. This owner ruling
does not amend Decision 0047."

Its clarification, word for word: "A stored evidence file whose input differs from the operator's
input is refused with exit 14. A corrupted or unverifiable stored evidence file is refused with
exit 16. Both write nothing."

The fold the `attempt_accounted` event is appended to is the qualification manifest's own fold
(`qualification.load`, B3a's state over B1's manifest primitives): the qualification is never
modelled in the campaign manifest's state (A19.1). The first tests are the focused review's QR-RV1
reproduction (probe R8) and its crash-then-retry case through the real CLI. Offline, fabricated
evidence only; crash rows QR-C1..QR-C13 (87-qr-rv1-crash-matrix.md in the B4a evidence).

QRR-F1 (owner ruling, M14B-4a-1, after the independent review's probe P4): the qualification
reconciliation is also refused (12, nothing written) while another qualification attempt is
pending, matching the campaign fold's pending-reservation rule (QR-C7 updated, QR-C8..QR-C13)."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path

import pytest
from m14b2_fakes import NOW, capacity_proof
from m14b3a_fakes import offline_reader, surface
from m14b3b2b1_fakes import ProdWorld, ident, invoke
from test_m14b3a_journal_identity import _unreconciled_qualification
from test_m14b3a_journal_identity import rec as qrec
from test_m14b3a_qualification_flow import SUCCESS, Flow

from safeops.experiment.campaign import oplock
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.manifest import Accounting, ReviewDisposition
from tests.m11b4c_fakes import bad_request
from tests.test_m14b3b2b2_reconcile_after_close import snapshot

OK, REFUSED, OPERATOR, INTEGRITY = 0, 12, 14, 16


class Kill(BaseException):
    """A process kill (not an Exception: nothing classifies or catches it)."""


def _kill(*_a, **_k):
    raise Kill("killed after the qualification reconciliation evidence was retained")


@pytest.fixture
def world(tmp_path, monkeypatch) -> ProdWorld:
    return ProdWorld(tmp_path, monkeypatch)


def data(world: ProdWorld) -> dict:
    """Every file and directory under the disposable repository's data/ (the qualification
    manifest, its records and reconciliation evidence, the campaign directory)."""
    return snapshot(world.repo / "data")


def reconcile_cli(aid: str, **change):
    args = ["campaign", "reconcile", "--manifest", "qualification", "--attempt", aid]
    args += ["--source-category", change.get("source_category", "usage_record")]
    args += ["--reference", change.get("reference", "console-1")]
    amount = change.get("amount", "0.05")
    args += ["--unresolved"] if amount is None else ["--amount-usd", amount]
    return invoke(*args)


def evidence(loaded: q.Loaded, aid: str) -> Path:
    return loaded.qdir / q.RECONCILIATIONS_DIR / f"{aid}.json"


def accounted(loaded: q.Loaded, aid: str) -> list[dict]:
    raw = (loaded.qdir / q.MANIFEST_NAME).read_bytes()
    return [e for e in q.parse(raw) if e["kind"] == "attempt_accounted" and e["attempt_id"] == aid]


def crash_after_evidence(world: ProdWorld, monkeypatch, **change) -> tuple[q.Loaded, str, bytes]:
    """QR-C4: the evidence is retained, then the process dies before the accounting event."""
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    with monkeypatch.context() as m:
        m.setattr(q, "record_accounting", _kill)
        with pytest.raises(Kill):
            reconcile_cli(aid, **change)
    fresh = q.read(loaded.qdir)
    assert fresh.state.attempts[aid].accounting is Accounting.UNRECONCILED
    assert evidence(loaded, aid).is_file()
    problems = q.reconciliation_problems(fresh)
    assert f"reconciliation_event_missing:{aid}" in problems  # the orphan QR-RV1 names
    return fresh, aid, evidence(loaded, aid).read_bytes()


# --- the focused review's reproduction (probe R8), as a regression -----------------------------


def test_r8_a_crash_then_a_retry_with_a_fresh_recorded_at_completes_from_the_stored_evidence(
    tmp_path, monkeypatch
) -> None:
    qw, loaded, aid = _unreconciled_qualification(tmp_path)
    first = qrec(aid)
    with monkeypatch.context() as m:
        m.setattr(q, "record_accounting", _kill)
        with pytest.raises(Kill):
            rc.reconcile_qualification(loaded, first)
    fresh = q.read(loaded.qdir)
    assert fresh.state.attempts[aid].accounting is Accounting.UNRECONCILED
    stored = evidence(loaded, aid).read_bytes()
    # the CLI stamps a new recorded_at on every call (commands.reconcile: recorded_at=_now())
    retry = dataclasses.replace(first, recorded_at="2027-01-11T09:05:00Z")
    done = rc.reconcile_qualification(fresh, retry)
    assert done.state.attempts[aid].accounting is Accounting.RECONCILED
    last = q.parse(done.raw)[-1]
    assert (last["kind"], last["accounting"], last["cost_usd"]) == (
        "attempt_accounted",
        "reconciled",
        "0.03",
    )
    assert last["at"] == first.recorded_at  # the stored evidence's own time, never a new stamp
    assert evidence(loaded, aid).read_bytes() == stored  # never rewritten
    assert q.reconciliation_problems(done) == ()


# --- QR-C4 through the real CLI: crash, then retry ---------------------------------------------


@pytest.mark.parametrize("amount", ["0.05", None], ids=["reconciled", "unresolved"])
def test_a_cli_retry_after_a_crash_completes_the_event_from_the_stored_evidence(
    world, monkeypatch, amount
) -> None:
    fresh, aid, stored = crash_after_evidence(world, monkeypatch, amount=amount)
    doc = json.loads(stored)
    r = reconcile_cli(aid, amount=amount)  # a new recorded_at is stamped; it is not used
    assert r.exit_code == OK, r.output
    after = q.read(fresh.qdir)
    assert evidence(fresh, aid).read_bytes() == stored
    events = accounted(fresh, aid)
    assert len(events) == 2  # the unreconciled one, then exactly one more
    want = "reconciled" if amount else "unresolved"
    assert (events[-1]["accounting"], events[-1]["cost_usd"]) == (want, amount)
    assert events[-1]["at"] == doc["recorded_at"]
    assert q.reconciliation_problems(after) == ()
    if amount is None:
        assert after.state.closed is None  # UNRESOLVED never authorizes opening
        assert invoke("campaign", "open").exit_code == REFUSED
    else:
        assert after.state.closed["basis"] == "succeeded"
        opened = invoke("campaign", "open")  # require_qualification_success now passes
        assert opened.exit_code == OK, opened.output


def test_a_completed_retry_is_not_repeated(world, monkeypatch) -> None:
    fresh, aid, _stored = crash_after_evidence(world, monkeypatch)
    assert reconcile_cli(aid).exit_code == OK
    before = data(world)
    r = reconcile_cli(aid)
    assert r.exit_code == REFUSED, r.output
    assert data(world) == before


@pytest.mark.parametrize(
    "change",
    [
        {"amount": "0.06"},
        {"amount": "0.050"},  # compared as typed (N-EXACT)
        {"amount": None},
        {"reference": "console-2"},
        {"source_category": "billing_record"},
    ],
    ids=["amount", "amount-as-typed", "unresolved", "reference", "source_category"],
)
def test_a_retry_whose_input_differs_from_the_stored_evidence_is_refused_14(
    world, monkeypatch, change
) -> None:
    fresh, aid, stored = crash_after_evidence(world, monkeypatch)
    before = data(world)
    r = reconcile_cli(aid, **change)
    assert r.exit_code == OPERATOR, r.output
    assert "differs" in r.output
    assert data(world) == before
    assert evidence(fresh, aid).read_bytes() == stored
    assert reconcile_cli(aid).exit_code == OK  # the matching input still completes it


def _rewrite(path: Path, raw: bytes) -> None:
    os.chmod(path, 0o644)
    path.write_bytes(raw)


def _canonical(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode()


CORRUPTIONS = {
    "garbage": lambda p: _rewrite(p, b"\x00not json"),
    "truncated": lambda p: _rewrite(p, p.read_bytes()[:20]),
    "empty": lambda p: _rewrite(p, b""),
    "non-canonical": lambda p: _rewrite(
        p, json.dumps(json.loads(p.read_bytes()), indent=2).encode()
    ),
    "another-attempt": lambda p: _rewrite(
        p,
        _canonical(
            {**json.loads(p.read_bytes()), "attempt_id": "00000000-0000-4000-8000-000000000001"}
        ),
    ),
    "phase-a-role": lambda p: _rewrite(
        p, _canonical({**json.loads(p.read_bytes()), "role": "phase_a"})
    ),
    "bad-field": lambda p: _rewrite(
        p, _canonical({**json.loads(p.read_bytes()), "source_category": "guess"})
    ),
    "extra-field": lambda p: _rewrite(p, _canonical({**json.loads(p.read_bytes()), "note": "x"})),
}


@pytest.mark.parametrize("kind", sorted(CORRUPTIONS))
def test_corrupted_or_unverifiable_stored_evidence_is_refused_16(world, monkeypatch, kind) -> None:
    fresh, aid, _stored = crash_after_evidence(world, monkeypatch)
    CORRUPTIONS[kind](evidence(fresh, aid))
    before = data(world)
    r = reconcile_cli(aid)
    assert r.exit_code == INTEGRITY, r.output
    assert data(world) == before


def test_stored_evidence_replaced_by_a_symlink_is_refused_16(world, monkeypatch) -> None:
    fresh, aid, stored = crash_after_evidence(world, monkeypatch)
    p = evidence(fresh, aid)
    target = world.tmp / "elsewhere.json"
    target.write_bytes(stored)
    p.unlink()
    p.symlink_to(target)
    before = data(world)
    r = reconcile_cli(aid)
    assert r.exit_code == INTEGRITY, r.output
    assert data(world) == before


def test_reconcile_qualification_reports_mismatch_and_unverifiable_as_distinct_classes(
    tmp_path, monkeypatch
) -> None:
    """B3a's function directly: neither class is a ReconciliationError (which would be 12)."""
    qw, loaded, aid = _unreconciled_qualification(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(q, "record_accounting", _kill)
        with pytest.raises(Kill):
            rc.reconcile_qualification(loaded, qrec(aid))
    fresh = q.read(loaded.qdir)
    with pytest.raises(rc.RetainedReconciliationMismatch):
        rc.reconcile_qualification(fresh, qrec(aid, amount="0.04"))
    _rewrite(evidence(fresh, aid), b"{}")
    with pytest.raises(rc.RetainedReconciliationUnverifiable):
        rc.reconcile_qualification(fresh, qrec(aid))
    assert q.read(loaded.qdir).raw == fresh.raw


# --- the fold check precedes the evidence (QR-C2 and the exit-12 path) -------------------------


def _refusing_fold(monkeypatch, loaded: q.Loaded, calls: list) -> None:
    """The qualification fold refuses exactly the extension of the log on disk (any append),
    accepting the log itself: a fold refusal of the accounting event."""
    real = q.load
    base = (loaded.qdir / q.MANIFEST_NAME).read_bytes()

    def fold(raw: bytes):
        if raw != base and raw.startswith(base):
            calls.append("fold-refused")
            raise q.QualificationError("event 99: synthetic refusal of the accounting event")
        return real(raw)

    monkeypatch.setattr(q, "load", fold)


@pytest.mark.parametrize("amount", ["0.05", None], ids=["reconciled", "unresolved"])
def test_a_fold_refusal_refuses_12_before_any_evidence_is_retained(
    world, monkeypatch, amount
) -> None:
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    calls: list = []
    _refusing_fold(monkeypatch, loaded, calls)
    real_retain = rc.retain

    def spy_retain(*a, **k):
        calls.append("retain")
        return real_retain(*a, **k)

    monkeypatch.setattr(rc, "retain", spy_retain)
    before = data(world)
    r = reconcile_cli(aid, amount=amount)
    assert r.exit_code == REFUSED, r.output
    assert "fold refuses" in r.output
    assert calls == ["fold-refused"]  # never retained
    assert data(world) == before
    assert not (loaded.qdir / q.RECONCILIATIONS_DIR).exists()


def test_a_fold_refusal_on_the_retry_path_writes_nothing(world, monkeypatch) -> None:
    """The retry path passes the same fold check before it appends anything."""
    fresh, aid, _stored = crash_after_evidence(world, monkeypatch)
    calls: list = []
    with monkeypatch.context() as m:
        _refusing_fold(m, fresh, calls)
        before = data(world)
        r = reconcile_cli(aid)
    assert r.exit_code == REFUSED, r.output
    assert calls == ["fold-refused"]
    assert data(world) == before
    assert reconcile_cli(aid).exit_code == OK


def test_the_fold_dry_run_itself_performs_no_durable_write(world, monkeypatch) -> None:
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    base = (loaded.qdir / q.MANIFEST_NAME).read_bytes()
    real_load, real_retain = q.load, rc.retain
    order: list = []
    seen: dict = {}

    def fold(raw: bytes):
        if raw != base and raw.startswith(base) and "dry-run" not in order:
            order.append("dry-run")
            seen["before"] = data(world)
            out = real_load(raw)
            seen["after"] = data(world)
            return out
        return real_load(raw)

    def spy_retain(*a, **k):
        order.append("retain")
        return real_retain(*a, **k)

    monkeypatch.setattr(q, "load", fold)
    monkeypatch.setattr(rc, "retain", spy_retain)
    r = reconcile_cli(aid)
    assert r.exit_code == OK, r.output
    assert order[:2] == ["dry-run", "retain"]  # the dry run comes first
    assert seen["before"] == seen["after"]  # and wrote nothing at all
    assert not (seen["before"].keys() - seen["after"].keys())


@pytest.mark.parametrize("crash_first", [False, True], ids=["first", "retry"])
def test_the_locks_are_held_through_the_fold_check_verification_retain_and_append(
    world, monkeypatch, crash_first
) -> None:
    if crash_first:
        fresh, aid, _stored = crash_after_evidence(world, monkeypatch)
        qdir = fresh.qdir
    else:
        loaded = world.qualification_unreconciled()
        aid, qdir = loaded.state.succeeded_attempt, loaded.qdir
    base = (qdir / q.MANIFEST_NAME).read_bytes()
    seen: dict[str, list] = {"read": [], "fold": [], "retain": [], "append": []}
    real_read, real_load = rc.read, q.load
    real_retain, real_append = rc.retain, q.record_accounting

    def spy(name, real):
        def wrapped(*a, **k):
            seen[name].append(oplock.held())
            return real(*a, **k)

        return wrapped

    def fold(raw: bytes):
        if raw != base and raw.startswith(base):
            seen["fold"].append(oplock.held())
        return real_load(raw)

    with monkeypatch.context() as m:
        m.setattr(rc, "read", spy("read", real_read))
        m.setattr(q, "load", fold)
        m.setattr(rc, "retain", spy("retain", real_retain))
        m.setattr(q, "record_accounting", spy("append", real_append))
        r = reconcile_cli(aid)
    assert r.exit_code == OK, r.output
    held = (
        (oplock.CAMPAIGN, oplock.campaign_lock_path(world.campaign)),
        (oplock.QUALIFICATION, oplock.qualification_lock_path(world.root)),
    )
    assert seen["read"] and seen["fold"] and seen["append"], seen
    assert bool(seen["retain"]) is not crash_first  # the retry never retains again
    assert all(s == held for v in seen.values() for s in v), seen
    assert not oplock.campaign_lock_path(world.campaign).exists()


# --- crash rows (QR-C1..QR-C7) -----------------------------------------------------------------


def test_qr_c1_a_crash_before_the_fold_check_leaves_nothing_and_a_retry_completes(
    world, monkeypatch
) -> None:
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    before = data(world)
    with monkeypatch.context() as m:
        m.setattr(rc, "_not_below_partial", _kill)
        with pytest.raises(Kill):
            reconcile_cli(aid)
    assert data(world) == before
    assert reconcile_cli(aid).exit_code == OK


def test_qr_c2_a_crash_after_the_fold_check_before_the_evidence_leaves_nothing(
    world, monkeypatch
) -> None:
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    before = data(world)
    with monkeypatch.context() as m:
        m.setattr(rc, "retain", _kill)
        with pytest.raises(Kill):
            reconcile_cli(aid)
    assert data(world) == before
    r = reconcile_cli(aid)
    assert r.exit_code == OK, r.output
    assert q.reconciliation_problems(q.read(loaded.qdir)) == ()


def test_qr_c3_a_torn_evidence_write_is_reported_16_and_writes_nothing(world, monkeypatch) -> None:
    """write_once leaves a partly written file in place, where it reads back as invalid (fail
    closed, never absent): the retry reports it as unverifiable stored evidence (16)."""
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    real = rc.write_once

    def torn(path, raw):
        real(path, raw[: len(raw) // 2])
        raise Kill("killed mid-write")

    with monkeypatch.context() as m:
        m.setattr(rc, "write_once", torn)
        with pytest.raises(Kill):
            reconcile_cli(aid)
    assert q.read(loaded.qdir).state.attempts[aid].accounting is Accounting.UNRECONCILED
    before = data(world)
    r = reconcile_cli(aid)
    assert r.exit_code == INTEGRITY, r.output
    assert data(world) == before


def test_qr_c5_a_crash_after_the_event_before_the_close_is_settled_by_recovery(
    world, monkeypatch
) -> None:
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    with monkeypatch.context() as m:
        m.setattr(q, "close", _kill)
        with pytest.raises(Kill):
            reconcile_cli(aid)
    after = q.read(loaded.qdir)
    assert after.state.attempts[aid].accounting is Accounting.RECONCILED
    assert after.state.closed is None and q.reconciliation_problems(after) == ()
    before = data(world)
    r = reconcile_cli(aid)  # already accounted: refused, nothing written
    assert r.exit_code == REFUSED, r.output
    assert data(world) == before
    svc = prod_mod.production().qualification(lambda *_a: (), lambda *_a: True)
    svc.recover()  # B3a's restart settles the close, unchanged
    assert q.read(loaded.qdir).state.closed["basis"] == "succeeded"


def test_qr_c6_a_failed_append_after_the_evidence_is_completed_by_the_retry(
    world, monkeypatch
) -> None:
    """An ordinary (non-kill) failure of the accounting publication after the evidence, e.g. a
    refused publish: the evidence stays, the retry completes it from the stored evidence."""
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt

    def refused(*_a, **_k):
        raise q.QualificationError("synthetic: the manifest changed during the append")

    with monkeypatch.context() as m:
        m.setattr(q, "record_accounting", refused)
        assert reconcile_cli(aid).exit_code == INTEGRITY
    assert evidence(loaded, aid).is_file()
    stored = evidence(loaded, aid).read_bytes()
    r = reconcile_cli(aid)
    assert r.exit_code == OK, r.output
    assert evidence(loaded, aid).read_bytes() == stored
    assert accounted(loaded, aid)[-1]["at"] == json.loads(stored)["recorded_at"]


# --- QRR-F1 (owner ruling, M14B-4a-1): no qualification reconciliation while another attempt is
# pending, matching the campaign fold's pending-reservation rule. The ruling, word for word:
# "Owner ruling for M14B-4a-1 (QRR-F1): `campaign reconcile --manifest qualification` also
# refuses with exit 12, writing nothing, while another qualification attempt is pending, matching
# the campaign fold's pending-reservation rule. The change stays within the qualification
# reconcile path in `reconciliation.py` and `commands.reconcile`; the qualification fold itself
# is unchanged. Before implementing, verify that a pending qualification attempt can always be
# resolved without first reconciling the refused attempt. If it cannot, stop with OWNER DECISION
# REQUIRED rather than introduce a new deadlock. Update QR-C7, and add regression tests and crash
# rows covering the reviewer's terminate scenario. This owner ruling does not amend Decision 0047."
# While an earlier attempt is UNRECONCILED its successor can be pending only RESERVED (a process
# that died before admission: admission itself refuses on the ledger), and re-running the
# qualification refuses it with its STOP, so nothing waits on the refused reconciliation.

B_ATTEMPT, B_RUN = ident(9001), ident(9002)
PARTIAL = "0.02"  # A's known PARTIAL cost: below every amount these tests reconcile


def _a_failed_unreconciled_then_b_reserved(world: ProdWorld, partial=PARTIAL) -> tuple:
    """A failed, accounted UNRECONCILED (PARTIAL `partial`), its STOP resumed; then B reserved and
    its process dies before admission (B pending, RESERVED)."""
    loaded = world.q_open()
    loaded, a1, r1 = world.q_started(loaded)
    loaded = world.q_outcome(loaded, r1, ok=False)
    loaded = world.q_account(loaded, a1, Accounting.UNRECONCILED, partial)
    loaded = q.record_required_stop(loaded, at=world.at())
    loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.RESUME,
        note="offline",
        at=world.at(),
    )
    loaded = q.reserve(loaded, attempt_id=B_ATTEMPT, run_id=B_RUN, at=world.at())
    assert loaded.state.pending().attempt_id == B_ATTEMPT
    return loaded, a1


def _refuse_b_by_admission(world: ProdWorld, loaded: q.Loaded) -> q.Loaded:
    """The recovery route's admission step (B3a's q.admit, the one QualificationService.attempt
    calls): A is UNRECONCILED, so the reviewed M14B-2 ledger check refuses B and publishes its
    condition-5 STOP with the refusal. Nothing about A is read."""
    loaded = q.admit(
        loaded,
        campaign_dir=world.campaign,
        surface=surface(head=world.head),
        evidence=world.evidence(),
        capacity_proofs=(capacity_proof(),),
        now=NOW,
        at=world.at(),
    ).loaded
    assert loaded.state.attempts[B_ATTEMPT].stage is q.QStage.REFUSED
    assert loaded.state.pending() is None and loaded.state.started == 1  # A18.5: none consumed
    assert "attempt_unreconciled" in q.parse(loaded.raw)[-1]["detail"]
    return loaded


@pytest.mark.parametrize("amount", ["0.05", None], ids=["reconciled", "unresolved"])
def test_qr_c7_a_reconciliation_while_another_attempt_is_pending_is_refused_12_writing_nothing(
    world, amount
) -> None:
    """QR-C7 (updated by QRR-F1): accepted before; now refused 12 before any evidence."""
    loaded, a1 = _a_failed_unreconciled_then_b_reserved(world)
    before = data(world)
    r = reconcile_cli(a1, amount=amount)
    assert r.exit_code == REFUSED, r.output
    assert "pending" in r.output and B_ATTEMPT in r.output
    assert data(world) == before
    assert not (loaded.qdir / q.RECONCILIATIONS_DIR).exists()
    after = q.read(loaded.qdir)
    assert after.state.attempts[a1].accounting is Accounting.UNRECONCILED
    assert after.state.pending().attempt_id == B_ATTEMPT


def test_qr_c8_the_reviewers_terminate_scenario_is_refused_before_any_stop(world) -> None:
    """QR-C8: the independent review's probe P4. An overrun reconciliation of A (PARTIAL 0.02 ->
    0.30) while B is RESERVED used to be accepted and its A18.4 STOP recorded, after which a
    `terminate` left B unresolvable and the failed close impossible. Now: 12, nothing written,
    no STOP; B is then resolved by admission, the owner terminates, A is reconciled (no STOP
    after termination, A18.4) and the qualification closes failed (A19.2)."""
    loaded, a1 = _a_failed_unreconciled_then_b_reserved(world)
    before = data(world)
    r = reconcile_cli(a1, amount="0.30")
    assert r.exit_code == REFUSED, r.output
    assert data(world) == before
    assert not q.read(loaded.qdir).state.unresolved  # no STOP was created
    loaded = _refuse_b_by_admission(world, q.read(loaded.qdir))
    svc = prod_mod.production().qualification(lambda *_a: (), lambda *_a: True)
    svc.review(
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.TERMINATE,
        note=None,
    )
    r = reconcile_cli(a1, amount="0.30")
    assert r.exit_code == OK, r.output
    after = q.read(loaded.qdir)
    assert after.state.attempts[a1].accounting is Accounting.RECONCILED
    assert not after.state.required_stops and not after.state.unresolved
    svc.close_failed()
    assert q.read(loaded.qdir).state.closed["basis"] == "failed"
    assert q.reconciliation_problems(q.read(loaded.qdir)) == ()


def test_qr_c11_a_crash_retry_while_another_attempt_is_pending_keeps_the_evidence(
    world, monkeypatch
) -> None:
    """QR-C11: A's evidence retained without its event (a crash), then B reserved and its process
    dies. The retry is refused 12 with the evidence byte-identical; a differing input is still 14
    (verification first, as on the campaign path); after B is refused by admission and its STOP
    resumed, the same-input retry completes from the stored evidence (stored recorded_at)."""
    loaded = world.q_open()
    loaded, a1, r1 = world.q_started(loaded)
    loaded = world.q_outcome(loaded, r1, ok=False)
    loaded = world.q_account(loaded, a1, Accounting.UNRECONCILED, PARTIAL)
    loaded = q.record_required_stop(loaded, at=world.at())
    loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.RESUME,
        note="offline",
        at=world.at(),
    )
    with monkeypatch.context() as m:
        m.setattr(q, "record_accounting", _kill)
        with pytest.raises(Kill):
            reconcile_cli(a1)
    stored = evidence(loaded, a1).read_bytes()
    loaded = q.reserve(q.read(loaded.qdir), attempt_id=B_ATTEMPT, run_id=B_RUN, at=world.at())
    before = data(world)
    r = reconcile_cli(a1)  # a new recorded_at is stamped
    assert r.exit_code == REFUSED, r.output
    assert data(world) == before and evidence(loaded, a1).read_bytes() == stored
    r = reconcile_cli(a1, amount="0.06")
    assert r.exit_code == OPERATOR, r.output
    assert data(world) == before
    loaded = _refuse_b_by_admission(world, q.read(loaded.qdir))
    loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.RESUME,
        note="offline",
        at=world.at(),
    )
    r = reconcile_cli(a1)
    assert r.exit_code == OK, r.output
    assert evidence(loaded, a1).read_bytes() == stored
    assert accounted(loaded, a1)[-1]["at"] == json.loads(stored)["recorded_at"]
    assert q.reconciliation_problems(q.read(loaded.qdir)) == ()


@pytest.mark.parametrize("kind", ["garbage", "phase-a-role"])
def test_qr_c12_unverifiable_stored_evidence_is_still_16_while_another_attempt_is_pending(
    world, monkeypatch, kind
) -> None:
    """QR-C12: the existing classifications keep their precedence over the pending rule."""
    loaded = world.q_open()
    loaded, a1, r1 = world.q_started(loaded)
    loaded = world.q_outcome(loaded, r1, ok=False)
    loaded = world.q_account(loaded, a1, Accounting.UNRECONCILED, PARTIAL)
    loaded = q.record_required_stop(loaded, at=world.at())
    loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.RESUME,
        note="offline",
        at=world.at(),
    )
    with monkeypatch.context() as m:
        m.setattr(q, "record_accounting", _kill)
        with pytest.raises(Kill):
            reconcile_cli(a1)
    q.reserve(q.read(loaded.qdir), attempt_id=B_ATTEMPT, run_id=B_RUN, at=world.at())
    CORRUPTIONS[kind](evidence(loaded, a1))
    before = data(world)
    r = reconcile_cli(a1)
    assert r.exit_code == INTEGRITY, r.output
    assert data(world) == before


def test_qr_c13_a_hand_built_accepted_pending_attempt_is_refused_then_recovered(world) -> None:
    """QR-C13: a fold-valid log the code itself cannot produce (B ACCEPTED while A is UNRECONCILED:
    admission refuses that): the refusal still applies to any pending stage, and B3a's restart
    recovery abandons the stale acceptance without reading A, after which A reconciles."""
    loaded, a1 = _a_failed_unreconciled_then_b_reserved(world)
    loaded = q._append(loaded, q.QEventKind.ACCEPTED, world.at(), attempt_id=B_ATTEMPT)
    before = data(world)
    r = reconcile_cli(a1)
    assert r.exit_code == REFUSED, r.output
    assert data(world) == before
    prod_mod.production().qualification(lambda *_a: (), lambda *_a: True).recover()
    assert q.read(loaded.qdir).state.attempts[B_ATTEMPT].stage is q.QStage.ABANDONED
    r = reconcile_cli(a1)
    assert r.exit_code == OK, r.output


def test_qrr_f1_the_library_refusal_names_the_pending_attempt(world) -> None:
    """reconcile_qualification itself: a ReconciliationError (12), not a retained-evidence class."""
    loaded, a1 = _a_failed_unreconciled_then_b_reserved(world)
    with pytest.raises(rc.ReconciliationError, match=B_ATTEMPT):
        rc.reconcile_qualification(loaded, qrec(a1))
    assert q.read(loaded.qdir).raw == loaded.raw
    assert not (loaded.qdir / q.RECONCILIATIONS_DIR).exists()


# --- QRR-F1 recovery route through the real QualificationService (B3a flow world) --------------


def _flow_failed_unreconciled_then_b_reserved(flow, monkeypatch):
    flow.open()
    flow.script(bad_request)
    a = flow.svc.attempt()
    assert not a.succeeded and a.accounting is Accounting.UNRECONCILED
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=ReviewDisposition.RESUME, note="retry")
    with monkeypatch.context() as m:  # the next attempt's process dies before its admission
        m.setattr(q, "admit", _kill)
        with pytest.raises(Kill):
            flow.svc.attempt()
    b = flow.loaded().state.pending()
    assert b is not None and b.stage is q.QStage.RESERVED
    return a, b.attempt_id


def _flow_rec(aid: str, amount: str) -> rc.Reconciliation:
    return rc.check(
        {
            "format": rc.RECONCILIATION_FORMAT,
            "format_version": 1,
            "attempt_id": aid,
            "role": "qualification",
            "result": "reconciled",
            "amount_usd": amount,
            "source_category": "billing_record",
            "reference": "invoice line 7",
            "recorded_at": "2027-01-11T00:00:00Z",
        }
    )


def test_qr_c9_recovery_route_terminate_then_reconcile_then_close_failed(
    tmp_path, monkeypatch
) -> None:
    """QR-C9: refused reconcile (B pending) -> `attempt()` refuses B with its STOP (nothing about A
    read) -> `terminate` -> A reconciled at 0.30 (no STOP after termination) -> closed failed."""
    offline_reader(monkeypatch)
    flow = Flow(tmp_path)
    a, b = _flow_failed_unreconciled_then_b_reserved(flow, monkeypatch)
    raw = flow.loaded().raw
    with pytest.raises(rc.ReconciliationError, match="pending"):
        flow.svc.reconcile(_flow_rec(a.attempt_id, "0.30"))
    assert flow.loaded().raw == raw
    assert not (flow.svc.qdir / q.RECONCILIATIONS_DIR).exists()
    refused = flow.service(qdir=flow.svc.qdir).attempt()  # a new process: the recovery route
    assert not refused.admitted and refused.attempt_id == b
    s = flow.loaded().state
    assert s.attempts[b].stage is q.QStage.REFUSED and s.pending() is None and s.started == 1
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=ReviewDisposition.TERMINATE, note="end")
    flow.svc.reconcile(_flow_rec(a.attempt_id, "0.30"))
    s = flow.loaded().state
    assert s.attempts[a.attempt_id].accounting is Accounting.RECONCILED
    assert not s.required_stops and not s.unresolved
    flow.svc.close_failed()
    assert flow.loaded().state.closed["basis"] == "failed"


def test_qr_c10_recovery_route_resume_then_overrun_stop_then_success(tmp_path, monkeypatch) -> None:
    """QR-C10: as QR-C9 with `resume`: A reconciled at 0.30 records its overrun STOP (A18.4); after
    its review the next attempt is admitted (A now reconciled) and succeeds and closes."""
    offline_reader(monkeypatch)
    flow = Flow(tmp_path)
    a, b = _flow_failed_unreconciled_then_b_reserved(flow, monkeypatch)
    with pytest.raises(rc.ReconciliationError, match="pending"):
        flow.svc.reconcile(_flow_rec(a.attempt_id, "0.30"))
    assert not flow.service(qdir=flow.svc.qdir).attempt().admitted  # B refused with its STOP
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=ReviewDisposition.RESUME, note="go")
    flow.svc.reconcile(_flow_rec(a.attempt_id, "0.30"))
    assert flow.loaded().state.unresolved  # the overrun STOP, recorded at once
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=ReviewDisposition.RESUME, note="ok")
    flow.script(*SUCCESS)
    result = flow.svc.attempt()
    assert result.admitted and result.succeeded
    assert flow.loaded().state.closed["basis"] == "succeeded"


# --- scope: limited to the qualification reconcile path (the ruling's last sentence) ----------

B4A_BASELINE = "bf3bf45ab8b84cb47ac7d419d42af6bcf1cb220a"  # M14B-3b-2b-2 closed
REPO = Path(__file__).resolve().parent.parent


def _changed_since_b4a_baseline(rel: str) -> set[str]:
    import subprocess

    from tests.test_m14b3b2b2_scope import _top_level

    proc = subprocess.run(
        ["git", "show", f"{B4A_BASELINE}:{rel}"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip("the B3b-2b-2 closure commit is not available here")
    base, now = _top_level(proc.stdout), _top_level((REPO / rel).read_text())
    return {k for k in base.keys() | now.keys() if base.get(k) != now.get(k)}


def test_qr_rv1_changes_only_the_authorized_code() -> None:
    """reconciliation.py: reconcile_qualification, the shared retry helper's role-message text
    and the two exception classes' docstrings; commands.py: reconcile, plus qualify for QRRF1-R2
    (tests/test_m14b4a_qrrf1r2.py). reconcile_campaign (RV-F1, campaign manifest) is
    byte-identical to bf3bf45."""
    assert _changed_since_b4a_baseline("safeops/experiment/campaign/reconciliation.py") == {
        "reconcile_qualification",
        "_retained_for_retry",
        "RetainedReconciliationMismatch",
        "RetainedReconciliationUnverifiable",
    }
    assert _changed_since_b4a_baseline("safeops/experiment/campaign/execution/commands.py") == {
        "reconcile",
        "qualify",  # QRRF1-R2 owner ruling: the never-admitted reservation is abandoned
        # M14B-4a-2 (DN-OD-3 owner ruling): run's dispatch and its PHASE_A_COMPLETE text, pinned
        # against 5f03a9a by tests/test_m14b4a2_scope.py
        "run",
        "_EXIT_TEXT",
    }


def test_the_phase_a_role_message_is_unchanged(world, monkeypatch) -> None:
    """The shared helper's Phase-A refusal text renders exactly as at bf3bf45."""
    stored = qrec("00000000-0000-4000-8000-0000000000aa", role="qualification")
    d = world.tmp / "ev"
    rc.retain(d, stored)
    phase_a = dataclasses.replace(stored, role=rc.ReconciliationRole.PHASE_A)
    with pytest.raises(rc.RetainedReconciliationUnverifiable) as info:
        rc._retained_for_retry(d, phase_a)
    assert str(info.value) == (
        "the retained reconciliation of this attempt is not a Phase-A one; nothing written"
    )
