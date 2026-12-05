"""M11B-4c: the smoke's §A6 accounting, rebuilt from disk (decision 0033 §A1, §A6; 0040).

States are exactly RECONCILED (source local or provider), UNRECONCILED and UNRESOLVED; PARTIAL is
a label on an UNRECONCILED attempt's known cost. Every check here reads a NEW coordinator's scan.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

import safeops.tools.reader
from safeops.analysis.cost import run_cost
from safeops.analysis.rate_card import load_rate_cards, select_rate
from safeops.experiment import runner as runner_module
from safeops.experiment.records import load_record
from safeops.experiment.smoke import accounting as A
from safeops.experiment.smoke import coordinator as C
from safeops.experiment.smoke import evidence as E
from safeops.experiment.smoke import protocol as S
from tests.m11b4c_fakes import (
    START,
    SimulatedKill,
    SmokeRig,
    answer,
    bad_request,
    build_qualified,
    fail_parse,
    no_action,
    review,
    tool_use,
    usage,
)
from tests.test_m6_tools import FakeReader
from tests.test_m9b2_loop import cluster, proposal


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "offline-placeholder-not-a-credential")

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


def spend(rig, output_tokens: int):
    """One closed, unsuccessful attempt (a parse failure after one real response) whose only call
    costs exactly output_tokens x $10/M, then the owner's no_repair failure review, so the next
    attempt depends on the accounting rules alone."""
    rig.mutate = fail_parse
    rig.script(answer(proposal(), usage(output_tokens, inp=0)))
    result = rig.new_coordinator().attempt()
    rig.mutate = None
    assert not result.close.succeeded
    review(rig, result.attempt_id)
    return result


def crash(rig, reviewed: bool = True) -> str:
    rig.script(SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.new_coordinator().attempt()
    attempt_id = rig.state().attempts[-1].attempt_id
    if reviewed:
        review(rig, attempt_id)
    return attempt_id


def reconcile(rig, ids, amount: str):
    return rig.new_coordinator().reconcile(
        attempt_ids=list(ids),
        amount_usd=amount,
        source_category="usage_record",
        evidence_note="provider usage for the dedicated workspace over the window",
    )


def problems(rig) -> list[str]:
    return rig.new_coordinator().admission(rig.state(), rig.new_coordinator().surface())


# --- the three states -----------------------------------------------------------------------------


def test_the_states_are_exactly_three_and_partial_is_a_label() -> None:
    assert S.STATES == ("RECONCILED", "UNRECONCILED", "UNRESOLVED")
    assert S.PARTIAL not in S.STATES
    with pytest.raises(ValidationError):
        E.CloseAccounting(
            state="PARTIAL",
            source=None,
            calls=1,
            unknown_usage_calls=1,
            cost_usd=None,
            known_cost_usd="0.1",
            known_cost_label="PARTIAL",
            rate_card=None,
            rate_row=None,
            incomplete_reason="x",
        )


def test_a_fully_priced_attempt_is_reconciled_locally_by_run_cost_and_select_rate(rig) -> None:
    rig.script(tool_use(1), tool_use(2), no_action())
    result = rig.coordinator.attempt()
    a = rig.state().attempts[0]
    assert (a.state, a.source, a.label) == (S.RECONCILED, S.SOURCE_LOCAL, None)
    record = load_record(rig.root / result.close.run_record.path)
    expected = run_cost(record, load_rate_cards())
    assert len(a.rows) == 3 and a.amount == expected.measured_cost_usd > 0
    rate = select_rate(
        load_rate_cards(),
        provider="anthropic",
        model="claude-sonnet-5-5",
        cache_ttl="5m",
        started_at=a.opened.opened_at,
    )
    assert result.close.accounting.rate_card == rate.identity()
    assert Decimal(result.close.accounting.cost_usd) == a.amount


def test_the_rate_card_is_the_edition_effective_at_the_attempt_s_start(
    tmp_path, qualified_m11c
) -> None:
    rig = SmokeRig(tmp_path, qualified_m11c)
    rig.clock.t = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)  # before the 2026-10-07 edition
    rig.coordinator.declare_isolation(
        identifier="smoke-workspace-m11d",
        window_start=datetime(2026, 10, 1, tzinfo=UTC),
        dedicated=True,
        no_unrelated_workload=True,
        identifier_non_secret=True,
        usage_inspectable=True,
    )
    rig.script(no_action())
    close = rig.coordinator.attempt().close
    assert close.accounting.rate_card["effective_date"] == "2026-09-28"


def test_an_unpriceable_call_makes_the_attempt_unreconciled_with_a_partial_cost(rig) -> None:
    rig.script(tool_use(1, usage(5000)), bad_request())
    close = rig.coordinator.attempt().close
    acc = close.accounting
    assert (acc.state, acc.source, acc.cost_usd, acc.known_cost_label) == (
        S.UNRECONCILED,
        None,
        None,
        S.PARTIAL,
    )
    assert acc.calls == 2 and acc.unknown_usage_calls == 1 and Decimal(acc.known_cost_usd) > 0
    a = rig.state().attempts[0]
    assert (a.state, a.label, a.amount) == (S.UNRECONCILED, S.PARTIAL, Decimal(acc.known_cost_usd))
    assert any("UNRECONCILED" in p for p in problems(rig))


def test_no_matching_rate_card_is_unreconciled_with_no_known_amount(rig) -> None:
    rows = load_rate_cards()
    rig.coordinator.rate_rows = lambda: tuple(r for r in rows if r.model != "claude-sonnet-5-5")
    rig.script(no_action())
    acc = rig.coordinator.attempt().close.accounting
    assert (
        acc.state == S.UNRECONCILED and acc.known_cost_usd is None and acc.known_cost_label is None
    )
    assert "no price" in acc.incomplete_reason


def test_a_provider_reconciliation_resolves_an_unreconciled_attempt(rig) -> None:
    rig.script(tool_use(1, usage(5000)), bad_request())
    rig.coordinator.attempt()
    (a,) = rig.state().attempts
    reconcile(rig, [a.attempt_id], "0.06")
    b = rig.state().attempts[0]
    assert (b.state, b.source) == (S.RECONCILED, S.SOURCE_PROVIDER)
    assert b.close.accounting.known_cost_label == S.PARTIAL  # the PARTIAL evidence is kept
    assert rig.state().reconciled_cumulative == Decimal("0.06")
    assert any("failure review" in p for p in problems(rig))  # it didn't succeed
    review(rig, a.attempt_id)
    assert problems(rig) == []


# --- the budget -----------------------------------------------------------------------------------


def test_no_spend_admits(rig) -> None:
    assert rig.state().reconciled_cumulative == 0 and problems(rig) == []


def test_three_quarters_reconciled_admits_and_one_dollar_refuses(rig) -> None:
    for _ in range(3):
        close = spend(rig, 25_000).close  # exactly $0.25: not above the reservation
        assert Decimal(close.accounting.cost_usd) == Decimal("0.25")
        assert not close.overrun_review_required
    assert rig.state().reconciled_cumulative == Decimal("0.75")
    assert problems(rig) == []  # 0.75 + 0.25 <= 1.00
    spend(rig, 25_000)
    assert any("exceeds the cap" in p for p in problems(rig))
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="exceeds the cap"):
        rig.new_coordinator().attempt()


def test_just_above_three_quarters_refuses(rig) -> None:
    a = crash(rig)
    reconcile(rig, [a], "0.750001")
    rig.new_coordinator().review_overrun(attempt_ids=[a], note="reviewed")
    assert [p for p in problems(rig) if "cap" in p]


def test_exactly_three_quarters_by_provider_reconciliation_admits(rig) -> None:
    a = crash(rig)
    reconcile(rig, [a], "0.75")
    rig.new_coordinator().review_overrun(attempt_ids=[a], note="reviewed")
    assert problems(rig) == []


def test_an_attempt_above_the_reservation_is_recorded_whole_and_blocks_until_reviewed(rig) -> None:
    close = spend(rig, 60_000).close
    assert Decimal(close.accounting.cost_usd) == Decimal("0.6")  # recorded whole, never clipped
    assert close.overrun_review_required
    a = rig.state().attempts[0]
    assert a.amount == Decimal("0.6") and rig.state().reconciled_cumulative == Decimal("0.6")
    assert any("awaits owner review" in p for p in problems(rig))
    rig.new_coordinator().review_overrun(attempt_ids=[a.attempt_id], note="reviewed $0.60")
    assert rig.state().reconciled_cumulative == Decimal("0.6")  # the review changes no amount
    assert problems(rig) == []


def test_a_review_of_another_attempt_doesn_t_count(rig) -> None:
    first = spend(rig, 1_000).close.attempt_id
    rig.script(answer(proposal(), usage(30_000, inp=0)))
    with pytest.raises(C.SmokeRefused):  # nothing to review yet: admitted, then...
        rig.new_coordinator().review_overrun(attempt_ids=["0" * 8], note="x")
    rig.new_coordinator().attempt()
    rig.new_coordinator().review_overrun(attempt_ids=[first], note="the wrong one")
    assert any("awaits owner review" in p for p in problems(rig))


def test_a_partial_cost_at_one_dollar_exhausts_the_cap(rig) -> None:
    rig.script(tool_use(1, usage(100_000, inp=0)), bad_request())
    close = rig.coordinator.attempt().close
    assert Decimal(close.accounting.known_cost_usd) == Decimal("1.00")
    assert close.overrun_review_required
    state = rig.state()
    assert state.partial_exhausts and state.cap_exhausted
    assert any("at or above $1.00" in p for p in problems(rig))


def test_a_partial_cost_just_below_one_dollar_doesn_t_exhaust_by_itself(rig) -> None:
    rig.script(tool_use(1, usage(99_999, inp=0)), bad_request())
    rig.coordinator.attempt()
    state = rig.state()
    assert not state.partial_exhausts and not state.terminal
    assert any("UNRECONCILED" in p for p in problems(rig))  # still blocked: it is unreconciled


def test_the_frozen_cap_and_reservation() -> None:
    assert S.CAP_USD == Decimal("1.00") and S.RESERVATION_USD == Decimal("0.25")


# --- owner records ------------------------------------------------------------------------------


def test_a_missing_isolation_declaration_refuses(tmp_path, qualified_m11c) -> None:
    rig = SmokeRig(tmp_path, qualified_m11c)
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="isolation"):
        rig.coordinator.attempt()


@pytest.mark.parametrize("missing", ["dedicated", "no_unrelated", "non_secret", "inspectable"])
def test_each_isolation_confirmation_is_required(rig, missing) -> None:
    flags = {"dedicated": True, "no_unrelated": True, "non_secret": True, "inspectable": True}
    flags[missing] = False
    with pytest.raises(C.SmokeRefused, match="four"):
        rig.coordinator.declare_isolation(
            identifier="other",
            window_start=START,
            dedicated=flags["dedicated"],
            no_unrelated_workload=flags["no_unrelated"],
            identifier_non_secret=flags["non_secret"],
            usage_inspectable=flags["inspectable"],
        )
    with pytest.raises(ValidationError):
        E.IsolationDeclaration(
            kind="m11d_isolation_declaration",
            format_version=1,
            declaration_id=str(uuid.uuid4()),
            at=START,
            identifier="x",
            window_start=START,
            identity_dedicated_to_window=flags["dedicated"],
            no_unrelated_workload_expected=flags["no_unrelated"],
            non_secret_identifier_known=flags["non_secret"],
            provider_usage_inspectable=flags["inspectable"],
            note="",
        )


@pytest.mark.parametrize("identifier", ["sk-ant-api03-xyz", "Bearer abc", "has\nnewline", ""])
def test_a_secret_shaped_or_malformed_identifier_is_refused(rig, identifier) -> None:
    with pytest.raises(C.SmokeRefused):
        rig.coordinator.declare_isolation(
            identifier=identifier,
            window_start=START,
            dedicated=True,
            no_unrelated_workload=True,
            identifier_non_secret=True,
            usage_inspectable=True,
        )


def test_an_attempt_before_the_window_starts_is_refused(tmp_path, qualified_m11c) -> None:
    rig = SmokeRig(tmp_path, qualified_m11c)
    rig.coordinator.declare_isolation(
        identifier="later",
        window_start=datetime(2027, 1, 1, tzinfo=UTC),
        dedicated=True,
        no_unrelated_workload=True,
        identifier_non_secret=True,
        usage_inspectable=True,
    )
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="hasn't started"):
        rig.coordinator.attempt()
    assert not (rig.root / S.ATTEMPTS).exists()


def test_the_identifier_can_t_change_after_the_first_attempt(rig) -> None:
    spend(rig, 1000)
    with pytest.raises(C.SmokeRefused, match="can't change"):
        rig.declare("another-workspace")
    rig.declare()  # the same identifier may be re-declared
    # Written past the coordinator anyway: the scan refuses it.
    record = E.IsolationDeclaration(
        kind="m11d_isolation_declaration",
        format_version=1,
        declaration_id=str(uuid.UUID(int=555, version=4)),
        at=rig.clock(),
        identifier="another-workspace",
        window_start=START,
        identity_dedicated_to_window=True,
        no_unrelated_workload_expected=True,
        non_secret_identifier_known=True,
        provider_usage_inspectable=True,
        note="",
    )
    C.persist(
        record,
        rig.root / S.OWNER / "isolation" / f"{record.declaration_id}.json",
        E.IsolationDeclaration,
    )
    state = rig.state()
    assert state.isolation is None and any("changed after" in p for p in state.problems)
    assert problems(rig)


def test_window_level_reconciliation_covers_its_attempts_once(rig) -> None:
    local = spend(rig, 2000).attempt_id
    crashed = crash(rig)
    reconcile(rig, [local, crashed], "0.05")
    state = rig.state()
    assert [(a.state, a.source) for a in state.attempts] == [(S.RECONCILED, S.SOURCE_PROVIDER)] * 2
    assert state.reconciled_cumulative == Decimal("0.05")  # never 0.05 + the local amount


def test_a_second_reconciliation_of_the_same_attempt_is_refused_and_never_summed(rig) -> None:
    a = crash(rig)
    first = reconcile(rig, [a], "0.05")
    with pytest.raises(C.SmokeRefused, match="already provider-reconciled"):
        reconcile(rig, [a], "0.07")
    dup = first.model_copy(update={"reconciliation_id": str(uuid.UUID(int=556, version=4))})
    C.persist(
        dup,
        rig.root / S.OWNER / "reconciliation" / f"{dup.reconciliation_id}.json",
        E.ProviderReconciliation,
    )
    state = rig.state()
    assert any("overlapping" in p for p in state.problems) and problems(rig)


def test_a_reconciliation_below_the_known_ledger_is_contradictory(rig) -> None:
    rig.script(tool_use(1, usage(20_000, inp=0)), bad_request())  # PARTIAL $0.20
    rig.coordinator.attempt()
    (a,) = rig.attempt_ids()
    with pytest.raises(C.SmokeRefused, match="contradictory"):
        reconcile(rig, [a], "0.10")
    with pytest.raises(C.SmokeRefused, match="no such attempts"):
        reconcile(rig, [str(uuid.uuid4())], "0.30")
    with pytest.raises(C.SmokeRefused, match="invalid reconciliation"):
        rig.new_coordinator().reconcile(
            attempt_ids=[a],
            amount_usd="1e-1",
            source_category="usage_record",
            evidence_note="x",
        )
    with pytest.raises(C.SmokeRefused, match="invalid reconciliation"):
        rig.new_coordinator().reconcile(
            attempt_ids=[a], amount_usd="0.30", source_category="a guess", evidence_note="x"
        )


def test_an_unresolved_record_is_terminal_and_exhausts_the_cap(rig) -> None:
    a = crash(rig)
    rig.new_coordinator().mark_unresolved(attempt_ids=[a], note="no provider record exists")
    state = rig.state()
    assert state.attempts[0].state == S.UNRESOLVED and state.terminal and state.cap_exhausted
    assert any("permanently" in p for p in problems(rig))


def test_an_owner_review_can_t_lift_unresolved(rig) -> None:
    a = spend(rig, 1000).attempt_id
    rig.new_coordinator().mark_unresolved(attempt_ids=[a], note="disputed charge")
    rig.new_coordinator().review_overrun(attempt_ids=[a], note="reviewed")
    assert rig.state().terminal and any("UNRESOLVED" in p for p in problems(rig))


def test_a_closed_window_admits_nothing_more(rig) -> None:
    spend(rig, 1000)
    closed = rig.new_coordinator().close_window(note="M11D smoke done")
    assert closed.window_end == closed.at
    assert any("window is closed" in p for p in problems(rig))
    with pytest.raises(C.SmokeRefused, match="closed"):
        rig.declare()


# --- the scan: authority, order, fail-closed ------------------------------------------------------


def test_a_fresh_coordinator_reaches_the_same_state_in_any_listing_order(rig, monkeypatch) -> None:
    spend(rig, 2000)
    crashed = crash(rig)
    reconcile(rig, [crashed], "0.03")
    spend(rig, 3000)
    forward = A.summary(rig.state())
    real = A._entries
    monkeypatch.setattr(A, "_entries", lambda d: list(reversed(real(d))))
    assert A.summary(rig.state()) == forward
    assert [a["sequence"] for a in forward["attempts"]] == [1, 2, 3]


def test_the_scan_never_trusts_process_memory(rig) -> None:
    coordinator = rig.coordinator
    rig.mutate = fail_parse
    rig.script(no_action())
    first = coordinator.attempt()  # unsuccessful, then reviewed by the owner
    rig.mutate = None
    review(rig, first.attempt_id)
    crash(rig)  # another process's attempt, crashed
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match="UNRECONCILED"):
        coordinator.attempt()  # the same old coordinator rescans before admitting


def _rewrite(path, text: str) -> None:
    path.chmod(0o644)
    path.write_text(text)


def test_a_close_contradicting_its_journal_refuses_admission(rig) -> None:
    result = spend(rig, 2000)
    path = rig.root / S.ATTEMPTS / result.attempt_id / S.CLOSE
    _rewrite(path, path.read_text().replace(result.close.accounting.cost_usd, "0.00001"))
    state = rig.state()
    assert any("contradicts its durable call journal" in p for p in state.problems)
    assert problems(rig)


def test_a_record_changed_after_its_close_refuses_admission(rig) -> None:
    result = spend(rig, 2000)
    path = rig.root / result.close.run_record.path
    _rewrite(path, path.read_text() + " ")
    assert any("changed after the close" in p for p in rig.state().problems)


@pytest.mark.parametrize("where", ["opened", "owner", "stray", "version", "attempt-entry"])
def test_malformed_evidence_is_never_skipped(rig, where) -> None:
    result = spend(rig, 2000)
    adir = rig.root / S.ATTEMPTS / result.attempt_id
    if where == "opened":
        _rewrite(adir / S.OPENED, "{}")
    elif where == "owner":
        (rig.root / S.OWNER / "isolation" / "junk.json").write_text("{}")
    elif where == "stray":
        (rig.root / "notes.txt").write_text("x")
    elif where == "attempt-entry":
        (adir / "extra.json").write_text("{}")
    else:
        text = (adir / S.CLOSE).read_text().replace('"format_version": 1', '"format_version": 2')
        _rewrite(adir / S.CLOSE, text)
    assert rig.state().problems and problems(rig)


def test_a_lost_journal_row_is_missing_evidence_never_zero(rig) -> None:
    rig.script(tool_use(1), tool_use(2), SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    (a,) = rig.attempt_ids()
    row = rig.root / S.ATTEMPTS / a / S.CALLS / "000000.json"
    row.chmod(0o644)
    row.unlink()
    st = rig.state().attempts[0]
    assert st.state == S.UNRECONCILED and not st.journal_complete
    assert any("gap" in r for r in st.reasons)


def test_an_open_that_never_persisted_is_no_attempt(rig) -> None:
    ghost = rig.root / S.ATTEMPTS / str(uuid.uuid4())
    ghost.mkdir(parents=True)
    state = rig.state()
    assert state.attempts == [] and state.problems == [] and state.notes
    (ghost / "stray.json").write_text("{}")
    assert rig.state().problems  # anything else without an open is never skipped


# --- the close's own evidence rules ---------------------------------------------------------------


def _close(**over):
    base = dict(
        kind="m11d_smoke_attempt_close",
        format_version=1,
        attempt_id=str(uuid.uuid4()),
        closed_at=START,
        accounting=E.CloseAccounting(
            state="RECONCILED",
            source="local",
            calls=1,
            unknown_usage_calls=0,
            cost_usd="0.30",
            known_cost_usd=None,
            known_cost_label=None,
            rate_card={"rate_card_id": "x"},
            rate_row={"rate_card_id": "x"},
            incomplete_reason=None,
        ),
        overrun_review_required=True,
        observations=E.CloseObservations(
            head_after="a" * 40,
            tree_clean_after=True,
            campaign_before="sha256:" + "1" * 64,
            campaign_after="sha256:" + "1" * 64,
            record_outside_campaign=True,
        ),
        failure_stage=None,
        error=None,
        criteria=[E.CriterionResult(criterion=n, status="held", detail="") for n in range(1, 15)],
        succeeded=True,
        run_record=E.RecordRef(run_id=str(uuid.uuid4()), path="p", sha256="sha256:" + "0" * 64),
    )
    base.update(over)
    return E.AttemptClose(**base)


def test_a_valid_close_validates() -> None:
    assert _close().succeeded


@pytest.mark.parametrize(
    "over",
    [
        {"overrun_review_required": False},  # 0.30 > 0.25 needs review
        {"succeeded": False},
        {
            "criteria": [
                E.CriterionResult(criterion=n, status="held", detail="") for n in range(1, 14)
            ]
        },
        {
            "criteria": [
                E.CriterionResult(
                    criterion=n, status="not_applicable" if n == 1 else "held", detail=""
                )
                for n in range(1, 15)
            ]
        },
        {"run_record": None},
    ],
)
def test_a_close_contradicting_itself_is_refused(over) -> None:
    with pytest.raises(ValidationError):
        _close(**over)


@pytest.mark.parametrize(
    "acc",
    [
        dict(state="RECONCILED", source=None, cost_usd="0.1"),
        dict(state="RECONCILED", source="local", cost_usd=None),
        dict(state="RECONCILED", source="local", cost_usd="0.1", unknown_usage_calls=1),
        dict(
            state="RECONCILED",
            source="local",
            cost_usd="0.1",
            known_cost_usd="0.1",
            known_cost_label="PARTIAL",
        ),
        dict(state="UNRECONCILED", source="local", cost_usd=None, incomplete_reason="x"),
        dict(state="UNRECONCILED", source=None, cost_usd="0.1", incomplete_reason="x"),
        dict(
            state="UNRECONCILED",
            source=None,
            cost_usd=None,
            known_cost_usd="0.1",
            incomplete_reason="x",
        ),
        dict(state="UNRECONCILED", source=None, cost_usd=None, incomplete_reason=None),
        dict(state="RECONCILED", source="provider", cost_usd="0.1"),
        dict(state="RECONCILED", source="local", cost_usd="0.1", rate_row=None),
    ],
)
def test_close_accounting_contradictions_are_refused(acc) -> None:
    base = dict(
        calls=1,
        unknown_usage_calls=0,
        known_cost_usd=None,
        known_cost_label=None,
        rate_card={"rate_card_id": "x"},
        rate_row={"rate_card_id": "x"},
        incomplete_reason=None,
    )
    base.update(acc)
    with pytest.raises(ValidationError):
        E.CloseAccounting(**base)


def test_the_admission_snapshot_refuses_an_over_cap_admission() -> None:
    E.AdmissionSnapshot(reconciled_cumulative_usd="0.75", reservation_usd="0.25", cap_usd="1.00")
    with pytest.raises(ValidationError):
        E.AdmissionSnapshot(
            reconciled_cumulative_usd="0.76", reservation_usd="0.25", cap_usd="1.00"
        )
    with pytest.raises(ValidationError):
        E.AdmissionSnapshot(reconciled_cumulative_usd="0", reservation_usd="0.10", cap_usd="1.00")


@pytest.mark.parametrize("path", ["/abs/record.json", "attempts/x/record/../../y.json", ".."])
def test_a_record_reference_stays_inside_the_smoke_root(path) -> None:
    with pytest.raises(ValidationError):
        E.RecordRef(run_id=str(uuid.uuid4()), path=path, sha256="sha256:" + "0" * 64)


# --- review fixes: history verified against its own evidence -------------------------------------


def test_every_rate_card_row_round_trips_through_its_stored_form() -> None:
    from safeops.analysis.rate_card import parse_row

    for row in load_rate_cards():
        assert parse_row(A.raw_rate_row(row), "stored") == row


def test_a_later_rate_card_change_never_rewrites_a_closed_attempt(rig) -> None:
    import dataclasses

    from safeops.analysis.rate_card import RateRow

    close = spend(rig, 2000).close
    before = rig.state().attempts[0]
    assert close.accounting.rate_row is not None
    refreshed = tuple(
        dataclasses.replace(
            r, retrieved_at=r.retrieved_at.replace(year=2027), output_rate=Decimal("99")
        )
        for r in load_rate_cards()
    )
    assert all(isinstance(r, RateRow) for r in refreshed)
    state = A.scan(rig.root, lambda: refreshed)  # every later card differs from the stored one
    a = state.attempts[0]
    assert state.problems == []
    assert (a.state, a.source, a.amount) == (S.RECONCILED, S.SOURCE_LOCAL, before.amount)
    assert state.reconciled_cumulative == before.amount


def test_a_tampered_stored_edition_is_contradictory(rig) -> None:
    import json as _json

    result = spend(rig, 2000)
    path = rig.root / S.ATTEMPTS / result.attempt_id / S.CLOSE
    data = _json.loads(path.read_text())
    data["accounting"]["rate_row"]["output_rate"] = "1"
    _rewrite(path, _json.dumps(data))
    assert any("contradicts its durable call journal" in p for p in rig.state().problems)


def test_validator_drift_over_an_unchanged_record_is_a_note_not_a_block(rig, monkeypatch) -> None:
    import safeops.experiment.records as records

    spend(rig, 2000)

    def stricter(path):
        raise ValueError("a validator added after the close")

    monkeypatch.setattr(records, "load_record", stricter)
    state = rig.state()
    assert state.problems == [] and any("today's validator" in n for n in state.notes)
    assert problems(rig) == []


def test_a_zero_call_attempt_needs_no_rate_card(rig) -> None:
    from tests.conftest import FakeInjector

    def no_cards():
        raise OSError("rate cards unreadable")

    rig.coordinator.rate_rows = no_cards
    rig.mutate = lambda r: setattr(r, "injector", FakeInjector(present=False))
    rig.script()
    close = rig.coordinator.attempt().close
    assert close.accounting.state == S.RECONCILED and close.accounting.cost_usd == "0"
    a = A.scan(rig.root, no_cards).attempts[0]
    assert (a.state, a.amount) == (S.RECONCILED, 0)


def test_a_window_start_after_an_attempt_is_refused(rig) -> None:
    spend(rig, 1000)
    with pytest.raises(C.SmokeRefused, match="can't start after"):
        rig.coordinator.declare_isolation(
            identifier="smoke-workspace-m11d",
            window_start=rig.clock(),
            dedicated=True,
            no_unrelated_workload=True,
            identifier_non_secret=True,
            usage_inspectable=True,
        )
    assert rig.state().problems == [] and problems(rig) == []


@pytest.mark.parametrize("kind", ["unresolved", "review", "window"])
def test_every_owner_note_refuses_a_credential_shape(rig, monkeypatch, kind) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # the dedicated key isn't exported
    a = spend(rig, 1000).attempt_id
    note = "charge for key sk-ant-api03-pasted-by-mistake"
    calls = {
        "unresolved": lambda: rig.new_coordinator().mark_unresolved(attempt_ids=[a], note=note),
        "review": lambda: rig.new_coordinator().review_overrun(attempt_ids=[a], note=note),
        "window": lambda: rig.new_coordinator().close_window(note=note),
    }
    with pytest.raises(C.SmokeRefused):
        calls[kind]()
    assert b"sk-ant" not in b"".join(p.read_bytes() for p in rig.files())


def _edit_close(rig, attempt_id, edit) -> None:
    import json as _json

    path = rig.root / S.ATTEMPTS / attempt_id / S.CLOSE
    data = _json.loads(path.read_text())
    edit(data)
    _rewrite(path, _json.dumps(data))


def test_a_close_claiming_criteria_its_evidence_contradicts_is_refused(rig) -> None:
    def write():
        (rig.campaign / "smoke.json").write_text("{}\n")
        return answer(proposal())

    rig.script(write)
    result = rig.coordinator.attempt()
    assert not result.close.succeeded

    def claim_success(data):
        for c in data["criteria"]:
            if c["status"] == "not_held":
                c["status"] = "held"
        data.update(succeeded=True, failure_stage=None, error=None)

    _edit_close(rig, result.attempt_id, claim_success)
    assert any("criteria contradict" in p for p in rig.state().problems)
    assert problems(rig)


def test_a_close_naming_another_failure_stage_is_refused(rig) -> None:
    from tests.test_m5_records import Fixed

    rig.mutate = lambda r: setattr(r, "parser", Fixed(raises=RuntimeError("parser")))
    rig.script(answer(proposal()))
    result = rig.coordinator.attempt()
    assert result.close.failure_stage == "parse"
    _edit_close(rig, result.attempt_id, lambda d: d.update(failure_stage="gate"))
    assert any("failure stage" in p for p in rig.state().problems)


def test_an_honest_history_re_derives_cleanly(rig) -> None:
    spend(rig, 1000)
    crash(rig)
    state = rig.state()
    assert state.problems == []
