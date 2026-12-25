"""M14B-3b-2b-2, RV-F1: `safeops campaign reconcile` never leaves reconciliation evidence
without its `attempt_accounted` event.

The owner's ruling (M14B-3b-2b-2, RV-F1): "(a) Before retaining any evidence, reconcile checks that
B1's fold would accept the event, including no other pending reservation. If not, it refuses with
exit 12 and writes nothing. (b) Retrying the same reconciliation completes it, as A19.4 and B3a
already require. If evidence for that attempt exists with no event, the retry appends the event
from the stored evidence and does not stamp a new `recorded_at`. If the operator's input differs
from the stored evidence, it refuses with exit 14 and writes nothing."

Owner instructions with the ruling: a corrupted or unverifiable stored evidence file is refused
with exit 16, writing nothing; the retry path also passes check (a); the campaign lock is held
through the fold check, the stored-evidence verification and the append (N-8).

The two reproductions of the focused review (RV-F1) are the first tests below. Offline, fabricated
evidence only."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest
from m14b3b2b2_fakes import CWorld

from safeops.experiment.campaign import oplock
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.execution import closing as K
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.execution.commands import Code
from safeops.experiment.campaign.manifest import EventKind, parse_manifest
from tests.test_m14b3b2b2_reconcile_after_close import (
    _service,
    _unreconciled,
    reconcile_cli,
    snapshot,
)

OK, REFUSED, OPERATOR, INTEGRITY = 0, 12, 14, 16


class Kill(BaseException):
    """A process kill (not an Exception: nothing classifies or catches it)."""


@pytest.fixture
def world(tmp_path, monkeypatch) -> CWorld:
    w = CWorld(tmp_path)
    graph = SimpleNamespace(where=w.where, phase_a=lambda: _service(w))
    monkeypatch.setattr(prod_mod, "production", lambda environ=None: graph)
    return w


def evidence(world: CWorld, rid: str):
    return world.campaign / rc.CAMPAIGN_RECONCILIATIONS / f"{rid}.json"


def accounted(world: CWorld, rid: str) -> list[dict]:
    return [
        e
        for e in parse_manifest(world.raw())
        if e["kind"] == EventKind.ATTEMPT_ACCOUNTED.value and e["reservation_id"] == rid
    ]


def pending_reservation(world: CWorld) -> str:
    """A later reservation left pending (a kill between `attempt_reserved` and admission)."""
    world.book.reload()
    world.book.reserve()
    world.book.flush()
    p = world.state().pending()
    assert p is not None
    return p.reservation_id


def abandon(world: CWorld, rid: str) -> None:
    world.book.reload()
    world.book.abandon(rid)
    world.book.flush()


def crash_after_evidence(world: CWorld, monkeypatch, rid: str, **kw) -> bytes:
    """The A19.4 crash: the evidence is retained, then the process dies before the event."""
    real = rc.append

    def kill(*_a, **_k):
        raise Kill("killed after the evidence was retained")

    monkeypatch.setattr(rc, "append", kill)
    with pytest.raises(Kill):
        reconcile_cli(rid, **kw)
    monkeypatch.setattr(rc, "append", real)
    assert evidence(world, rid).is_file() and accounted(world, rid)[-1]["accounting"] == (
        "unreconciled"
    )
    return evidence(world, rid).read_bytes()


def close_and_populate(world: CWorld) -> None:
    world.book.reload()
    world.terminate()
    world.book.flush()
    c = K.guarded(lambda: K.close(world.where))
    assert c.code is Code.OK, c.lines
    out = world.tmp / "out"
    out.mkdir(exist_ok=True)
    p = K.guarded(lambda: K.population(world.where, out / "population.json"))
    assert p.code is Code.OK, p.lines


# --- reproduction 1 (RV12): a pending reservation; check (a) ------------------------------------


@pytest.mark.parametrize("amount", ["0.02", None], ids=["reconciled", "unresolved"])
def test_a_pending_reservation_refuses_12_before_any_evidence_is_retained(world, amount) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    pending_reservation(world)
    before = snapshot(world.tmp)
    r = reconcile_cli(rid, amount=amount)
    assert r.exit_code == REFUSED, r.output
    assert "unresolved" in r.output  # B1's own reason: the pending reservation
    assert snapshot(world.tmp) == before
    assert not (world.campaign / rc.CAMPAIGN_RECONCILIATIONS).exists()


def test_after_the_pending_reservation_is_resolved_the_same_reconciliation_succeeds(world) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    pend = pending_reservation(world)
    assert reconcile_cli(rid).exit_code == REFUSED
    assert reconcile_cli(rid).exit_code == REFUSED  # repeated: still nothing written
    assert not (world.campaign / rc.CAMPAIGN_RECONCILIATIONS).exists()
    abandon(world, pend)
    r = reconcile_cli(rid)
    assert r.exit_code == OK, r.output
    assert accounted(world, rid)[-1]["accounting"] == "reconciled"
    close_and_populate(world)  # no orphan: A19.4's cross-check passes at close and population


def test_the_fold_check_precedes_retaining_evidence(world, monkeypatch) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    pending_reservation(world)

    def no_retain(*_a, **_k):
        raise AssertionError("evidence retained before B1's fold accepted the event")

    monkeypatch.setattr(rc, "retain", no_retain)
    r = reconcile_cli(rid)
    assert r.exit_code == REFUSED, r.output


# --- reproduction 2: a crash between the evidence and its event; retry (b) ---------------------


@pytest.mark.parametrize("amount", ["0.02", None], ids=["reconciled", "unresolved"])
def test_a_retry_after_a_crash_completes_the_event_from_the_stored_evidence(
    world, monkeypatch, amount
) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    stored = crash_after_evidence(world, monkeypatch, rid, amount=amount)
    doc = json.loads(stored)
    r = reconcile_cli(rid, amount=amount)  # the CLI stamps a new recorded_at; it is not used
    assert r.exit_code == OK, r.output
    assert evidence(world, rid).read_bytes() == stored  # the evidence is never rewritten
    last = accounted(world, rid)[-1]
    want = "reconciled" if amount else "unresolved"
    assert (last["accounting"], last["cost_usd"]) == (want, amount)
    assert last["at"] == doc["recorded_at"]  # from the stored evidence, not a new stamp
    assert len(accounted(world, rid)) == 2  # the unreconciled one, then exactly one more
    close_and_populate(world)


def test_a_completed_retry_is_not_repeated(world, monkeypatch) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    crash_after_evidence(world, monkeypatch, rid)
    assert reconcile_cli(rid).exit_code == OK
    before = snapshot(world.tmp)
    r = reconcile_cli(rid)
    assert r.exit_code == REFUSED and snapshot(world.tmp) == before


def test_a_retry_with_a_pending_reservation_is_refused_12_until_it_is_resolved(
    world, monkeypatch
) -> None:
    """The retry path also passes check (a)."""
    rid = _unreconciled(world)
    world.book.flush()
    crash_after_evidence(world, monkeypatch, rid)
    pend = pending_reservation(world)
    before = snapshot(world.tmp)
    r = reconcile_cli(rid)
    assert r.exit_code == REFUSED and "unresolved" in r.output, r.output
    assert snapshot(world.tmp) == before
    abandon(world, pend)
    assert reconcile_cli(rid).exit_code == OK
    close_and_populate(world)


@pytest.mark.parametrize(
    "change",
    [
        {"amount": "0.03"},
        {"amount": None},
        {"reference": "console-row-2"},
        {"source_category": "billing_record"},
    ],
    ids=["amount", "unresolved", "reference", "source_category"],
)
def test_a_retry_whose_input_differs_from_the_stored_evidence_is_refused_14(
    world, monkeypatch, change
) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    crash_after_evidence(world, monkeypatch, rid)
    before = snapshot(world.tmp)
    args = ["campaign", "reconcile", "--manifest", "campaign", "--attempt", rid]
    args += ["--source-category", change.get("source_category", "usage_record")]
    args += ["--reference", change.get("reference", "console-row-1")]
    amount = change.get("amount", "0.02")
    args += ["--unresolved"] if amount is None else ["--amount-usd", amount]
    from m14b3b2b1_fakes import invoke

    r = invoke(*args)
    assert r.exit_code == OPERATOR, r.output
    assert "differs" in r.output
    assert snapshot(world.tmp) == before
    assert reconcile_cli(rid).exit_code == OK  # the matching input still completes it


def _corrupt_bytes(world: CWorld, rid: str, data: bytes) -> None:
    p = evidence(world, rid)
    os.chmod(p, 0o644)
    p.write_bytes(data)


def _doc(world: CWorld, rid: str) -> dict:
    return json.loads(evidence(world, rid).read_bytes())


def _canonical(doc: dict) -> bytes:
    return (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode()


CORRUPTIONS = {
    "garbage": lambda w, rid: _corrupt_bytes(w, rid, b"\x00not json"),
    "truncated": lambda w, rid: _corrupt_bytes(w, rid, evidence(w, rid).read_bytes()[:20]),
    "non-canonical": lambda w, rid: _corrupt_bytes(
        w, rid, json.dumps(_doc(w, rid), indent=2).encode()
    ),
    "another-attempt": lambda w, rid: _corrupt_bytes(
        w, rid, _canonical({**_doc(w, rid), "attempt_id": "00000000-0000-4000-8000-000000000001"})
    ),
    "qualification-role": lambda w, rid: _corrupt_bytes(
        w, rid, _canonical({**_doc(w, rid), "role": "qualification"})
    ),
    "bad-field": lambda w, rid: _corrupt_bytes(
        w, rid, _canonical({**_doc(w, rid), "source_category": "guess"})
    ),
}


@pytest.mark.parametrize("kind", sorted(CORRUPTIONS))
def test_corrupted_or_unverifiable_stored_evidence_is_refused_16(world, monkeypatch, kind) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    crash_after_evidence(world, monkeypatch, rid)
    CORRUPTIONS[kind](world, rid)
    before = snapshot(world.tmp)
    r = reconcile_cli(rid)
    assert r.exit_code == INTEGRITY, r.output
    assert snapshot(world.tmp) == before


def test_stored_evidence_replaced_by_a_symlink_is_refused_16(world, monkeypatch) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    crash_after_evidence(world, monkeypatch, rid)
    p = evidence(world, rid)
    target = world.tmp / "elsewhere.json"
    target.write_bytes(p.read_bytes())
    p.unlink()
    p.symlink_to(target)
    before = snapshot(world.tmp)
    r = reconcile_cli(rid)
    assert r.exit_code == INTEGRITY, r.output
    assert snapshot(world.tmp) == before


# --- the campaign lock is held through the fold check, verification and append (N-8) ----------


def test_the_retry_holds_the_campaign_lock_through_verification_check_and_append(
    world, monkeypatch
) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    crash_after_evidence(world, monkeypatch, rid)
    lock = oplock.campaign_lock_path(world.campaign)
    seen: dict[str, list] = {"read": [], "load": [], "append": []}
    real_read, real_load, real_append = rc.read, st.load, rc.append

    def spy(name, real):
        def wrapped(*a, **k):
            seen[name].append(oplock.held())
            return real(*a, **k)

        return wrapped

    monkeypatch.setattr(rc, "read", spy("read", real_read))
    monkeypatch.setattr(rc, "load", spy("load", real_load))
    monkeypatch.setattr(rc, "append", spy("append", real_append))
    assert reconcile_cli(rid).exit_code == OK
    held = ((oplock.CAMPAIGN, lock),)
    assert seen["read"] and seen["append"] and len(seen["load"]) >= 2  # state, then the dry run
    assert all(s == held for v in seen.values() for s in v), seen
    assert not lock.exists()


def test_reconcile_campaign_reports_mismatch_and_unverifiable_as_distinct_classes(
    world, monkeypatch
) -> None:
    """B3a's function directly: neither class is a ReconciliationError (which would be 12)."""
    rid = _unreconciled(world)
    world.book.flush()
    crash_after_evidence(world, monkeypatch, rid)
    stored = rc.read(world.campaign / rc.CAMPAIGN_RECONCILIATIONS, rid)

    def call(rec):
        return rc.reconcile_campaign(
            world.manifest,
            world.raw(),
            rec,
            campaign_dir=world.campaign,
            qualification_run_ids=frozenset({world.qrid}),
        )

    other = rc.Reconciliation(**{**stored.__dict__, "amount_usd": "0.05"})
    with pytest.raises(rc.RetainedReconciliationMismatch):
        call(other)
    assert not issubclass(rc.RetainedReconciliationMismatch, rc.ReconciliationError)
    assert not issubclass(rc.RetainedReconciliationUnverifiable, rc.ReconciliationError)
    _corrupt_bytes(world, rid, b"{}")
    with pytest.raises(rc.RetainedReconciliationUnverifiable):
        call(stored)
