"""M14B-4a-1, QRRF1-R2: `safeops campaign qualify` abandons a pending, never-admitted qualification
reservation from the retained manifest alone, then exits 14 for the operator.

The owner's ruling (M14B-4a-1, QRRF1-R2), word for word: "Owner ruling for M14B-4a-1 (QRRF1-R2),
superseding the route in QRRF1-R1: when `safeops campaign qualify` finds a pending RESERVED
qualification attempt with no admission event, it abandons that reservation through the existing
`qualification.abandon`, using only durable ledger state, before any credential refresh, C1–C4
step, live admission input or provider/cluster contact. It records nothing else and exits 14 with
operator text saying to reconcile any UNRECONCILED attempt and rerun `qualify`. It never continues
into live work in the same invocation. Real attempts keep the QR-N1 order unchanged. The change is
limited to `commands.qualify`; `qualify.py`, admission and the qualification fold stay unchanged,
and lock use must follow N-8. Before implementing, confirm against Decision 0047 that abandoning a
never-admitted qualification reservation is permitted and correctly counted, the same way A3 treats
Phase A; if 0047 does not settle that, stop with OWNER DECISION REQUIRED. Add CLI-level regression
tests and crash rows for the full sequence: B reserved, A unreconciled, `qualify` abandons B and
exits 14, A reconciles, `qualify` reruns normally. QRRF1-R1 stays recorded as superseded. CR-N1 (no
live-free recover command for `campaign run`) is carried to the whole-project review. Append the
prepared `s30/89-b4-handover-addendum.md` to the B4 handover, updated for this ruling. This owner
ruling does not amend Decision 0047."

The first test is the reviewer's QRRF1-R1 reproduction (probes D1/D1b), carried to the ruling's full
sequence through the real Typer CLI. Every live step is a recording spy: the pre-qualification
refresh (it reports a problem, so a flow that reaches it stops there as after-effect OPERATOR), the
M11C harness (C1-C4 and the CLI's family-state reads), the evidence document, checkout
observations, admission inputs, `attempt()`, `reserve`, `admit` and required-STOP recording. Crash
rows QRA-C1..QRA-C6 (87-qr-rv1-crash-matrix.md in the B4a evidence). Offline, fabricated state only.
"""

from __future__ import annotations

import contextlib

import pytest
from m14b3b2a_fakes import other_process_holding
from m14b3b2b1_fakes import ProdWorld, ident, invoke

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import oplock
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.execution import commands as C
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.execution import qualify as qs
from safeops.experiment.campaign.manifest import Accounting, ReviewDisposition
from tests.test_m14b3b2b2_reconcile_after_close import snapshot

OK, REFUSED, STOP, OPERATOR, INTEGRITY = 0, 12, 13, 14, 16
B, BR = ident(7201), ident(7202)
NEXT = (
    "next: reconcile any UNRECONCILED qualification attempt (`safeops campaign reconcile"
    " --manifest qualification`), then run `safeops campaign qualify` again"
)


class Kill(BaseException):
    """A process kill (not an Exception: nothing classifies or catches it)."""


@pytest.fixture
def world(tmp_path, monkeypatch) -> ProdWorld:
    return ProdWorld(tmp_path, monkeypatch)


class Live:
    """Recording spies for every live step `qualify` can reach. The refresh reports a problem, so
    a flow that reaches it stops there (after-effect OPERATOR) without any further step."""

    def __init__(self, monkeypatch) -> None:
        self.calls: list[str] = []
        self.refresh_problems: tuple = ("spy: refresh reached",)
        self.harness_fail = False
        live = self
        import safeops.cli as cli

        class Refresh:
            def run(self_):
                live.calls.append("refresh")
                return live.refresh_problems

        monkeypatch.setattr(prod_mod.Production, "refresh", lambda self: Refresh())
        monkeypatch.setattr(cli, "_campaign_harness", self.harness)

        def record(name, original, result=None, raises=None):
            """Recording once armed (after the fixture state is built); before that the original
            runs, so the state builders keep using the real B3a operations."""

            def spy(*a, **k):
                if not live.armed:
                    return original(*a, **k)
                live.calls.append(name)
                if raises is not None:
                    raise raises
                return result

            return spy

        self.armed = False
        self.orig = {
            "attempt": qs.QualificationService.attempt,
            "inputs": qs.QualificationService._admission_inputs,
            "evidence": prod_mod.Evidence.__call__,
            "checkout": prod_mod.CheckoutFeed.fresh,
            "reserve": q.reserve,
            "admit": q.admit,
            "record_required_stop": q.record_required_stop,
            "abandon": q.abandon,
        }
        o = self.orig
        stop_here = q.QualificationRefused("spy: stopped before admission")
        monkeypatch.setattr(qs.QualificationService, "attempt",
                            record("attempt", o["attempt"], raises=stop_here))  # fmt: skip
        monkeypatch.setattr(qs.QualificationService, "_admission_inputs",
                            record("inputs", o["inputs"]))  # fmt: skip
        monkeypatch.setattr(prod_mod.Evidence, "__call__", record("evidence", o["evidence"]))
        monkeypatch.setattr(prod_mod.CheckoutFeed, "fresh", record("checkout", o["checkout"]))
        monkeypatch.setattr(q, "reserve", record("reserve", o["reserve"], raises=stop_here))
        monkeypatch.setattr(q, "admit", record("admit", o["admit"], raises=stop_here))

        def required(*a, **k):
            if live.armed:
                live.calls.append("record_required_stop")
            return o["record_required_stop"](*a, **k)

        monkeypatch.setattr(q, "record_required_stop", required)

    def arm(self) -> None:
        self.armed = True

    def harness(self):
        live = self
        live.calls.append("harness")

        class Preflight:
            outcome, detail = "pass", "ok"

        class Family:
            def __init__(self, family):
                self.outcome, self.stopped_at = "qualified", None

        class Harness:
            def global_preflight(self_):
                live.calls.append("preflight")
                return Preflight()

            def run_family(self_, family, preflight):
                live.calls.append(family)
                return Family(family)

            def infrastructure_id(self_):  # pragma: no cover - only the attempt reads families
                live.calls.append("families")
                raise AssertionError("family state read")

        return Harness()


@pytest.fixture
def live(monkeypatch) -> Live:
    return Live(monkeypatch)


def a_unreconciled_then_b_reserved(world, accounting=Accounting.UNRECONCILED, cost="0.02"):
    """A started, failed and accounted (UNRECONCILED, PARTIAL 0.02 by default), its STOP resumed;
    then B reserved and left with no admission event (a kill between reservation and admission)."""
    loaded = world.q_open()
    loaded, a1, r1 = world.q_started(loaded)
    loaded = world.q_outcome(loaded, r1, ok=False)
    loaded = world.q_account(loaded, a1, accounting, cost)
    loaded = q.record_required_stop(loaded, at=world.at())
    loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.RESUME,
        note="offline",
        at=world.at(),
    )
    loaded = q.reserve(loaded, attempt_id=B, run_id=BR, at=world.at())
    pending = loaded.state.pending()
    assert (pending.attempt_id, pending.stage) == (B, q.QStage.RESERVED)
    assert not [e for e in q.parse(loaded.raw) if e.get("attempt_id") == B and e["kind"] in (
        q.QEventKind.ACCEPTED.value, q.QEventKind.REFUSED.value)]  # fmt: skip
    return loaded, a1


def qraw(loaded) -> bytes:
    return q.read(loaded.qdir).raw


def kinds_for(loaded, aid) -> list[str]:
    return [e["kind"] for e in q.parse(qraw(loaded)) if e.get("attempt_id") == aid]


def data(world) -> dict:
    return snapshot(world.repo / "data")


def qualify_cli():
    return invoke("campaign", "qualify")


def reconcile_cli(aid, amount="0.05"):
    return invoke("campaign", "reconcile", "--manifest", "qualification", "--attempt", aid,
                  "--source-category", "usage_record", "--reference", "console-1",
                  "--amount-usd", amount)  # fmt: skip


def no_locks(world) -> bool:
    return (
        oplock.held() == ()
        and not oplock.campaign_lock_path(world.campaign).exists()
        and not oplock.qualification_lock_path(world.root).exists()
    )


def assert_only_the_abandon_was_appended(before: bytes, after: bytes, aid: str) -> None:
    assert after.startswith(before)
    added = q.parse(after)[len(q.parse(before)) :]
    assert [(e["kind"], e["attempt_id"]) for e in added] == [(q.QEventKind.ABANDONED.value, aid)]


QR_N1 = ["refresh", "harness", "preflight", "C1", "C2", "C3", "C4", "attempt"]


# --- the ruling's full sequence ----------------------------------------------------------------


def test_qra_s1_full_sequence_abandon_14_then_reconcile_then_qualify_follows_qr_n1(world, live):
    loaded, a1 = a_unreconciled_then_b_reserved(world)
    live.arm()
    before_data, before_raw = data(world), qraw(loaded)
    started = loaded.state.started
    # 1. qualify finds B RESERVED with no admission event: abandons it, exits 14, nothing live
    r = qualify_cli()
    assert r.exit_code == OPERATOR, r.output
    assert f"abandoned qualification reservation {B}" in r.output
    assert f"UNRECONCILED qualification attempts: {a1}" in r.output
    assert NEXT in r.output
    assert live.calls == []
    assert no_locks(world)
    after = q.read(loaded.qdir)
    assert_only_the_abandon_was_appended(before_raw, after.raw, B)
    assert after.state.pending() is None and after.state.attempts[B].stage is q.QStage.ABANDONED
    assert after.state.started == started  # an abandoned reservation is not an attempt (A3, A18.5)
    assert after.state.required_stops == [] and not after.state.unresolved
    changed = {
        k
        for k in before_data.keys() | data(world).keys()
        if before_data.get(k) != data(world).get(k)
    }
    assert changed == {str(q.read(loaded.qdir).manifest.relative_to(world.repo / "data"))}
    # 2. A reconciles under QRR-F1 (no other attempt is pending now)
    r = reconcile_cli(a1)
    assert r.exit_code == OK, r.output
    assert q.read(loaded.qdir).state.attempts[a1].accounting is Accounting.RECONCILED
    assert live.calls == []
    # 3. a later, separate qualify follows QR-N1: refresh, C1-C4, then the attempt
    live.refresh_problems = ()
    r = qualify_cli()
    assert live.calls == QR_N1, live.calls
    assert r.exit_code == OPERATOR  # the attempt spy refused after the refresh acted (F-02)
    assert kinds_for(loaded, B).count(q.QEventKind.ABANDONED.value) == 1


def test_qra_s2_with_a_reconciled_the_reservation_is_abandoned_the_same_way(world, live):
    loaded, a1 = a_unreconciled_then_b_reserved(world, Accounting.RECONCILED, "0.05")
    live.arm()
    before = qraw(loaded)
    out = C.guarded(
        lambda: C.qualify(prod_mod.production(), live.harness, lambda c: (), lambda *a: True)
    )
    assert out.code is C.Code.OPERATOR
    assert out.lines[0].startswith(f"abandoned qualification reservation {B}:")
    assert out.lines[1:] == ("UNRECONCILED qualification attempts: none", NEXT)
    assert live.calls == [] and no_locks(world)
    assert_only_the_abandon_was_appended(before, qraw(loaded), B)


def test_qra_s3_the_abandon_runs_under_the_campaign_then_the_qualification_lock(
    world, live, monkeypatch
):
    loaded, _a1 = a_unreconciled_then_b_reserved(world)
    live.arm()
    held = []
    real = q.abandon

    def spy(loaded_, *, at):
        held.append(oplock.held())
        return real(loaded_, at=at)

    monkeypatch.setattr(q, "abandon", spy)
    assert qualify_cli().exit_code == OPERATOR
    assert held == [(
        (oplock.CAMPAIGN, oplock.campaign_lock_path(world.campaign)),
        (oplock.QUALIFICATION, oplock.qualification_lock_path(world.root)),
    )]  # fmt: skip
    assert no_locks(world)


def test_qra_s4_without_a_pending_reservation_qualify_keeps_the_qr_n1_order(world, live):
    loaded = world.qualification_failed()
    loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.RESUME,
        note="offline",
        at=world.at(),
    )
    live.arm()
    before = qraw(loaded)
    live.refresh_problems = ()
    r = qualify_cli()
    assert live.calls == QR_N1, live.calls
    assert r.exit_code == OPERATOR
    assert qraw(loaded) == before  # no abandon (and the attempt spy wrote nothing)


def test_qra_s5_an_accepted_pending_attempt_stays_recovers_existing_abandon(world, live):
    """Unchanged behaviour: a pending ACCEPTED attempt (a retained admission event) is abandoned by
    `recover()` (A3) and the flow continues in QR-N1 order; the new branch is for RESERVED only."""
    loaded = world.q_open()
    loaded = q.reserve(loaded, attempt_id=B, run_id=BR, at=world.at())
    seq = len(q.parse(loaded.raw))
    raw = q._publish(
        loaded.manifest,
        loaded.raw,
        [q.make_event(q.QEventKind.ACCEPTED, seq, world.at(), attempt_id=B)],
    )
    assert q.load(raw).pending().stage is q.QStage.ACCEPTED
    live.arm()
    r = qualify_cli()
    assert live.calls == ["refresh"] and r.exit_code == OPERATOR
    assert kinds_for(loaded, B)[-1] == q.QEventKind.ABANDONED.value
    assert f"abandoned qualification reservation {B}" not in r.output


# --- crash rows ---------------------------------------------------------------------------------


def test_qra_c1_a_kill_before_the_abandon_publication_leaves_b_reserved_and_a_retry_abandons_once(
    world, live, monkeypatch
):
    loaded, _a1 = a_unreconciled_then_b_reserved(world)
    live.arm()
    before = qraw(loaded)
    real = q.abandon
    with monkeypatch.context() as m:
        m.setattr(q, "abandon", lambda *a, **k: (_ for _ in ()).throw(Kill("before publication")))
        with pytest.raises(Kill):
            C.qualify(prod_mod.production(), live.harness, lambda c: (), lambda *a: True)
    assert qraw(loaded) == before and no_locks(world)
    assert q.read(loaded.qdir).state.pending().stage is q.QStage.RESERVED
    assert q.abandon is real
    assert qualify_cli().exit_code == OPERATOR
    assert_only_the_abandon_was_appended(before, qraw(loaded), B)
    assert live.calls == []


def test_qra_c2_a_kill_after_the_abandon_publication_is_never_repeated(world, live, monkeypatch):
    loaded, _a1 = a_unreconciled_then_b_reserved(world)
    live.arm()
    before = qraw(loaded)
    real = q.abandon

    def published_then_killed(*a, **k):
        real(*a, **k)
        raise Kill("after publication")

    with monkeypatch.context() as m:
        m.setattr(q, "abandon", published_then_killed)
        with pytest.raises(Kill):
            C.qualify(prod_mod.production(), live.harness, lambda c: (), lambda *a: True)
    assert_only_the_abandon_was_appended(before, qraw(loaded), B)
    assert no_locks(world)
    r = qualify_cli()  # nothing pending now: the normal order, which stops at the refresh spy
    assert live.calls == ["refresh"] and r.exit_code == OPERATOR
    assert_only_the_abandon_was_appended(before, qraw(loaded), B)


def test_qra_c3_another_process_holding_the_lock_before_the_abandon_refuses_12_writing_nothing(
    world, live, monkeypatch
):
    loaded, _a1 = a_unreconciled_then_b_reserved(world)
    live.arm()
    before = qraw(loaded)
    stack = contextlib.ExitStack()
    real_recover = qs.QualificationService.recover

    def recover_then_another_process_locks(self):
        out = real_recover(self)
        stack.enter_context(other_process_holding(world.campaign, world.root))
        return out

    with stack, monkeypatch.context() as m:
        m.setattr(qs.QualificationService, "recover", recover_then_another_process_locks)
        r = qualify_cli()
        assert r.exit_code == REFUSED, r.output
        assert "OperationLocked" in r.output
        assert qraw(loaded) == before
    assert live.calls == []
    assert qualify_cli().exit_code == OPERATOR  # once released, the retry abandons
    assert_only_the_abandon_was_appended(before, qraw(loaded), B)


def test_qra_c4_a_reservation_changed_before_the_locked_abandon_is_never_abandoned(
    world, live, monkeypatch
):
    """Between `recover()` and the abandon operation another process abandons B and reserves C.
    The abandon re-reads under its own locks, names B only, and refuses 12 writing nothing: C is
    never abandoned on B's behalf."""
    loaded, _a1 = a_unreconciled_then_b_reserved(world)
    live.arm()
    other = ident(7301)
    real_recover = qs.QualificationService.recover
    real_abandon, real_reserve = live.orig["abandon"], live.orig["reserve"]

    def recover_then_another_process_acts(self):
        out = real_recover(self)
        cur = real_abandon(q.read(loaded.qdir), at=world.at())
        real_reserve(cur, attempt_id=other, run_id=ident(7302), at=world.at())
        return out

    monkeypatch.setattr(qs.QualificationService, "recover", recover_then_another_process_acts)
    r = qualify_cli()
    assert r.exit_code == REFUSED, r.output
    assert f"the pending qualification reservation {B} changed" in r.output
    state = q.read(loaded.qdir).state
    assert state.pending().attempt_id == other and state.pending().stage is q.QStage.RESERVED
    assert kinds_for(loaded, B).count(q.QEventKind.ABANDONED.value) == 1
    assert kinds_for(loaded, other) == [q.QEventKind.RESERVED.value]
    assert live.calls == [] and no_locks(world)


def test_qra_c5_a_failed_directory_sync_after_publication_is_16_and_never_repeated(
    world, live, monkeypatch
):
    loaded, _a1 = a_unreconciled_then_b_reserved(world)
    live.arm()
    before = qraw(loaded)

    def fail_sync(_path):
        raise OSError("synthetic directory fsync failure")

    with monkeypatch.context() as m:
        m.setattr(mf, "_sync_directory", fail_sync)
        r = qualify_cli()
    assert r.exit_code == INTEGRITY, r.output
    assert_only_the_abandon_was_appended(before, qraw(loaded), B)  # published; durability uncertain
    assert no_locks(world)
    r = qualify_cli()
    assert live.calls == ["refresh"] and r.exit_code == OPERATOR
    assert_only_the_abandon_was_appended(before, qraw(loaded), B)


def test_qra_c6_a_stop_held_beside_the_reservation_is_reviewed_first_then_b_is_abandoned(
    world, live
):
    """Precedence. A STOP retained while B was reserved (here an overrun accounting of A recorded
    through the library, which QRR-F1 now refuses on the CLI) is reported as STOP 13 and nothing is
    written; abandoning first would skip it. After the owner's `resume`, qualify abandons B (14)."""
    loaded, a1 = a_unreconciled_then_b_reserved(world)
    loaded = q.record_accounting(
        q.read(loaded.qdir),
        attempt_id=a1,
        accounting=Accounting.RECONCILED,
        cost_usd="0.30",
        at=world.at(),
    )
    loaded = q.record_required_stop(loaded, at=world.at())
    stop = max(loaded.state.unresolved)
    live.arm()
    before = qraw(loaded)
    r = qualify_cli()
    assert r.exit_code == STOP, r.output
    assert qraw(loaded) == before and live.calls == []
    r = invoke("campaign", "review", "--manifest", "qualification", "--stop", str(stop),
               "--disposition", "resume", "--note", "offline")  # fmt: skip
    assert r.exit_code == OK, r.output
    mid = qraw(loaded)
    r = qualify_cli()
    assert r.exit_code == OPERATOR, r.output
    assert "UNRECONCILED qualification attempts: none" in r.output
    assert_only_the_abandon_was_appended(mid, qraw(loaded), B)
    assert live.calls == []
