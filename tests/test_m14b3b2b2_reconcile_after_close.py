"""M14B-3b-2b-2, F-RC1: `safeops campaign reconcile` after the campaign is closed.

The owner's ruling (M14B-3b-2b-2): "I authorize a narrow F-RC1 fix in this candidate: `campaign
reconcile` refuses with exit 12, before writing anything, once the campaign is closed. Add
regression tests proving the refusal leaves all campaign evidence and records unchanged."

Before the fix, B3a's `reconcile_campaign` retained its write-once evidence and only then appended
`attempt_accounted`, which B1's fold refuses after `campaign_closed`: orphan evidence, and close
and population then failed A19.4's cross-check (INTEGRITY 16) permanently. Now "closed" is B1's
fold (`state.closed`, set only when the fold accepts a `campaign_closed` event, normal or
termination), read inside `PhaseACampaign.reconcile`'s campaign lock (N-8) before anything is
retained or appended. Offline, fabricated evidence only."""

from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from m14b3b2b1_fakes import invoke
from m14b3b2b2_fakes import CWorld, resolve_do_nothing

from safeops.experiment.campaign import oplock
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.execution import closing as K
from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.execution.commands import Code
from safeops.experiment.campaign.manifest import EventKind, parse_manifest
from tests.test_m14b1_population import TEMPLATE_ID, final, generated

OK, REFUSED = 0, 12
CLOSED_MESSAGE = "the campaign is already closed"


def _service(world: CWorld) -> pa.PhaseACampaign:
    """The real Phase-A service over the fabricated campaign. `reconcile` reaches only the
    manifest, the qualification authority and B3a's reconciliation: the runner, provider,
    verifier and environment arguments are never used by it."""

    def unused(*_a, **_k):  # pragma: no cover - reaching it is a test failure
        raise AssertionError("reconcile reached a runner, provider or environment surface")

    return pa.PhaseACampaign(
        campaign_dir=world.campaign,
        qualification_root=world.root,
        conditions=None,
        evidence=unused,
        rate_rows=unused,
        instance=unused,
        verifier=None,
        runner_factory=unused,
        worker_environment=unused,
        agent_factory=unused,
    )


@pytest.fixture
def world(tmp_path, monkeypatch) -> CWorld:
    w = CWorld(tmp_path)
    graph = SimpleNamespace(where=w.where, phase_a=lambda: _service(w))
    monkeypatch.setattr(prod_mod, "production", lambda environ=None: graph)
    return w


def _record(world: CWorld):
    return lambda rid, unit: final(generated(world.tmp, TEMPLATE_ID), rid, unit)


def _unreconciled(world: CWorld) -> str:
    """One finished Phase-A attempt whose accounting is UNRECONCILED (the F-RC1 precondition);
    returns its reservation id."""
    world.canonical(_record(world))
    rid = next(e["reservation_id"] for e in reversed(world.book.events) if e.get("reservation_id"))
    world.book.add(
        EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="unreconciled", cost_usd="0.01"
    )
    return rid


def _close_by_termination(world: CWorld) -> str:
    rid = _unreconciled(world)
    world.terminate()
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    assert world.state().closed["basis"] == "owner_termination"
    return rid


def _close_normally(world: CWorld) -> str:
    rid = _unreconciled(world)
    world.complete_phase_a()
    resolve_do_nothing(world.book)
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    assert world.state().closed["basis"] == "normal_completion"
    return rid


CLOSES = {"normal": _close_normally, "termination": _close_by_termination}


def reconcile_cli(rid: str, *, amount: str | None = "0.02", manifest: str = "campaign"):
    args = ["campaign", "reconcile", "--manifest", manifest, "--attempt", rid]
    args += ["--source-category", "usage_record", "--reference", "console-row-1"]
    args += ["--unresolved"] if amount is None else ["--amount-usd", amount]
    return invoke(*args)


def snapshot(root: Path, *, skip: Path | None = None) -> dict[str, tuple]:
    """Every directory and file under `root`: type, mode and bytes (all campaign evidence, the
    manifest, run records, the qualification and anything else the test tree holds)."""
    out: dict[str, tuple] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in sorted(dirnames + filenames):
            p = Path(dirpath) / name
            if skip is not None and p == skip:
                continue
            info = os.lstat(p)
            rel = str(p.relative_to(root))
            if stat.S_ISREG(info.st_mode):
                out[rel] = ("file", stat.S_IMODE(info.st_mode), p.read_bytes())
            else:
                out[rel] = ("other", stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode))
    return out


# --- 1, 2, 3, 4, 5: refused with 12 before any write, after a normal or a termination close -----


@pytest.mark.parametrize("how", sorted(CLOSES))
@pytest.mark.parametrize("amount", ["0.02", None], ids=["reconciled", "unresolved"])
def test_reconcile_after_close_is_refused_with_12_and_changes_nothing(world, how, amount) -> None:
    rid = CLOSES[how](world)
    before = snapshot(world.tmp)
    r = reconcile_cli(rid, amount=amount)
    assert r.exit_code == REFUSED, r.output
    assert CLOSED_MESSAGE in r.output
    assert snapshot(world.tmp) == before  # every byte, mode and path, the lock file included
    assert not (world.campaign / rc.CAMPAIGN_RECONCILIATIONS).exists()  # no orphan evidence
    kinds = [e["kind"] for e in parse_manifest(world.raw())]
    assert kinds[-1] == EventKind.CAMPAIGN_CLOSED.value and kinds.count("campaign_closed") == 1


# --- 9: repeated calls keep refusing without writes; close and population stay consistent ------


@pytest.mark.parametrize("how", sorted(CLOSES))
def test_repeated_reconcile_after_close_keeps_refusing_and_close_stays_consistent(
    world, how
) -> None:
    rid = CLOSES[how](world)
    before = snapshot(world.tmp)
    for args in ({"amount": "0.02"}, {"amount": None}, {"amount": "0.03"}, {"amount": "0.02"}):
        r = reconcile_cli(rid, **args)
        assert r.exit_code == REFUSED and CLOSED_MESSAGE in r.output, r.output
        assert snapshot(world.tmp) == before
    other = reconcile_cli(str(uuid.uuid4()))  # any attempt id: the closed check comes first
    assert other.exit_code == REFUSED and CLOSED_MESSAGE in other.output
    assert snapshot(world.tmp) == before
    again = K.guarded(lambda: K.close(world.where))  # no A19.4 contradiction was created
    assert again.code is Code.OK and "already closed" in " ".join(again.lines)
    assert snapshot(world.tmp) == before


def test_population_after_a_refused_reconcile_is_written_not_an_integrity_failure(world) -> None:
    """F-RC1's old consequence was INTEGRITY 16 on population; now nothing contradicts it."""
    _close_by_termination(world)
    rid = next(e["reservation_id"] for e in world.events() if e.get("reservation_id"))
    assert reconcile_cli(rid).exit_code == REFUSED
    out_dir = world.tmp / "out"
    out_dir.mkdir()
    o = K.guarded(lambda: K.population(world.where, out_dir / "population.json"))
    assert o.code is Code.OK, o.lines
    assert (out_dir / "population.json").is_file()


# --- 6: a campaign that is not closed reconciles exactly as before -----------------------------


def test_a_campaign_not_closed_reconciles_as_before(world) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    n = len(parse_manifest(world.raw()))
    r = reconcile_cli(rid)
    assert r.exit_code == OK, r.output
    assert (world.campaign / rc.CAMPAIGN_RECONCILIATIONS / f"{rid}.json").is_file()
    events = parse_manifest(world.raw())
    assert len(events) == n + 1
    last = events[-1]
    assert last["kind"] == EventKind.ATTEMPT_ACCOUNTED.value and last["reservation_id"] == rid
    assert last["accounting"] == "reconciled" and last["cost_usd"] == "0.02"
    assert world.state().closed is None


# --- 7: "closed" is B1's fold, not a file heuristic --------------------------------------------


@pytest.mark.parametrize(
    "decoy", ["closed", "campaign_closed", "population.json", "close.json", ".closed"]
)
def test_close_looking_files_do_not_make_an_open_campaign_closed(world, decoy) -> None:
    rid = _unreconciled(world)
    world.book.flush()
    (world.campaign / decoy).write_bytes(b'{"kind": "campaign_closed"}\n')
    r = reconcile_cli(rid)
    assert r.exit_code == OK, r.output
    assert parse_manifest(world.raw())[-1]["kind"] == EventKind.ATTEMPT_ACCOUNTED.value


def test_the_refusal_follows_b1s_folded_state(world, monkeypatch) -> None:
    """On an open manifest, a fold result that says closed is refused; on a closed manifest, a
    fold result that says open is not refused by the closed check (B1's append then refuses, as
    before the fix). The decision is the fold's `closed`, nothing else."""
    rid = _unreconciled(world)
    world.book.flush()
    real = st.load

    def says_closed(raw, **kw):
        s = real(raw, **kw)
        s.closed = {"kind": "campaign_closed", "basis": "normal_completion"}
        return s

    monkeypatch.setattr(rc, "load", says_closed)
    before = snapshot(world.tmp)
    r = reconcile_cli(rid)
    assert r.exit_code == REFUSED and CLOSED_MESSAGE in r.output
    assert snapshot(world.tmp) == before

    def says_open(raw, **kw):
        s = real(raw, **kw)
        s.closed = None
        return s

    monkeypatch.setattr(rc, "load", real)
    world.terminate()
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    monkeypatch.setattr(rc, "load", says_open)
    r = reconcile_cli(rid)
    assert r.exit_code == REFUSED and CLOSED_MESSAGE not in r.output  # B1 refused the event


# --- 8: the check runs inside the campaign lock, before any write ------------------------------


@pytest.mark.parametrize("how", sorted(CLOSES))
def test_the_closed_check_runs_under_the_campaign_lock_before_any_write(
    world, how, monkeypatch
) -> None:
    rid = CLOSES[how](world)
    lock = oplock.campaign_lock_path(world.campaign)
    before = snapshot(world.tmp)
    seen: list[tuple] = []
    real = st.load

    def spy(raw, **kw):
        seen.append(oplock.held())
        assert snapshot(world.tmp, skip=lock) == before  # nothing written before the check
        return real(raw, **kw)

    def no_retain(*_a, **_k):
        raise AssertionError("reconciliation evidence retained after close")

    def no_append(*_a, **_k):
        raise AssertionError("manifest append attempted after close")

    monkeypatch.setattr(rc, "load", spy)
    monkeypatch.setattr(rc, "retain", no_retain)
    monkeypatch.setattr(rc, "append", no_append)
    r = reconcile_cli(rid)
    assert r.exit_code == REFUSED and CLOSED_MESSAGE in r.output, r.output
    assert seen == [((oplock.CAMPAIGN, lock),)]  # the campaign lock, outermost and only
    assert not lock.exists()
    assert snapshot(world.tmp) == before


def test_reconcile_campaign_itself_refuses_a_closed_manifest_before_any_effect(world) -> None:
    """B3a's function directly (the CLI reaches it only through the locked service)."""
    rid = _close_by_termination(world)
    rec = rc.Reconciliation(
        attempt_id=rid,
        role=rc.ReconciliationRole.PHASE_A,
        result=rc.ReconciliationResult.RECONCILED,
        amount_usd="0.02",
        source_category="billing_record",
        reference="offline billing reference",
        recorded_at="2027-01-11T00:00:00Z",
    )
    before = snapshot(world.tmp)
    with pytest.raises(rc.ReconciliationError, match=CLOSED_MESSAGE):
        rc.reconcile_campaign(
            world.manifest,
            world.raw(),
            rec,
            campaign_dir=world.campaign,
            qualification_run_ids=frozenset({world.qrid}),
        )
    assert snapshot(world.tmp) == before


def test_a_qualification_reconciliation_after_close_is_refused_and_writes_nothing(world) -> None:
    """Opening required every qualification attempt RECONCILED (A19.1), so after the campaign's
    close a qualification reconciliation has no UNRECONCILED attempt to reconcile: B3a refuses it
    (a ReconciliationError: REFUSED 12) before retaining anything."""
    _close_by_termination(world)
    anchor = parse_manifest(world.raw())[0]["freeze_sha256"]
    loaded = q.read(q.qualification_dir(world.root, anchor))
    aid = next(iter(loaded.state.attempts))
    rec = rc.Reconciliation(
        attempt_id=aid,
        role=rc.ReconciliationRole.QUALIFICATION,
        result=rc.ReconciliationResult.RECONCILED,
        amount_usd="0.02",
        source_category="billing_record",
        reference="offline billing reference",
        recorded_at="2027-01-11T00:00:00Z",
    )
    before = snapshot(world.tmp)
    with pytest.raises(rc.ReconciliationError):
        rc.reconcile_qualification(loaded, rec)
    assert snapshot(world.tmp) == before
