"""M14B-3b-2b-2: the close and population crash/adverse matrix (the B3b-2b-1 master matrix's
deferred rows: close vs run, close vs review/reconcile, close after termination with unresolved
STOPs, repeated close, crash during close before/after campaign_closed, population while a run
holds the lock, population over discarded/noncanonical/foreign records, population before close,
duplicate experimental unit, the replay negative counterpart; plus a crash point at every durable
transition of close and population). One test per row; the row ids are those of
~/SafeOps-backups/m14b3b2b2-implementation/87-crash-matrix.md.

A crash is simulated by `SimulatedKill` (a BaseException: no `except Exception` handler runs) at
the named step; a process that died holding the campaign lock is a lock file left behind. Offline:
no provider, no cluster."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path

import pytest
from m14b3b2b2_fakes import CWorld, resolve_do_nothing

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import oplock
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.execution import closing as K
from safeops.experiment.campaign.execution.commands import Code
from safeops.experiment.campaign.manifest import EventKind
from tests.m11b4c_fakes import SimulatedKill
from tests.test_m14b1_population import TEMPLATE_ID, final, generated


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def world(tmp_path) -> CWorld:
    return CWorld(tmp_path)


def closable(world: CWorld, n: int = 2) -> list[str]:
    """n canonical records (real bytes) and an owner termination: ready to close."""
    maker = lambda rid, unit: final(generated(world.tmp, TEMPLATE_ID), rid, unit)  # noqa: E731
    ids = [world.canonical(maker) for _ in range(n)]
    world.terminate()
    world.book.flush()
    return ids


def closed(world: CWorld, n: int = 2) -> list[str]:
    ids = closable(world, n)
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    return ids


def close(world: CWorld):
    return K.guarded(lambda: K.close(world.where))


def population(world: CWorld, out: Path):
    return K.guarded(lambda: K.population(world.where, out))


def out_dir(world: CWorld) -> Path:
    d = world.tmp / "out"
    d.mkdir(exist_ok=True)
    return d


def n_closed(world: CWorld) -> int:
    return sum(e["kind"] == "campaign_closed" for e in world.events())


def b1_bytes(world: CWorld) -> bytes:
    return pop.build_population(
        manifest=world.raw(),
        runs=world.runs,
        expected_campaign_commit=world.w.commit,
        expected_model_id="claude-sonnet-5-5",
        qualification_run_ids=frozenset({world.qrid}),
    ).data


def no_temp_manifests(world: CWorld) -> bool:
    return not [p for p in world.campaign.iterdir() if p.name.startswith(".manifest.jsonl.")]


# --- close: durable transitions ---------------------------------------------------------------


def test_cl01_crash_while_writing_the_new_manifest_before_the_rename(world, monkeypatch) -> None:
    closable(world)
    before = world.raw()

    def kill(*a, **k):
        raise SimulatedKill("killed before os.replace")

    monkeypatch.setattr(mf.os, "replace", kill)
    with pytest.raises(SimulatedKill):
        close(world)
    assert world.raw() == before and n_closed(world) == 0 and no_temp_manifests(world)
    monkeypatch.undo()
    assert close(world).code is Code.OK and n_closed(world) == 1  # retry permitted


def test_cl02_crash_after_the_rename_before_the_directory_sync(world, monkeypatch) -> None:
    closable(world)

    def kill(directory):
        raise SimulatedKill("killed after os.replace")

    monkeypatch.setattr(mf, "_sync_directory", kill)
    with pytest.raises(SimulatedKill):
        close(world)
    monkeypatch.undo()
    assert n_closed(world) == 1  # campaign_closed is retained
    again = close(world)
    assert again.code is Code.OK and "already closed (nothing written)" in again.lines[0]
    assert n_closed(world) == 1


def test_cl03_directory_sync_failure_is_operator_action_and_retry_confirms(
    world, monkeypatch
) -> None:
    closable(world)

    def fail(directory):
        raise OSError(errno.EIO, "injected fsync failure")

    monkeypatch.setattr(mf, "_sync_directory", fail)
    out = close(world)
    assert out.code is Code.OPERATOR and "durability is uncertain" in out.lines[0]
    monkeypatch.undo()
    assert n_closed(world) == 1
    assert "already closed" in close(world).lines[0]


def test_cl04_crash_after_publish_before_the_result_is_returned(world, monkeypatch) -> None:
    closable(world)
    real = K.st.load
    calls = {"n": 0}

    def kill_after_append(raw, **kw):
        if raw.count(b'"campaign_closed"'):
            calls["n"] += 1
            if calls["n"] == 2:  # the 1st is publish's validation; the 2nd follows the rename
                raise SimulatedKill("killed after the close was published")
        return real(raw, **kw)

    monkeypatch.setattr(K.st, "load", kill_after_append)
    with pytest.raises(SimulatedKill):
        close(world)
    monkeypatch.undo()
    assert n_closed(world) == 1 and close(world).code is Code.OK and n_closed(world) == 1


def test_cl05_a_process_that_died_holding_the_lock_blocks_close_until_removed(world) -> None:
    closable(world)
    lock = oplock.campaign_lock_path(world.campaign)
    lock.write_text("pid 1 dead-process-token\n")  # left behind by a killed process
    before = world.raw()
    out = close(world)
    assert out.code is Code.REFUSED and "OperationLocked" in out.lines[0] and world.raw() == before
    assert lock.read_text() == "pid 1 dead-process-token\n"  # never broken automatically
    lock.unlink()  # the operator, after confirming no campaign operation runs
    assert close(world).code is Code.OK


def test_cl06_repeated_close_is_idempotent(world) -> None:
    closed(world)
    raw = world.raw()
    for _ in range(3):
        out = close(world)
        assert out.code is Code.OK and "already closed" in out.lines[0]
    assert world.raw() == raw


def test_cl07_close_while_a_run_holds_the_lock_is_refused(world) -> None:
    from m14b3b2a_fakes import other_process_holding

    closable(world)
    before = world.raw()
    with other_process_holding(world.campaign):  # a Phase-A run, review or reconcile in progress
        out = close(world)
    assert out.code is Code.REFUSED and world.raw() == before
    assert close(world).code is Code.OK


def test_cl08_review_and_new_events_after_close_are_refused_by_b1(world) -> None:
    closed(world)
    world.book.reload()
    before = world.raw()
    world.book.stop("admission_or_budget")
    with pytest.raises(ValueError, match="after campaign_closed"):
        world.book.flush()
    assert world.raw() == before


def test_cl09_reconcile_after_close_is_refused_before_any_write(world) -> None:
    """F-RC1 (owner ruling, M14B-3b-2b-2): once B1's fold has accepted the close, B3a's
    reconcile_campaign refuses before retaining evidence or appending anything (it used to retain
    first, leaving orphan evidence that failed population and close as INTEGRITY 16). Nothing
    changes; population and close stay consistent."""
    maker = lambda rid, unit: final(generated(world.tmp, TEMPLATE_ID), rid, unit)  # noqa: E731
    world.canonical(maker)
    rid = next(e["reservation_id"] for e in reversed(world.book.events) if e.get("reservation_id"))
    world.book.add(
        EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="unreconciled", cost_usd="0.01"
    )
    world.terminate()
    world.book.flush()
    assert close(world).code is Code.OK
    rec = rc.Reconciliation(
        attempt_id=rid,
        role=rc.ReconciliationRole.PHASE_A,
        result=rc.ReconciliationResult.RECONCILED,
        amount_usd="0.02",
        source_category="billing_record",
        reference="offline billing reference",
        recorded_at="2027-01-11T00:00:00Z",
    )
    before = world.raw()
    with pytest.raises(rc.ReconciliationError, match="the campaign is already closed"):
        rc.reconcile_campaign(
            world.manifest,
            before,
            rec,
            campaign_dir=world.campaign,
            qualification_run_ids=frozenset({world.qrid}),
        )
    assert world.raw() == before
    assert not (world.campaign / "reconciliations").exists()  # no orphan evidence
    out = out_dir(world) / "population.json"
    assert population(world, out).code is Code.OK and out.is_file()
    assert close(world).code is Code.OK  # already closed, nothing written


def test_cl10_termination_with_an_unresolved_second_stop_is_refused(world) -> None:
    closable(world)
    world.book.reload()
    world.book.stop("freeze_or_provenance_mismatch")  # recorded after the terminate
    with pytest.raises(ValueError):
        world.book.flush()  # B1: no new STOP after termination disposition (A17.2)
    w = CWorld(world.tmp / "w2")
    w.canonical()
    first = w.book.stop("admission_or_budget")
    second = w.book.stop("freeze_or_provenance_mismatch")
    w.book.review(first, "terminate", note="t")
    w.book.flush()
    before = w.raw()
    o = close(w)
    assert o.code is Code.REFUSED and w.raw() == before
    assert f"STOP {second} awaits its owner review" in o.lines[0]


def test_cl11_a_concurrent_foreign_change_to_the_manifest_is_refused(world, monkeypatch) -> None:
    closable(world)
    real = K.st.append

    def foreign_then_append(path, old, event, **kw):
        Path(path).write_bytes(old + b"\n")  # a non-campaign writer, outside the lock
        return real(path, old, event, **kw)

    monkeypatch.setattr(K.st, "append", foreign_then_append)
    o = close(world)
    assert o.code is Code.REFUSED and "nothing written" in o.lines[0]
    assert world.raw().endswith(b"\n\n") and b'"campaign_closed"' not in world.raw()


def test_cl12_a_torn_manifest_is_an_integrity_failure(world) -> None:
    closable(world)
    world.manifest.write_bytes(world.raw()[:-7])
    before = world.raw()
    assert close(world).code is Code.INTEGRITY and world.raw() == before


def test_cl13_normal_close_with_do_nothing_unresolved_is_refused_then_succeeds(world) -> None:
    world.complete_phase_a()
    world.book.flush()
    before = world.raw()
    assert close(world).code is Code.REFUSED and world.raw() == before
    resolve_do_nothing(world.book)
    world.book.flush()
    assert close(world).code is Code.OK


# --- population: durable transitions -----------------------------------------------------------


def _partials(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir() if p.name.endswith(".partial"))


def test_po01_crash_while_writing_the_temporary_file(world, monkeypatch) -> None:
    closed(world)
    d = out_dir(world)
    out = d / "population.json"
    real_write = os.write

    def kill_mid_write(fd, data):
        real_write(fd, bytes(data)[:10])
        raise SimulatedKill("killed mid-write")

    monkeypatch.setattr(
        K, "write_once", lambda path, data: _with(monkeypatch, kill_mid_write, path, data)
    )
    with pytest.raises(SimulatedKill):
        population(world, out)
    monkeypatch.undo()
    assert not out.exists() and len(_partials(d)) == 1  # out never partial; a stray temp remains
    assert population(world, out).code is Code.OK and out.read_bytes() == b1_bytes(world)


def _with(monkeypatch, write, path, data):
    from safeops.experiment.campaign import durable

    monkeypatch.setattr(durable.os, "write", write)
    try:
        return durable.write_once(path, data)
    finally:
        monkeypatch.setattr(durable.os, "write", os.write)


def test_po02_crash_after_the_temporary_file_before_the_link(world, monkeypatch) -> None:
    closed(world)
    out = out_dir(world) / "population.json"

    def kill(*a, **k):
        raise SimulatedKill("killed before link")

    monkeypatch.setattr(K.os, "link", kill)
    with pytest.raises(SimulatedKill):
        population(world, out)
    monkeypatch.undo()
    assert not out.exists()
    assert population(world, out).code is Code.OK and out.read_bytes() == b1_bytes(world)


def test_po03_crash_after_the_link_before_the_temporary_is_removed(world, monkeypatch) -> None:
    closed(world)
    d = out_dir(world)
    out = d / "population.json"
    real_link = os.link

    def link_then_kill(src, dst, **kw):
        real_link(src, dst, **kw)
        raise SimulatedKill("killed after link")

    monkeypatch.setattr(K.os, "link", link_then_kill)
    with pytest.raises(SimulatedKill):
        population(world, out)
    monkeypatch.undo()
    assert out.read_bytes() == b1_bytes(world)  # complete, equal to the close evidence's population
    again = population(world, out)
    assert again.code is Code.REFUSED and "never overwritten" in again.lines[0]
    assert out.read_bytes() == b1_bytes(world)


def test_po04_crash_after_the_link_before_the_directory_sync(world, monkeypatch) -> None:
    closed(world)
    out = out_dir(world) / "population.json"

    def kill(directory):
        raise SimulatedKill("killed before the directory sync")

    monkeypatch.setattr(K, "sync_directory", kill)
    with pytest.raises(SimulatedKill):
        population(world, out)
    monkeypatch.undo()
    assert out.read_bytes() == b1_bytes(world) and not _partials(out.parent)
    assert population(world, out).code is Code.REFUSED


def test_po05_directory_sync_failure_is_operator_action(world, monkeypatch) -> None:
    closed(world)
    out = out_dir(world) / "population.json"

    def fail(directory):
        raise OSError(errno.EIO, "injected fsync failure")

    monkeypatch.setattr(K, "sync_directory", fail)
    o = population(world, out)
    assert o.code is Code.OPERATOR and out.read_bytes() == b1_bytes(world)


def test_po06_a_filesystem_without_hard_links_writes_nothing(world, monkeypatch) -> None:
    closed(world)
    d = out_dir(world)
    out = d / "population.json"

    def unsupported(*a, **k):
        raise OSError(errno.EPERM, "hard links unsupported")

    monkeypatch.setattr(K.os, "link", unsupported)
    o = population(world, out)
    assert o.code is Code.REFUSED and not out.exists() and not _partials(d)


def test_po07_an_out_that_appears_meanwhile_is_never_overwritten(world, monkeypatch) -> None:
    closed(world)
    d = out_dir(world)
    out = d / "population.json"
    real_link = os.link

    def racer(src, dst, **kw):
        Path(dst).write_bytes(b"someone else's file")
        return real_link(src, dst, **kw)

    monkeypatch.setattr(K.os, "link", racer)
    o = population(world, out)
    assert o.code is Code.REFUSED and out.read_bytes() == b"someone else's file"
    assert not _partials(d)


def test_po08_a_read_back_mismatch_fails_closed(world, monkeypatch) -> None:
    closed(world)
    out = out_dir(world) / "population.json"
    monkeypatch.setattr(K, "read_regular", lambda path, limit: b"not what was written")
    assert population(world, out).code is Code.INTEGRITY


def test_po09_population_while_a_run_holds_the_lock(world) -> None:
    from m14b3b2a_fakes import other_process_holding

    closed(world)
    out = out_dir(world) / "population.json"
    with other_process_holding(world.campaign):
        assert population(world, out).code is Code.OK
    assert out.read_bytes() == b1_bytes(world)


def test_po10_the_manifest_is_read_once_and_given_to_b1_unchanged(world, monkeypatch) -> None:
    closed(world)
    reads, given = [], []
    real_read, real_build = K.read_manifest, K.pop.build_population

    def read(path):
        data = real_read(path)
        reads.append(data)
        return data

    def build(**kw):
        given.append(kw["manifest"])
        return real_build(**kw)

    monkeypatch.setattr(K, "read_manifest", read)
    monkeypatch.setattr(K.pop, "build_population", build)
    assert population(world, out_dir(world) / "p.json").code is Code.OK
    assert len(reads) == 1 and given == reads  # one torn-proof snapshot (atomic replace)


def test_po11_population_before_close_writes_nothing(world) -> None:
    closable(world)
    out = out_dir(world) / "population.json"
    o = population(world, out)
    assert o.code is Code.REFUSED and not out.exists()


def test_po12_population_never_lists_discarded_noncanonical_or_foreign_records(world) -> None:
    ids = closed(world)
    (world.runs / "foreign.json").write_bytes(b"{}")
    out = out_dir(world) / "population.json"
    assert population(world, out).code is Code.OK
    listed = [e["run_id"] for e in json.loads(out.read_bytes())["records"]]
    assert listed == ids


def test_po13_a_duplicate_experimental_unit_never_reaches_a_file(world, monkeypatch) -> None:
    closed(world)

    def dup(**kw):
        raise pop.PopulationError("experimental unit ('x', 0, 0) appears twice")

    monkeypatch.setattr(K.pop, "build_population", dup)
    out = out_dir(world) / "population.json"
    o = population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists() and not _partials(out.parent)


def test_po14_a_partial_file_from_elsewhere_is_never_replaced_and_never_replays(world) -> None:
    from m14b3b2b1_fakes import invoke

    closed(world)
    out = out_dir(world) / "population.json"
    out.write_bytes(b1_bytes(world)[:20])
    assert population(world, out).code is Code.REFUSED
    r = invoke(
        "replay", "--population", str(out), "--runs", str(world.runs), "--out",
        str(out.parent / "r.json"),
    )  # fmt: skip
    assert r.exit_code == 9 and not (out.parent / "r.json").exists()


def test_po15_records_and_manifest_are_unchanged_by_every_population_outcome(world) -> None:
    closed(world)
    snap = {p: p.read_bytes() for p in world.campaign.rglob("*") if p.is_file()}
    d = out_dir(world)
    population(world, d / "a.json")
    population(world, d / "a.json")  # refused repeat
    population(world, world.runs / "inside.json")  # refused location
    assert {p: p.read_bytes() for p in world.campaign.rglob("*") if p.is_file()} == snap


# --- RV-F1 (owner ruling): reconcile never leaves evidence without its event ------------------


def _reconcile(world: CWorld, rid: str, amount: str | None = "0.02"):
    """`campaign reconcile --manifest campaign` through commands.reconcile and the real locked
    Phase-A service (each call a fresh service, as a new process)."""
    from types import SimpleNamespace

    from safeops.experiment.campaign.execution import commands as C
    from tests.test_m14b3b2b2_reconcile_after_close import _service

    prod = SimpleNamespace(phase_a=lambda: _service(world))
    return C.guarded(
        lambda: C.reconcile(
            prod,
            lambda _h: (),
            lambda *_a: True,
            manifest="campaign",
            attempt_id=rid,
            amount_usd=amount,
            unresolved=amount is None,
            source_category="usage_record",
            reference="console-row-1",
        )
    )


def _unreconciled_attempt(world: CWorld) -> str:
    maker = lambda rid, unit: final(generated(world.tmp, TEMPLATE_ID), rid, unit)  # noqa: E731
    world.canonical(maker)
    rid = next(e["reservation_id"] for e in reversed(world.book.events) if e.get("reservation_id"))
    world.book.add(
        EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="unreconciled", cost_usd="0.01"
    )
    world.book.flush()
    return rid


def _tree(world: CWorld) -> dict:
    return {
        str(p.relative_to(world.tmp)): p.read_bytes() if p.is_file() else None
        for p in sorted(world.tmp.rglob("*"))
    }


def _crash_after_evidence(world: CWorld, monkeypatch, rid: str) -> bytes:
    def kill(*_a, **_k):
        raise SimulatedKill("killed after the evidence was retained, before its event")

    monkeypatch.setattr(rc, "append", kill)
    with pytest.raises(SimulatedKill):
        _reconcile(world, rid)
    monkeypatch.undo()
    return (world.campaign / "reconciliations" / f"{rid}.json").read_bytes()


def test_cl14_reconcile_with_a_pending_reservation_is_refused_12_before_any_write(world) -> None:
    rid = _unreconciled_attempt(world)
    world.book.reserve()  # a kill between a later attempt_reserved and its admission
    world.book.flush()
    before = _tree(world)
    o = _reconcile(world, rid)
    assert o.code is Code.REFUSED and "unresolved" in o.lines[0]
    assert _tree(world) == before and not (world.campaign / "reconciliations").exists()


def test_cl15_crash_between_evidence_and_event_then_retry_completes(world, monkeypatch) -> None:
    rid = _unreconciled_attempt(world)
    stored = _crash_after_evidence(world, monkeypatch, rid)
    acc = [e for e in world.events() if e["kind"] == "attempt_accounted"]
    assert [e["accounting"] for e in acc if e["reservation_id"] == rid] == ["unreconciled"]
    assert close(world).code is Code.INTEGRITY  # the orphan blocks close until completed
    o = _reconcile(world, rid)  # the same input; commands.reconcile stamps a new recorded_at
    assert o.code is Code.OK, o.lines
    last = [e for e in world.events() if e.get("reservation_id") == rid][-1]
    assert last["kind"] == "attempt_accounted" and last["accounting"] == "reconciled"
    assert last["at"] == json.loads(stored)["recorded_at"]
    assert (world.campaign / "reconciliations" / f"{rid}.json").read_bytes() == stored
    world.book.reload()
    world.terminate()
    world.book.flush()
    assert close(world).code is Code.OK


def test_cl16_corrupted_retained_evidence_is_refused_16_writing_nothing(world, monkeypatch) -> None:
    rid = _unreconciled_attempt(world)
    _crash_after_evidence(world, monkeypatch, rid)
    p = world.campaign / "reconciliations" / f"{rid}.json"
    os.chmod(p, 0o644)
    p.write_bytes(b'{"format": "corrupt"')
    before = _tree(world)
    o = _reconcile(world, rid)
    assert o.code is Code.INTEGRITY, o.lines
    assert _tree(world) == before


def test_cl17_a_retry_with_a_different_input_is_refused_14_writing_nothing(
    world, monkeypatch
) -> None:
    rid = _unreconciled_attempt(world)
    _crash_after_evidence(world, monkeypatch, rid)
    before = _tree(world)
    o = _reconcile(world, rid, amount="0.05")
    assert o.code is Code.OPERATOR and "differs" in o.lines[0], o.lines
    assert _tree(world) == before
    assert _reconcile(world, rid).code is Code.OK  # the matching input completes it
