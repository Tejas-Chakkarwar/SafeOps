"""M14B-3b-2b-2: campaign close through B1's fold, unchanged (decision 0047 A15.6, A15.7, A15.11,
A17.2, A19.4, A19.9; the B3b-2b handovers' frozen close semantics).

Every planned position, the do-nothing block included, must be canonical or terminally missing,
unless the owner terminated. There is no Phase-A-only close and no artificial M14B-4 gate: a
normal close is refused now only because B1's fold finds the do-nothing positions unresolved, and
the B1-only do-nothing fixture shows the identical close code succeeding once they are resolved.
Offline: no provider, no cluster."""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import pytest
from m14b3b2b2_fakes import DN, PA, CWorld, resolve_do_nothing

from safeops.experiment.campaign import oplock
from safeops.experiment.campaign.execution import closing as K
from safeops.experiment.campaign.execution.commands import Code
from safeops.experiment.campaign.schedule import Role


@pytest.fixture
def world(tmp_path) -> CWorld:
    return CWorld(tmp_path)


def closed_events(world: CWorld) -> list[dict]:
    return [e for e in world.events() if e["kind"] == "campaign_closed"]


def assert_refused_unchanged(world: CWorld, before: bytes, outcome, *, words: str) -> None:
    assert outcome.code is Code.REFUSED, outcome
    assert world.raw() == before
    assert words in " ".join(outcome.lines), outcome.lines


# --- the B1 fold decides; nothing else does --------------------------------------------------


def test_phase_a_complete_close_is_refused_by_b1s_fold_only(world) -> None:
    """All 250 Phase-A positions canonical: B1's next() is RESERVE (do-nothing 0), and B1's fold
    refuses a normal completion while the 50 do-nothing positions are unresolved."""
    world.complete_phase_a()
    world.book.flush()
    s = world.state()
    assert s.unresolved(Role.PHASE_A) == [] and s.unresolved(Role.DO_NOTHING) == list(range(50))
    assert s.next().action.value == "reserve" and s.next().position.role is Role.DO_NOTHING
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words="close of an incomplete schedule")
    assert "'do_nothing': [0, 1, 2" in " ".join(out.lines)
    assert "B1's fold refuses the close" in out.lines[0]
    assert closed_events(world) == []


def test_dn_fixture_same_close_code_succeeds_once_every_position_is_resolved(world) -> None:
    world.complete_phase_a()
    resolve_do_nothing(world.book)
    world.book.flush()
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert out.code is Code.OK, out
    (closed,) = closed_events(world)
    assert world.raw().startswith(before) and len(world.events()) == len(before.splitlines()) + 1
    assert closed["basis"] == "normal_completion" and closed["termination_review_seq"] is None
    assert closed["phase_a_canonical"] == 250 and closed["do_nothing_canonical"] == 50
    assert closed["phase_a_unresolved"] == [] and closed["do_nothing_unresolved"] == []
    assert world.state().closed == closed
    assert "normal_completion" in " ".join(out.lines)


def test_dn_fixture_with_terminally_missing_do_nothing_units_closes_normally(world) -> None:
    world.complete_phase_a()
    resolve_do_nothing(world.book, leave_missing=(3, 49))
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    (closed,) = closed_events(world)
    assert closed["basis"] == "normal_completion"
    assert closed["do_nothing_terminally_missing"] == [3, 49]
    assert closed["do_nothing_canonical"] == 48


@pytest.mark.parametrize("resolved", [0, 1, 49])
def test_a_partly_resolved_do_nothing_block_is_refused(world, resolved) -> None:
    world.complete_phase_a()
    resolve_do_nothing(world.book, upto=resolved)
    world.book.flush()
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words="close of an incomplete schedule")
    assert f"'do_nothing': [{resolved}" in " ".join(out.lines)


def test_the_dn_fixture_cannot_enable_a_phase_a_only_close(world) -> None:
    """Resolving do-nothing positions never substitutes for Phase-A ones: the schedule is B1's,
    in its frozen order, so with Phase A incomplete the next position is never do-nothing and the
    fold refuses a normal close of the incomplete Phase A."""
    world.canonical()
    world.book.flush()
    assert world.state().next().position.role is Role.PHASE_A
    with pytest.raises(AssertionError):
        resolve_do_nothing(world.book, upto=1)  # B1 offers no do-nothing position yet
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words="close of an incomplete schedule")
    assert "'phase_a': [1, 2" in " ".join(out.lines)


def test_close_before_any_attempt_is_refused(world) -> None:
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words="close of an incomplete schedule")


# --- termination (A15.6, A15.7, A17.2) ------------------------------------------------------


def test_termination_close_needs_no_complete_schedule(world) -> None:
    world.canonical()
    stop, review = world.terminate()
    world.book.flush()
    out = K.guarded(lambda: K.close(world.where))
    assert out.code is Code.OK, out
    (closed,) = closed_events(world)
    assert closed["basis"] == "owner_termination" and closed["termination_review_seq"] == review
    assert closed["phase_a_canonical"] == 1
    assert closed["phase_a_unresolved"] == list(range(1, 250))
    assert closed["do_nothing_unresolved"] == list(range(50))
    assert "owner_termination" in " ".join(out.lines)


def test_termination_with_another_unresolved_stop_is_refused_until_it_is_terminated(world) -> None:
    world.canonical()
    first = world.book.stop("admission_or_budget")
    second = world.book.stop("freeze_or_provenance_mismatch")
    world.book.review(first, "terminate", note="terminate the first")
    world.book.flush()
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words=f"STOP {second} awaits its owner review")
    world.book.reload()
    review = world.book.review(second, "terminate", note="terminate the second")
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    (closed,) = closed_events(world)
    assert closed["basis"] == "owner_termination"
    assert closed["termination_review_seq"] == review - 1  # the FIRST terminate began it


def test_a_resume_is_never_standing_permission_to_close(world) -> None:
    world.canonical()
    stop = world.book.stop("admission_or_budget")
    world.book.review(stop, "resume", note="resume")
    world.book.flush()
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words="close of an incomplete schedule")


def test_an_unreviewed_stop_refuses_close(world) -> None:
    world.canonical()
    stop = world.book.stop("admission_or_budget")
    world.book.flush()
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words=f"STOP {stop} awaits its owner review")


def test_a_pending_reservation_refuses_close_even_after_termination(world) -> None:
    rid = world.book.reserve()
    world.book.admit(rid)
    world.book.start(rid)
    world.book.flush()
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words="is unresolved")


def test_an_outstanding_rebuild_obligation_refuses_a_normal_close(world) -> None:
    for _ in range(249):
        world.canonical()
    rid = world.book.reserve()
    world.book.admit(rid)
    world.book.start(rid)
    world.book.complete(rid, reset=False)  # canonical, and a rebuild obligation (0047 §6.4)
    world.book.flush()
    assert world.state().obligation is not None
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert_refused_unchanged(world, before, out, words="rebuild obligation")


def test_a_termination_may_close_with_an_obligation_outstanding(world) -> None:
    rid = world.book.reserve()
    world.book.admit(rid)
    world.book.start(rid)
    world.book.complete(rid, reset=False)
    world.terminate()
    world.book.flush()
    assert world.state().obligation is not None
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    assert closed_events(world)[0]["basis"] == "owner_termination"


def test_a_pending_reattempt_authorization_refuses_close(world) -> None:
    book = world.book
    book.attempt("no_record", reason="writer_failure", entered=True)
    stop = book.stop("post_agent_unretryable", trigger=book.last, role="phase_a", position=0)
    book.review(stop, "resume", "reattempt_same_unit", note="reattempt")
    book.flush()
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert out.code is Code.REFUSED and world.raw() == before


# --- repeat, evidence and authority ---------------------------------------------------------


def test_a_repeated_close_is_idempotent_and_writes_nothing(world) -> None:
    world.canonical()
    world.terminate()
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    after = world.raw()
    again = K.guarded(lambda: K.close(world.where))
    assert again.code is Code.OK and world.raw() == after
    assert "already closed" in " ".join(again.lines)
    assert len(closed_events(world)) == 1


def test_the_close_event_states_exactly_the_logs_own_values(world) -> None:
    world.canonical()
    world.canonical()
    stop, review = world.terminate()
    world.book.flush()
    K.CampaignClose(campaign_dir=world.campaign, qualification_root=world.root).close()
    (closed,) = closed_events(world)
    s = world.state()
    assert {k: closed[k] for k in closed if k not in ("format", "format_version", "seq", "at")} == {
        "kind": "campaign_closed",
        "basis": "owner_termination",
        "termination_review_seq": review,
        "phase_a_canonical": 2,
        "phase_a_terminally_missing": [],
        "phase_a_unresolved": list(range(2, 250)),
        "do_nothing_canonical": 0,
        "do_nothing_terminally_missing": [],
        "do_nothing_unresolved": list(range(50)),
    }
    assert s.closed["seq"] == len(world.events()) - 1


def test_a_reconciliation_problem_fails_close_closed_as_integrity(world) -> None:
    world.canonical()
    world.terminate()
    world.book.flush()
    rdir = world.campaign / "reconciliations"
    rdir.mkdir()
    (rdir / "stray.txt").write_text("foreign")
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert out.code is Code.INTEGRITY and world.raw() == before
    assert "reconciliation_foreign_file" in " ".join(out.lines)


def test_an_invalid_manifest_is_an_integrity_failure(world) -> None:
    world.canonical()
    world.book.flush()
    world.manifest.write_bytes(world.raw() + b'{"torn": ')
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert out.code is Code.INTEGRITY and world.raw() == before


def test_without_qualification_authority_close_is_refused(world) -> None:
    world.canonical()
    world.terminate()
    world.book.flush()
    shutil.rmtree(world.root)
    before = world.raw()
    out = K.guarded(lambda: K.close(world.where))
    assert out.code is Code.REFUSED and world.raw() == before
    assert "no qualification authority" in " ".join(out.lines)


def test_without_a_campaign_close_is_refused_and_creates_nothing(tmp_path) -> None:
    where = SimpleNamespace(
        campaign_dir=tmp_path / "data" / "campaign" / "m14",
        qualification_root=tmp_path / "data" / "qualification" / "m14",
        repo_root=tmp_path,
    )
    out = K.guarded(lambda: K.close(where))
    assert out.code is Code.REFUSED
    assert "open the campaign first" in " ".join(out.lines)
    assert list(tmp_path.iterdir()) == []


def test_close_holds_the_campaign_lock_outermost(world, monkeypatch) -> None:
    world.canonical()
    world.terminate()
    world.book.flush()
    seen = []
    real = K.st.append

    def spy(*a, **k):
        seen.append(oplock.held())
        return real(*a, **k)

    monkeypatch.setattr(K.st, "append", spy)
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    assert seen == [((oplock.CAMPAIGN, oplock.campaign_lock_path(world.campaign)),)]
    assert oplock.held() == ()
    assert not oplock.campaign_lock_path(world.campaign).exists()


def test_close_never_opens_a_record_or_writes_another_file(world) -> None:
    world.complete_phase_a()
    resolve_do_nothing(world.book)
    world.book.flush()
    files = sorted(p for p in world.tmp.rglob("*") if p.is_file())
    before = {p: p.read_bytes() for p in files}
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    after = sorted(p for p in world.tmp.rglob("*") if p.is_file())
    assert after == files
    changed = [p for p in files if p.read_bytes() != before[p]]
    assert changed == [world.manifest]


def test_the_planned_block_sizes_are_b1s(world) -> None:
    assert len(PA) == 250 and len(DN) == 50
    assert json.loads(world.raw().splitlines()[0])["kind"] == "campaign_opened"


def test_close_reports_b1s_next_action_on_refusal(world) -> None:
    world.complete_phase_a()
    world.book.flush()
    out = K.guarded(lambda: K.close(world.where))
    assert "B1 next: reserve" in " ".join(out.lines)


def test_the_cli_closes_through_the_same_code(world, monkeypatch) -> None:
    from m14b3b2b1_fakes import invoke

    from safeops.experiment.campaign.execution import production as prod_mod

    monkeypatch.setattr(
        prod_mod,
        "locations",
        lambda: SimpleNamespace(
            campaign_dir=world.campaign,
            qualification_root=world.root,
            repo_root=world.repo,
            manifest_path=world.manifest,
        ),
    )
    world.complete_phase_a()
    world.book.flush()
    r = invoke("campaign", "close")
    assert r.exit_code == 12, r.output
    assert "close of an incomplete schedule" in r.output
    resolve_do_nothing(world.book)
    world.book.flush()
    r = invoke("campaign", "close")
    assert r.exit_code == 0, r.output
    r = invoke("campaign", "close")
    assert r.exit_code == 0 and "already closed" in r.output


def test_lock_contention_is_refused_with_nothing_written(world) -> None:
    from m14b3b2a_fakes import other_process_holding

    world.canonical()
    world.terminate()
    world.book.flush()
    before = world.raw()
    with other_process_holding(world.campaign):
        out = K.guarded(lambda: K.close(world.where))
    assert out.code is Code.REFUSED and world.raw() == before
    assert "OperationLocked" in out.lines[0]
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK  # retry after release
