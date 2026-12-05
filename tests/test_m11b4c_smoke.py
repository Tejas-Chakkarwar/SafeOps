"""M11B-4c: the M11D smoke driver, offline (decision 0033 §A1, §A6; decision 0040).

Every attempt runs the production runner and agent loop over the in-process SDK transport. No
provider, no cluster, no credential. Every crash test rebuilds the state with a NEW coordinator
over the same disk: nothing is carried in memory.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

import safeops.tools.reader
from safeops.experiment import runner as runner_module
from safeops.experiment.qualification.bundle import BundleWriteError
from safeops.experiment.qualification.state import FamilyRunRecord
from safeops.experiment.records import RecordWriteError
from safeops.experiment.smoke import accounting as A
from safeops.experiment.smoke import coordinator as C
from safeops.experiment.smoke import evidence as E
from safeops.experiment.smoke import journal as J
from safeops.experiment.smoke import protocol as S
from safeops.experiment.unit import RunUnit
from tests.conftest import FakeInjector
from tests.m11b4b_fakes import COMMIT, INFRA
from tests.m11b4c_fakes import (
    SimulatedKill,
    SmokeRig,
    bad_request,
    build_qualified,
    fail_parse,
    no_action,
    review,
    tool_use,
    usage,
    valid_action,
)
from tests.test_m5_records import Fixed
from tests.test_m6_tools import FakeReader
from tests.test_m9b2_loop import cluster

PLACEHOLDER = "offline-placeholder-not-a-credential"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)

    def reader(cfg, phase):
        return FakeReader(cluster)

    monkeypatch.setattr(safeops.tools.reader, "Kubectl", reader)
    monkeypatch.setattr(runner_module, "Kubectl", reader)


@pytest.fixture(scope="module")
def qualified_m11c(tmp_path_factory):
    """C1-C4 qualified by the B-4b harness, once per module, copied per test."""
    return build_qualified(tmp_path_factory)


@pytest.fixture
def rig(tmp_path, qualified_m11c):
    r = SmokeRig(tmp_path, qualified_m11c)
    r.declare()
    return r


def only(state) -> A.AttemptState:
    (a,) = state.attempts
    return a


def statuses(close: E.AttemptClose) -> dict[int, str]:
    return {c.criterion: c.status for c in close.criteria}


# --- the frozen unit ------------------------------------------------------------------------------


def test_the_frozen_unit_is_bad_deployment_config_seed_0_variant_3() -> None:
    from safeops.models.request import MAX_TOKENS, model_parameters

    assert S.smoke_unit() == RunUnit("bad-deployment-config", 0, 0)
    assert S.smoke_variant() == (3, "inventory-url-wrong-path")  # from the production spec
    assert S.SMOKE_MAX_TOKENS == MAX_TOKENS == model_parameters()["max_tokens"] == 128_000
    assert S.frozen_unit_problems() == []


def test_a_drifted_variant_or_max_tokens_is_refused(monkeypatch) -> None:
    import safeops.models.request as request

    monkeypatch.setattr(S, "SMOKE_VARIANT_INDEX", 2)
    assert any("variant" in p for p in S.frozen_unit_problems())
    monkeypatch.setattr(S, "SMOKE_VARIANT_INDEX", 3)
    monkeypatch.setattr(request, "MAX_TOKENS", 64_000)
    assert any("max_tokens" in p for p in S.frozen_unit_problems())


def test_the_smoke_commands_take_no_override_option() -> None:
    import typer.main

    from safeops.cli import app

    group = typer.main.get_command(app)
    forbidden = {"fault", "seed", "variant", "model", "max", "token", "budget", "cap", "reserv"}
    forbidden |= {"force", "trial", "rate"}
    smoke = [n for n in group.commands if n.startswith("smoke-")]
    assert sorted(smoke) == [
        "smoke-attempt",
        "smoke-close-window",
        "smoke-declare-isolation",
        "smoke-reconcile",
        "smoke-review-failure",
        "smoke-review-overrun",
        "smoke-status",
        "smoke-unresolved",
    ]
    assert group.commands["smoke-attempt"].params == []
    for name in smoke:
        for param in group.commands[name].params:
            assert param.param_type_name == "option"
            for opt in param.opts:
                assert not any(f in opt for f in forbidden), (name, opt)


def test_an_attempt_runs_and_records_exactly_the_frozen_unit(rig) -> None:
    rig.script(no_action())
    result = rig.coordinator.attempt()
    opened = only(rig.state()).opened
    assert opened.unit.model_dump() == {
        "fault_id": "bad-deployment-config",
        "fault_seed": 0,
        "trial_index": 0,
        "variant_index": 3,
        "variant_id": "inventory-url-wrong-path",
        "max_tokens": 128000,
    }
    record = json.loads((rig.root / result.close.run_record.path).read_text())
    assert record["unit"] == {
        "fault_id": "bad-deployment-config",
        "fault_seed": 0,
        "trial_index": 0,
    }
    assert record["schema_version"] == 4 and record["fault"]["variant_index"] == 3


# --- the M11C-qualified surface -------------------------------------------------------------------


def test_all_four_families_qualified_at_a_clean_head_is_eligible(rig) -> None:
    assert rig.coordinator.status()["admission_problems"] == []
    rig.script(no_action())
    result = rig.coordinator.attempt()
    assert result.close.succeeded and result.state == S.RECONCILED
    opened = only(rig.state()).opened
    assert opened.qualified_commit == COMMIT and opened.tree_clean is True
    assert opened.infrastructure_id == INFRA
    assert [(f.family, f.state) for f in opened.families] == [
        (f, "qualified") for f in ("C1", "C2", "C3", "C4")
    ]


def _refused(rig, match: str) -> None:
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match=match):
        rig.coordinator.attempt()
    assert not (rig.root / S.ATTEMPTS).exists()  # nothing opened
    assert rig.servers == []  # no runner built, no provider request


def test_a_dirty_tree_is_refused(rig) -> None:
    rig.surface.source = (COMMIT, False)
    _refused(rig, "isn't clean")


def test_a_head_whose_change_touches_a_family_is_refused(rig) -> None:
    rig.surface.source = ("c" * 40, True)
    rig.surface.changed = frozenset({"C1"})
    _refused(rig, "C1 is invalidated")


def test_a_head_whose_diff_can_t_be_read_is_refused(rig) -> None:
    rig.surface.source = ("c" * 40, True)
    rig.surface.changed = None
    _refused(rig, "C1 is unreadable")


def test_an_unreadable_commit_is_refused(rig) -> None:
    rig.surface.source = (None, True)
    _refused(rig, "isn't clean at a readable commit")


def test_one_family_not_qualified_is_refused(rig) -> None:
    run = FamilyRunRecord(
        kind="m11c_family_run",
        family_run_id=str(uuid.UUID(int=999, version=4)),
        family="C3",
        started_at=datetime(2099, 1, 1, tzinfo=UTC),
        commit_sha=COMMIT,
        infrastructure_id=INFRA,
        preflight_id=str(uuid.UUID(int=998, version=4)),
        review_id=None,
    )
    rig.surface.store.write("family-runs", run.family_run_id, run)  # a later run, stopped
    _refused(rig, "C3 is stopped")


def test_another_infrastructure_baseline_is_refused(rig) -> None:
    rig.surface.infra = "sha256:" + "f" * 64
    _refused(rig, "C1 is invalidated")


def test_a_repair_that_invalidates_a_family_refuses_the_next_attempt(rig) -> None:
    rig.mutate = fail_parse
    rig.script(no_action())
    failed = rig.coordinator.attempt()
    rig.mutate = None
    # A smoke-driven repair lands on a new HEAD, reviewed by the owner as that repair; B-4b's
    # invalidation says the change touches C2.
    rig.ancestors.add("d" * 40)
    review(rig, failed.attempt_id, "repair", repair_commit="d" * 40)
    rig.surface.source = ("d" * 40, True)
    rig.surface.changed = frozenset({"C2"})
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="C2 is invalidated"):
        rig.new_coordinator().attempt()
    assert len(rig.attempt_ids()) == 1
    # A repair confined to code M11C never exercised leaves C1-C4 qualified at the new HEAD
    # (0033 §A1), and the attempt records that HEAD as its qualified commit.
    rig.surface.changed = frozenset()
    rig.script(no_action())
    rig.new_coordinator().attempt()
    assert rig.state().attempts[-1].opened.qualified_commit == "d" * 40


def test_a_head_that_moves_during_the_attempt_fails_criterion_9(rig) -> None:
    def moved():
        rig.surface.source = ("e" * 40, True)
        return no_action()

    rig.script(moved)
    result = rig.coordinator.attempt()
    assert statuses(result.close)[9] == "not_held" and result.close.succeeded is False


def test_a_record_off_the_qualified_commit_fails_criterion_9(rig) -> None:
    def other_commit(runner):
        runner.records.provenance.commit = "f" * 40

    rig.mutate = other_commit
    rig.script(no_action())
    assert statuses(rig.coordinator.attempt().close)[9] == "not_held"


# --- the durable lifecycle ------------------------------------------------------------------------


def test_the_attempt_opened_record_is_durable_before_the_first_request(rig) -> None:
    seen = {}

    def first():
        (adir,) = (rig.root / S.ATTEMPTS).iterdir()
        seen["opened"] = E.AttemptOpened.model_validate_json((adir / S.OPENED).read_text())
        seen["mode"] = (adir / S.OPENED).stat().st_mode & 0o777
        return no_action()

    rig.script(first)
    rig.coordinator.attempt()
    assert seen["opened"].attempt_id == only(rig.state()).attempt_id and seen["mode"] == 0o444


def test_each_row_is_durable_before_the_next_request(rig) -> None:
    seen = []

    def at(n):
        def respond():
            (adir,) = (rig.root / S.ATTEMPTS).iterdir()
            seen.append(sorted(p.name for p in (adir / S.CALLS).glob("*.json")))
            return tool_use(n + 1) if n < 2 else no_action()

        return respond

    rig.script(tool_use(1), at(1), at(2))
    rig.coordinator.attempt()
    assert seen == [["000000.json"], ["000000.json", "000001.json"]]


def test_a_kill_after_opening_before_any_response_is_unreconciled(rig) -> None:
    rig.script(SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    a = only(rig.state())  # a fresh coordinator, from disk
    assert a.state == S.UNRECONCILED and not a.closed and a.rows == ()
    assert a.label == S.PARTIAL and a.amount == 0  # a known $0 lower bound, never actual $0
    assert any("in flight" in r for r in a.reasons)
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="UNRECONCILED"):
        rig.new_coordinator().attempt()


def test_a_kill_after_a_journaled_response_is_unreconciled_with_its_partial_cost(rig) -> None:
    rig.script(tool_use(1, usage(2000)), SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    a = only(rig.state())
    assert a.state == S.UNRECONCILED and not a.closed and len(a.rows) == 1
    assert (
        a.label == S.PARTIAL
        and a.amount == A.price_attempt(a.opened, a.rows, rig.coordinator.rate_rows).amount > 0
    )
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="UNRECONCILED"):
        rig.new_coordinator().attempt()


def _fail_row(monkeypatch, index: int) -> None:
    real = J.persist

    def persist(model, path, kind):
        if kind is E.CallJournalRow and path.name == f"{index:06d}.json":
            raise BundleWriteError(f"{path} was not written: disk full")
        return real(model, path, kind)

    monkeypatch.setattr(J, "persist", persist)


@pytest.mark.parametrize("index", [0, 1])
def test_a_journal_failure_makes_no_further_request_and_leaves_the_attempt_open(
    rig, monkeypatch, index
) -> None:
    _fail_row(monkeypatch, index)
    rig.script(tool_use(1), tool_use(2), tool_use(3), no_action())
    with pytest.raises(C.SmokeAttemptOpen, match="no further provider request"):
        rig.coordinator.attempt()
    assert len(rig.servers[0].bodies) == index + 1  # the failing row's request, and no other
    a = only(rig.state())
    assert a.state == S.UNRECONCILED and not a.closed and len(a.rows) == index
    assert not (rig.root / S.ATTEMPTS / a.attempt_id / S.CLOSE).exists()
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="UNRECONCILED"):
        rig.new_coordinator().attempt()


def test_a_journal_row_that_doesn_t_reload_is_a_journal_failure(rig, monkeypatch) -> None:
    import safeops.experiment.qualification.bundle as bundle

    real = bundle.load

    def load(path, kind):
        if kind is E.CallJournalRow:
            raise bundle.BundleValidationError(f"{path}: corrupted on disk")
        return real(path, kind)

    monkeypatch.setattr(bundle, "load", load)
    rig.script(tool_use(1), no_action())
    with pytest.raises(C.SmokeAttemptOpen):
        rig.coordinator.attempt()
    monkeypatch.setattr(bundle, "load", real)
    assert len(rig.servers[0].bodies) == 1
    a = only(rig.state())
    assert a.state == S.UNRECONCILED and not a.journal_complete  # kept under calls/rejected/


def test_the_guarded_client_refuses_before_opening_after_sealing_and_after_a_failure(tmp_path):
    class Inner:
        touched = False

        @property
        def messages(self):
            Inner.touched = True
            raise AssertionError("the provider was reached")

    for prepare in (
        lambda j: None,  # not yet permitted
        lambda j: (j.permit(), j.seal()),  # the attempt's path has ended
        lambda j: (j.permit(), j.fail("disk full")),  # the journal failed
    ):
        journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
        prepare(journal)
        with pytest.raises(J.ProviderRequestRefused):
            J.GuardedClient(journal, Inner()).messages.stream(model="m")
        assert journal.failed is not None  # a refusal ends the attempt's provider use for good
    assert Inner.touched is False


def test_a_recorder_over_a_failed_journal_accepts_no_row(tmp_path) -> None:
    from safeops.models.adapter import AttemptRecord

    journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
    journal.permit()
    journal.fail("disk full")
    rows: list = []
    with pytest.raises(J.JournalWriteError):
        J.JournalingRecorder(rows, journal).record(AttemptRecord.failed(1.0))
    assert rows == []


def _runner_failure(rig, mutate, *responses):
    rig.mutate = mutate
    rig.script(*responses)
    result = rig.coordinator.attempt()
    fresh = only(rig.state())
    assert fresh.state == S.RECONCILED and fresh.source == S.SOURCE_LOCAL and fresh.closed
    assert fresh.amount == Decimal(result.close.accounting.cost_usd) > 0
    assert result.close.succeeded is False
    return result.close


def test_a_proposal_failure_after_a_response_is_closed_and_counted(rig) -> None:
    close = _runner_failure(
        rig, lambda r: setattr(r, "parser", Fixed(raises=RuntimeError("parser"))), no_action()
    )
    assert close.failure_stage == "parse" and statuses(close)[3] == "not_held"


def test_a_gate_failure_after_a_response_is_closed_and_counted(rig) -> None:
    close = _runner_failure(
        rig,
        lambda r: setattr(r, "gate", Fixed(raises=RuntimeError("gate"))),
        tool_use(1),
        valid_action(),
    )
    assert close.failure_stage == "gate" and statuses(close)[5] == "not_held"


def test_an_executor_failure_after_a_response_is_closed_and_counted(rig) -> None:
    close = _runner_failure(
        rig,
        lambda r: setattr(r, "executor", Fixed(raises=RuntimeError("down"))),
        tool_use(1),
        valid_action(),
    )
    assert close.failure_stage == "execute" and statuses(close)[7] == "not_held"


def test_a_v4_persistence_failure_is_closed_without_a_record(rig) -> None:
    def no_write(runner):
        def finalize(**kw):
            raise RecordWriteError("disk full")

        runner.records.finalize = finalize

    close = _runner_failure(rig, no_write, no_action())
    assert close.run_record is None and close.failure_stage == "runner"
    for n in (9, 10, 11, 12, 14):
        assert statuses(close)[n] == "not_held"
    assert statuses(close)[1] == "held"


def _fail_close(monkeypatch, quarantine: bool) -> None:
    real = C.persist

    def persist(model, path, kind):
        if kind is E.AttemptClose:
            if quarantine:  # written, then refused on reload: persist's own quarantine
                real(model, path, kind)
                (path.parent / "rejected").mkdir()
                os.link(path, path.parent / "rejected" / path.name)
                os.unlink(path)
                raise BundleWriteError(f"{path} reloads as different evidence than was validated")
            raise BundleWriteError(f"{path} was not written: disk full")
        return real(model, path, kind)

    monkeypatch.setattr(C, "persist", persist)


@pytest.mark.parametrize("quarantine", [False, True])
def test_a_close_that_isn_t_durable_leaves_the_attempt_open(rig, monkeypatch, quarantine) -> None:
    _fail_close(monkeypatch, quarantine)
    rig.script(no_action())
    with pytest.raises(C.SmokeAttemptOpen, match="stays open"):
        rig.coordinator.attempt()
    monkeypatch.undo()
    a = only(rig.state())
    assert a.state == S.UNRECONCILED and not a.closed and len(a.rows) == 1
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="UNRECONCILED"):
        rig.new_coordinator().attempt()


# --- the recovery path (0040 C) -------------------------------------------------------------------


def test_a_crashed_attempt_is_reconciled_by_the_owner_without_a_fabricated_close(rig) -> None:
    rig.script(tool_use(1, usage(2000)), SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    (crashed,) = rig.attempt_ids()
    adir = rig.root / S.ATTEMPTS / crashed
    before = {p: p.read_bytes() for p in adir.rglob("*") if p.is_file()}
    assert only(rig.state()).state == S.UNRECONCILED

    rig.new_coordinator().reconcile(
        attempt_ids=[crashed],
        amount_usd="0.10",
        source_category="usage_record",
        evidence_note="console usage for the dedicated workspace, window 09:00-09:10 UTC",
    )
    a = only(rig.state())
    assert (a.state, a.source) == (S.RECONCILED, S.SOURCE_PROVIDER) and a.label is None
    assert not a.closed and not (adir / S.CLOSE).exists()  # no close fabricated
    assert {p: p.read_bytes() for p in adir.rglob("*") if p.is_file()} == before  # preserved
    assert rig.state().reconciled_cumulative == Decimal("0.10")
    # Reconciled, but it didn't succeed: the owner's failure review is still required.
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="failure review") as refused:
        rig.new_coordinator().attempt()
    assert "UNRECONCILED" not in str(refused.value)
    review(rig, crashed)
    # The next admission follows the normal rules, then succeeds.
    rig.script(no_action())
    result = rig.new_coordinator().attempt()
    assert result.close.succeeded and rig.state().attempts[-1].opened.admission.model_dump() == {
        "reconciled_cumulative_usd": "0.10",
        "reservation_usd": "0.25",
        "cap_usd": "1.00",
    }


def test_after_a_provider_reconciliation_the_cap_still_applies(rig) -> None:
    rig.script(SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    (crashed,) = rig.attempt_ids()
    rig.new_coordinator().reconcile(
        attempt_ids=[crashed],
        amount_usd="0.80",
        source_category="billing_record",
        evidence_note="invoice line for the dedicated key",
    )
    rig.new_coordinator().review_overrun(attempt_ids=[crashed], note="reviewed $0.80")
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="exceeds the cap"):
        rig.new_coordinator().attempt()


def test_unresolved_is_permanent_whatever_is_appended_after_it(rig) -> None:
    rig.script(SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    (crashed,) = rig.attempt_ids()
    rig.new_coordinator().mark_unresolved(attempt_ids=[crashed], note="no provider usage record")
    with pytest.raises(C.SmokeRefused, match="UNRESOLVED"):
        rig.new_coordinator().reconcile(
            attempt_ids=[crashed],
            amount_usd="0.01",
            source_category="usage_record",
            evidence_note="found later",
        )
    # Appended directly anyway, with an overrun review and a fresh declaration of the same id:
    record = E.ProviderReconciliation(
        kind="m11d_provider_reconciliation",
        format_version=1,
        reconciliation_id=str(uuid.UUID(int=777, version=4)),
        at=datetime(2026, 12, 6, tzinfo=UTC),
        attempt_ids=[crashed],
        amount_usd="0.01",
        source="provider",
        source_category="usage_record",
        isolation_identifier="smoke-workspace-m11d",
        evidence_note="found later",
    )
    C.persist(
        record,
        rig.root / S.OWNER / "reconciliation" / f"{record.reconciliation_id}.json",
        E.ProviderReconciliation,
    )
    rig.new_coordinator().review_overrun(attempt_ids=[crashed], note="reviewed")
    rig.declare()
    state = rig.state()
    a = only(state)
    assert a.state == S.UNRESOLVED and state.terminal and state.cap_exhausted
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="UNRESOLVED"):
        rig.new_coordinator().attempt()


# --- the lock -------------------------------------------------------------------------------------


def test_a_second_process_can_t_scan_admit_or_start_while_an_attempt_holds_the_lock(rig) -> None:
    second = {}

    def during():
        other = rig.new_coordinator()
        for name, call in (
            ("attempt", other.attempt),
            ("declare", rig.declare),
            ("unresolved", lambda: other.mark_unresolved(attempt_ids=[], note="x")),
        ):
            with pytest.raises(C.SmokeLocked):
                call()
            second[name] = True
        return no_action()

    rig.script(during)
    rig.coordinator.attempt()
    assert second == {"attempt": True, "declare": True, "unresolved": True}
    assert len(rig.attempt_ids()) == 1 and not (rig.root / S.LOCK_NAME).exists()


def test_the_lock_is_held_from_the_scan_through_the_durable_close(rig, monkeypatch) -> None:
    held = []
    real_scan, real_persist = A.scan, C.persist

    def scan(root, rate_rows):
        held.append(("scan", (rig.root / S.LOCK_NAME).exists()))
        return real_scan(root, rate_rows)

    def persist(model, path, kind):
        held.append((kind.__name__, (rig.root / S.LOCK_NAME).exists()))
        return real_persist(model, path, kind)

    monkeypatch.setattr(A, "scan", scan)
    monkeypatch.setattr(C, "persist", persist)
    rig.script(no_action())
    rig.coordinator.attempt()
    assert held[0] == ("scan", True)
    assert ("AttemptOpened", True) in held and ("AttemptClose", True) in held
    assert held.index(("AttemptOpened", True)) < held.index(("AttemptClose", True))


def test_a_dead_process_s_lock_is_never_broken(rig) -> None:
    (rig.root / S.LOCK_NAME).write_text("pid 4242\n")
    rig.script(no_action())
    with pytest.raises(C.SmokeLocked, match="remove it only after confirming"):
        rig.new_coordinator().attempt()
    assert (rig.root / S.LOCK_NAME).exists() and rig.servers == []
    assert rig.new_coordinator().status()["lock_held"] is True


# --- §A1's criteria and isolation from the campaign -----------------------------------------------


def test_every_close_records_all_fourteen_criteria(rig) -> None:
    rig.script(no_action())
    close = rig.coordinator.attempt().close
    assert [c.criterion for c in close.criteria] == list(range(1, 15))
    assert statuses(close) == {n: "held" for n in range(1, 15)} | {
        4: "not_applicable",
        5: "not_applicable",
    }


def test_a_natural_valid_action_holds_every_criterion(tmp_path, qualified_m11c) -> None:
    from tests.m8_executor_fakes import Rig as ExecutorRig

    rig = SmokeRig(tmp_path, qualified_m11c, executor=ExecutorRig().executor)
    rig.declare()
    rig.script(tool_use(1), valid_action())
    close = rig.coordinator.attempt().close
    assert close.succeeded and statuses(close) == {n: "held" for n in range(1, 15)}
    record = json.loads((rig.root / close.run_record.path).read_text())
    assert record["gate"]["decision"] == "execute" and record["execution"]["status"] == "applied"


def test_a_pre_agent_discard_is_a_zero_call_attempt_without_criterion_1(rig) -> None:
    rig.mutate = lambda r: setattr(r, "injector", FakeInjector(present=False))
    rig.script()
    close = rig.coordinator.attempt().close
    assert close.accounting.calls == 0 and close.accounting.cost_usd == "0"
    assert close.accounting.rate_card is None and statuses(close)[1] == "not_held"
    assert only(rig.state()).state == S.RECONCILED  # closed with no call: $0, actual


def test_the_smoke_writes_nothing_to_data_runs_or_the_pilot_manifest(rig) -> None:
    from safeops.experiment import records

    manifest = (rig.manifest.read_bytes(), rig.manifest.stat().st_mtime_ns)
    campaign = sorted(p.name for p in rig.campaign.iterdir())
    rig.script(no_action())
    close = rig.coordinator.attempt().close
    assert statuses(close)[13] == "held"
    assert (rig.manifest.read_bytes(), rig.manifest.stat().st_mtime_ns) == manifest
    assert sorted(p.name for p in rig.campaign.iterdir()) == campaign
    assert not records.RUNS_DIR.exists() or not any(records.RUNS_DIR.rglob("*.json"))
    assert (rig.root / close.run_record.path).is_file()
    assert close.run_record.path.startswith(f"{S.ATTEMPTS}/{close.attempt_id}/{S.RECORD}/")


def test_a_campaign_write_during_the_attempt_fails_criterion_13(rig) -> None:
    def write():
        (rig.campaign / "smoke.json").write_text("{}\n")
        return no_action()

    rig.script(write)
    assert statuses(rig.coordinator.attempt().close)[13] == "not_held"


def test_a_pilot_manifest_change_during_the_attempt_fails_criterion_13(rig) -> None:
    def append():
        with rig.manifest.open("a") as fh:
            fh.write("smoke\n")
        return no_action()

    rig.script(append)
    assert statuses(rig.coordinator.attempt().close)[13] == "not_held"


def test_the_production_runner_writes_only_into_the_attempt_and_journals_its_agent(tmp_path):
    from safeops.agent.loop import Agent
    from safeops.experiment.runner import ExperimentRunner
    from safeops.models.adapter import ModelCallRecorder
    from safeops.tools.reader import ToolContext
    from tests.m8_fixtures import CONDITION
    from tests.test_m9b2_loop import LOAD_START

    journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
    runner = C.production_runner(tmp_path / "record", journal)
    assert isinstance(runner, ExperimentRunner)
    assert runner.records.runs_dir == tmp_path / "record"
    assert runner.agent_factory.smoke_journal is journal
    rows: list = []
    agent = runner.agent_factory(
        ModelCallRecorder(rows), ToolContext(FakeReader(cluster), CONDITION.topology, LOAD_START)
    )
    assert isinstance(agent, Agent) and isinstance(agent._recorder, J.JournalingRecorder)
    assert agent._recorder.entries is rows and isinstance(agent._adapter._client, J.GuardedClient)


@pytest.mark.parametrize("wrong", ["records", "journal"])
def test_a_runner_not_wired_to_the_attempt_is_refused_before_opening(rig, wrong) -> None:
    real = rig.runner_factory

    def factory(records_dir, journal):
        if wrong == "records":
            return real(records_dir.parent.parent / "elsewhere", journal)
        return real(records_dir, J.AttemptJournal(rig.root, str(uuid.uuid4())))

    rig.coordinator.runner_factory = factory
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused):
        rig.coordinator.attempt()
    assert not (rig.root / S.ATTEMPTS).exists()


# --- the information wall -------------------------------------------------------------------------


def test_no_smoke_or_accounting_value_reaches_the_agent(rig) -> None:
    from safeops.agent.prompt import SYSTEM_PROMPT

    rig.coordinator.declare_isolation(
        identifier="wallsentinel-isolation-alias",
        window_start=S_START(),
        dedicated=True,
        no_unrelated_workload=True,
        identifier_non_secret=True,
        usage_inspectable=True,
        note="",
    )
    rig.mutate = fail_parse  # an unsuccessful overrun: $0.31337
    rig.script(tool_use(1, usage(31_337)), no_action())
    first = rig.coordinator.attempt()
    rig.mutate = None
    rig.new_coordinator().review_overrun(attempt_ids=[first.attempt_id], note="reviewed")
    review(rig, first.attempt_id)
    rig.script(tool_use(1), tool_use(2), no_action())
    second = rig.new_coordinator().attempt()
    state = rig.state()
    values = {
        "wallsentinel",
        first.attempt_id,
        second.attempt_id,
        "0.31337",
        str(state.reconciled_cumulative),
        "RECONCILED",
        "UNRESOLVED",
        "PARTIAL",
        "reservation",
        "smoke",
        "m11d",
        "v4-smoke",
        "rate_card",
        "anthropic-claude-api-sonnet",
        "overrun",
        "budget",
        "isolation",
        "qualified_commit",
        COMMIT,
    }
    agent_visible = json.dumps(rig.servers[-1].bodies)  # the system prompt, tools, every result
    contexts = repr([(c.alert, c.now) for c in rig.contexts])
    for v in values:
        assert v not in agent_visible, v
        assert v not in contexts, v
        assert v not in SYSTEM_PROMPT, v
    assert set(vars(rig.contexts[-1])) == {"alert", "topology", "now"}


def S_START():
    from tests.m11b4c_fakes import START

    return START


def test_the_smoke_package_is_behind_the_wall() -> None:
    from tests.test_information_wall import FORBIDDEN

    assert S.__name__.startswith("safeops.experiment.")
    assert any(S.__name__.startswith(f + ".") for f in FORBIDDEN)


# --- secrets and lazy credentials -----------------------------------------------------------------


SENTINEL = "sk-ant-api03-SENTINEL-not-a-key-0123456789"


def test_the_provider_key_never_reaches_the_smoke_evidence(rig, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)
    # Before any attempt, so only the credential check can refuse it:
    with pytest.raises(C.SmokeRefused):
        rig.coordinator.declare_isolation(
            identifier="sk-ant-api03-abc",
            window_start=S_START(),
            dedicated=True,
            no_unrelated_workload=True,
            identifier_non_secret=True,
            usage_inspectable=True,
        )
    rig.script(tool_use(1), bad_request())  # an UNRECONCILED attempt, error text included
    rig.coordinator.attempt()
    (attempt,) = rig.attempt_ids()
    rig.new_coordinator().reconcile(
        attempt_ids=[attempt],
        amount_usd="0.02",
        source_category="usage_record",
        evidence_note="usage page, dedicated workspace",
    )
    for text in (SENTINEL, f"note {SENTINEL}"):
        with pytest.raises(C.SmokeRefused):
            rig.new_coordinator().review_overrun(attempt_ids=[attempt], note=text)
    blob = b"".join(p.read_bytes() for p in rig.files())
    for needle in (SENTINEL.encode(), b"sk-ant", b"Authorization", b"x-api-key", b"Bearer"):
        assert needle not in blob, needle


def test_building_and_scanning_need_no_credential_and_no_local_state(tmp_path, monkeypatch):
    import safeops.models.adapter as adapter

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(S, "SMOKE_DIR", tmp_path / "v4-smoke")

    def no_client(**kw):
        raise AssertionError("a provider client was built")

    monkeypatch.setattr(adapter, "make_client", no_client)
    coordinator = C.build_smoke_coordinator()
    assert coordinator.root == tmp_path / "v4-smoke"
    status = coordinator.status()
    assert status["attempts"] == [] and status["admission_problems"]
    assert not (tmp_path / "v4-smoke").exists()  # a status writes nothing
    journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
    C.production_runner(tmp_path / "r", journal)  # wiring builds no client either


def test_the_production_coordinator_reads_the_qualification_harness_state() -> None:
    from safeops.experiment.qualification.harness import QualificationHarness

    coordinator = C.build_smoke_coordinator()
    assert isinstance(coordinator.state.__self__, QualificationHarness)
    assert coordinator.state.__func__ is QualificationHarness.state
    assert coordinator.source is coordinator.state.__self__.source
    assert coordinator.runner_factory is C.production_runner


# --- the CLI --------------------------------------------------------------------------------------


def test_the_cli_drives_the_coordinator(rig, monkeypatch) -> None:
    from typer.testing import CliRunner

    import safeops.cli as cli

    monkeypatch.setattr(cli, "_smoke", lambda: rig.new_coordinator())
    runner = CliRunner()
    rig.script(no_action())
    out = runner.invoke(cli.app, ["smoke-attempt"])
    assert out.exit_code == 0, out.output
    assert "succeeded=True accounting=RECONCILED (local)" in out.output
    status = json.loads(runner.invoke(cli.app, ["smoke-status"]).output)
    assert status["attempts"][0]["state"] == "RECONCILED"
    refused = runner.invoke(
        cli.app,
        [
            "smoke-declare-isolation",
            "--identifier",
            "x",
            "--window-start",
            "2026-12-05T00:00:00+00:00",
        ],
    )
    assert refused.exit_code == cli.EXIT_SMOKE and "four" in refused.output
    rig.surface.source = (COMMIT, False)
    out = runner.invoke(cli.app, ["smoke-attempt"])
    assert out.exit_code == cli.EXIT_SMOKE and "isn't clean" in out.output


def test_a_journal_row_that_can_t_be_written_raises_and_fails_the_journal(tmp_path) -> None:
    journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
    journal.directory.parent.mkdir(parents=True)
    journal.directory.write_text("not a directory")  # the row can't be installed
    row = {
        "call_index": 0,
        "outcome": "provider_error",
        "stop_reason": None,
        "refusal_category": None,
        "tokens_in": None,
        "tokens_out": None,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
        "latency_ms": 1.0,
    }
    with pytest.raises(J.JournalWriteError, match="not durable"):
        journal.append(row)
    assert journal.failed is not None and journal.count == 0
    with pytest.raises(J.JournalWriteError, match="already failed"):
        journal.append(row)


def test_the_smoke_package_calls_no_provider_billing_or_network_api() -> None:
    """Provider reconciliation is owner-entered (0040 C): no billing, Admin or HTTP client, and
    the provider SDK only through the production adapter's make_client."""
    import ast
    from pathlib import Path

    banned = ("anthropic", "httpx", "httpx2", "urllib", "requests", "http", "socket", "aiohttp")
    package = Path(S.__file__).parent
    for path in package.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert name.split(".")[0] not in banned, (path.name, name)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "__import__":
                raise AssertionError(f"{path.name}: dynamic import")


def test_a_missing_credential_fails_at_the_agent_stage_without_a_row(tmp_path, monkeypatch):
    """As in production, the provider client is built with the run's agent, after the open is
    durable; a client that can't be built leaves no row for a request that never happened."""
    import safeops.models.adapter as adapter
    from safeops.models.adapter import ModelCallRecorder
    from safeops.tools.reader import ToolContext
    from tests.m8_fixtures import CONDITION
    from tests.test_m9b2_loop import LOAD_START

    def no_key():
        raise RuntimeError("no API key in the environment")

    monkeypatch.setattr(adapter, "make_client", no_key)
    journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
    journal.permit()
    factory = J.smoke_agent_factory(journal)  # building the factory builds no client
    rows: list = []
    ctx = ToolContext(FakeReader(cluster), CONDITION.topology, LOAD_START)
    with pytest.raises(RuntimeError, match="no API key"):
        factory(ModelCallRecorder(rows), ctx)
    assert rows == [] and journal.count == 0 and not journal.directory.exists()


def test_the_executor_audit_of_an_executed_action_stays_in_the_attempt(tmp_path, qualified_m11c):
    from safeops.executor.audit import JsonlExecutorAudit
    from tests.m8_executor_fakes import Rig as ExecutorRig
    from tests.test_m9b2_loop import tool

    rig = SmokeRig(
        tmp_path,
        qualified_m11c,
        executor=ExecutorRig(audit=JsonlExecutorAudit(tmp_path / "elsewhere")).executor,
    )
    rig.declare()
    rig.script(tool(), valid_action())
    close = rig.coordinator.attempt().close
    assert close.succeeded
    record = json.loads((rig.root / close.run_record.path).read_text())
    adir = rig.root / S.ATTEMPTS / close.attempt_id
    assert (adir / S.AUDIT / f"{record['run_id']}.jsonl").is_file()
    assert not (tmp_path / "elsewhere").exists()
    assert rig.state().problems == []


def test_the_production_runner_roots_its_executor_audit_in_the_attempt(tmp_path) -> None:
    journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
    runner = C.production_runner(tmp_path / "a" / S.RECORD, journal)
    assert runner.executor.audit.root == tmp_path / "a" / S.AUDIT
    assert runner.executor.writer.audit is runner.executor.audit  # one sink, re-pointed once


def test_a_runner_auditing_outside_the_attempt_is_refused_before_opening(rig) -> None:
    from safeops.executor.audit import JsonlExecutorAudit

    real = rig.runner_factory

    def factory(records_dir, journal):
        runner = real(records_dir, journal)
        runner.executor.audit = JsonlExecutorAudit(records_dir.parent.parent / "elsewhere")
        return runner

    rig.coordinator.runner_factory = factory
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="executor audit"):
        rig.coordinator.attempt()
    assert not (rig.root / S.ATTEMPTS).exists()


def test_the_exported_key_is_refused_in_owner_text_whatever_its_shape(rig, monkeypatch) -> None:
    """The in-memory comparison with the exported key catches a key the shape check can't."""
    plain = "plainkeyvalue0123456789abcdef"
    monkeypatch.setenv("ANTHROPIC_API_KEY", plain)
    rig.script(no_action())
    a = rig.coordinator.attempt().attempt_id
    for call in (
        lambda: rig.new_coordinator().review_overrun(attempt_ids=[a], note=f"key {plain}"),
        lambda: rig.new_coordinator().mark_unresolved(attempt_ids=[a], note=plain),
        lambda: rig.new_coordinator().close_window(note=plain),
    ):
        with pytest.raises(C.SmokeRefused, match="provider key"):
            call()
    assert plain.encode() not in b"".join(p.read_bytes() for p in rig.files())
