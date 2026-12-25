"""M14B-3a step 4: the durable provider-call journal (A19.4, after 0040), local pricing and O1,
write-once reconciliation evidence before the authoritative accounting event, and the current
provider identity (A19.7). Offline: the provider is the in-process SDK transport; every file is
under tmp_path; no real key is read (the identity tests use a mapping that refuses value access)."""

from __future__ import annotations

import inspect
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from m14b2_fakes import NOW, PROVIDER_ID, AnchoredLog, World, capacity_proof
from m14b3a_fakes import PLACEHOLDER, QWorld, Server, offline_reader
from test_m14b3a_execution import AID, RID, Rig

from safeops.analysis.rate_card import load_rate_cards
from safeops.experiment.campaign import durable as du
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.admission import evaluate_qualification_admission
from safeops.experiment.campaign.execution import identity as idn
from safeops.experiment.campaign.execution import pricing as pr
from safeops.experiment.campaign.manifest import FIELDS, Accounting, EventKind, parse_manifest
from safeops.experiment.runner import PostAgentDiscard
from safeops.models.request import surface_provenance
from safeops.stubs import NotImplementedStage
from tests.m11b4c_fakes import bad_request, tool_use, usage, valid_action
from tests.test_m9b1_adapter import Clock, status

ADAPTER = surface_provenance()
START = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)  # after every rate-card edition


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    offline_reader(monkeypatch)


def run(rig):
    try:
        rig.run()
    except (PostAgentDiscard, NotImplementedStage):
        pass  # the record is written however the run ends after the agent stage
    (path,) = (rig.adir.parent.parent / "records").glob("*.json")
    return json.loads(path.read_text())


def journal(rig):
    return du.read_journal(rig.adir, attempt_id=AID, run_id=RID)


# --- the durable journal at the real provider seam -----------------------------------------------


def test_one_successful_call_is_journaled_exactly_as_recorded(tmp_path) -> None:
    clock = Clock()
    rig = Rig(tmp_path, Server(valid_action(), clock=clock), clock)
    record = run(rig)
    rows = journal(rig)
    assert len(rows) == 1 and rows[0]["outcome"] == "response"
    assert list(rows) == record["model_calls"]


def test_several_calls_are_each_journaled_in_order(tmp_path) -> None:
    clock = Clock()
    server = Server(tool_use(1, usage(5)), tool_use(2, usage(6)), valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    record = run(rig)
    rows = journal(rig)
    assert [r["call_index"] for r in rows] == [0, 1, 2] == [r["call_index"] for r in rows]
    assert list(rows) == record["model_calls"] and len(server.bodies) == 3


def test_a_provider_error_is_journaled(tmp_path) -> None:
    clock = Clock()
    rig = Rig(tmp_path, Server(bad_request(), clock=clock), clock)
    record = run(rig)
    rows = journal(rig)
    assert [r["outcome"] for r in rows] == ["provider_error"]
    assert record["discarded"] is True and record["discard_reason"]["stage"] == "agent"
    assert list(rows) == record["model_calls"]


def test_an_error_then_a_successful_retry_keeps_both_rows(tmp_path) -> None:
    clock = Clock()
    rig = Rig(tmp_path, Server(status(529, "overloaded_error"), valid_action(), clock=clock), clock)
    record = run(rig)
    rows = journal(rig)
    assert [r["outcome"] for r in rows] == ["provider_error", "response"]
    assert list(rows) == record["model_calls"]


def test_a_journal_persistence_failure_forbids_every_later_request(tmp_path, monkeypatch) -> None:
    clock = Clock()
    server = Server(tool_use(1, usage(5)), valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    real = du.write_once

    def failing(path, data):
        if path.parent.name == du.CALLS_DIR:
            raise OSError("injected journal write failure")
        return real(path, data)

    monkeypatch.setattr(du, "write_once", failing)
    with pytest.raises(PostAgentDiscard):
        rig.run()
    monkeypatch.undo()
    assert len(server.bodies) == 1  # the response was not journaled: no second request
    assert rig.journal.failed is not None and journal(rig) == ()


def test_a_refused_request_never_becomes_a_phantom_row(tmp_path, monkeypatch) -> None:
    clock = Clock()
    server = Server(status(529, "overloaded_error"), valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    real = du.write_once
    n = {"rows": 0}

    def failing(path, data):
        if path.parent.name == du.CALLS_DIR:
            n["rows"] += 1
            raise OSError("injected journal write failure")
        return real(path, data)

    monkeypatch.setattr(du, "write_once", failing)
    record = run(rig)
    monkeypatch.undo()
    assert len(server.bodies) == 1 and n["rows"] == 1
    assert record["model_calls"] == [] or len(record["model_calls"]) == 1
    assert all(r["outcome"] == "provider_error" for r in record["model_calls"])


def test_restart_reconstructs_the_journal_from_disk(tmp_path) -> None:
    clock = Clock()
    rig = Rig(tmp_path, Server(status(529, "overloaded_error"), valid_action(), clock=clock), clock)
    run(rig)
    again = du.read_journal(tmp_path / "attempts" / AID, attempt_id=AID, run_id=RID)
    assert again == journal(rig) and len(again) == 2


@pytest.mark.parametrize(
    "damage",
    [
        lambda d: (d / "000000.json").unlink(),  # a gap
        lambda d: (d / "extra.txt").write_text("x"),  # a foreign file
        lambda d: (d / "000000.json").write_bytes(b"{}\n"),  # malformed
        lambda d: (d / "000001.json").write_bytes((d / "000001.json").read_bytes() + b" "),
        lambda d: (d / "000000.json").write_bytes(
            (d / "000000.json").read_bytes().replace(AID.encode(), str(uuid.UUID(int=7)).encode())
        ),
    ],
)
def test_malformed_or_conflicting_journal_evidence_fails_closed(tmp_path, damage) -> None:
    clock = Clock()
    rig = Rig(tmp_path, Server(status(529, "overloaded_error"), valid_action(), clock=clock), clock)
    run(rig)
    damage(rig.adir / du.CALLS_DIR)
    with pytest.raises(du.DurableEvidenceError):
        journal(rig)


def test_a_journal_row_is_never_overwritten(tmp_path) -> None:
    j = du.CallJournal(tmp_path, attempt_id=AID, run_id=RID, clock=lambda: "2027-01-01T00:00:00Z")
    row = {
        "call_index": 0,
        "outcome": "provider_error",
        "stop_reason": None,
        "refusal_category": None,
        "tokens_in": None,
        "tokens_out": None,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
        "latency_ms": 1.5,
    }
    j.append(row)
    before = (tmp_path / du.CALLS_DIR / "000000.json").read_bytes()
    j.count = 0  # a confused writer trying to reuse index 0
    with pytest.raises(du.JournalWriteError):
        j.append(row)
    assert (tmp_path / du.CALLS_DIR / "000000.json").read_bytes() == before
    assert j.failed is not None
    with pytest.raises(du.JournalWriteError):
        j.append({**row, "call_index": 1})  # failed for good


def test_journal_rows_carry_no_secret_and_no_request_content(tmp_path) -> None:
    clock = Clock()
    rig = Rig(tmp_path, Server(valid_action(), clock=clock), clock)
    run(rig)
    for path in (rig.adir / du.CALLS_DIR).iterdir():
        text = path.read_text()
        assert PLACEHOLDER not in text and "messages" not in text and "x-api-key" not in text
        assert sorted(json.loads(text)["call"]) == list(du.CALL_FIELDS)


# --- pricing and O1 ------------------------------------------------------------------------------


def _row(i, outcome="response", **tokens):
    base = {
        "call_index": i,
        "outcome": outcome,
        "stop_reason": "end_turn" if outcome == "response" else None,
        "refusal_category": None,
        "tokens_in": None,
        "tokens_out": None,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
        "latency_ms": 10.0,
    }
    if outcome == "response":
        base.update(tokens_in=100, tokens_out=50, cache_read_input_tokens=0)
        base.update(cache_creation_input_tokens=0)
    base.update(tokens)
    return base


def rates():
    return load_rate_cards()


def test_no_call_is_exactly_zero_reconciled() -> None:
    p = pr.price_rows((), adapter=ADAPTER, started_at=START, rate_rows=rates)
    assert (p.accounting, p.cost_usd, p.calls) == (Accounting.RECONCILED, "0", 0)


def test_complete_rows_are_reconciled_at_the_exact_sum() -> None:
    p = pr.price_rows([_row(0), _row(1)], adapter=ADAPTER, started_at=START, rate_rows=rates)
    assert p.accounting is Accounting.RECONCILED and Decimal(p.cost_usd) > 0
    one = pr.price_rows([_row(0)], adapter=ADAPTER, started_at=START, rate_rows=rates)
    assert Decimal(p.cost_usd) == 2 * Decimal(one.cost_usd)


def test_o1_a_provider_error_row_leaves_the_attempt_unreconciled_never_zero() -> None:
    p = pr.price_rows(
        [_row(0, "provider_error"), _row(1)], adapter=ADAPTER, started_at=START, rate_rows=rates
    )
    one = pr.price_rows([_row(1)], adapter=ADAPTER, started_at=START, rate_rows=rates)
    assert p.accounting is Accounting.UNRECONCILED
    assert p.cost_usd == one.cost_usd  # only the PARTIAL known part, the error's cost unknown
    alone = pr.price_rows(
        [_row(0, "provider_error")], adapter=ADAPTER, started_at=START, rate_rows=rates
    )
    assert alone.accounting is Accounting.UNRECONCILED and alone.cost_usd == "0"


def test_no_applicable_rate_card_is_unreconciled_with_nothing_known() -> None:
    p = pr.price_rows([_row(0)], adapter=ADAPTER, started_at=START, rate_rows=lambda: ())
    assert (p.accounting, p.cost_usd) == (Accounting.UNRECONCILED, None)


def test_usd_is_exact_and_never_rounded() -> None:
    assert pr.usd(Decimal("0.000123400")) == "0.0001234"
    assert pr.usd(Decimal("0")) == "0" and pr.usd(Decimal("1.50")) == "1.5"
    assert pr.usd(Decimal("0.0000000000001")) is None  # more places than the grammar: not exact


# --- write-once reconciliation evidence ----------------------------------------------------------


def rec(aid, *, role="qualification", result="reconciled", amount="0.03", ref="invoice INV-0042"):
    return rc.check(
        {
            "format": rc.RECONCILIATION_FORMAT,
            "format_version": rc.RECONCILIATION_VERSION,
            "attempt_id": aid,
            "role": role,
            "result": result,
            "amount_usd": amount,
            "source_category": "usage_record",
            "reference": ref,
            "recorded_at": "2027-01-11T09:00:00Z",
        }
    )


def test_evidence_is_write_once_and_an_identical_repeat_is_a_no_op(tmp_path) -> None:
    aid = str(uuid.UUID(int=31, version=4))
    first = rc.retain(tmp_path, rec(aid))
    raw = (tmp_path / f"{aid}.json").read_bytes()
    assert rc.retain(tmp_path, rec(aid)) == first
    with pytest.raises(rc.ReconciliationError, match="different reconciliation"):
        rc.retain(tmp_path, rec(aid, amount="0.04"))
    assert (tmp_path / f"{aid}.json").read_bytes() == raw


@pytest.mark.parametrize(
    "change",
    [
        {"amount_usd": None},
        {"result": "unresolved"},  # an unresolved one has no amount
        {"source_category": "a_guess"},
        {"reference": "sk-ant-api03-abcdef"},
        {"reference": "Bearer abcdef"},
        {"reference": ""},
        {"role": "do_nothing"},
        {"attempt_id": "nope"},
        {"recorded_at": "yesterday"},
        {"format_version": 2},
        {"extra": 1},
    ],
)
def test_malformed_reconciliation_evidence_is_refused(change) -> None:
    doc = rec(str(uuid.UUID(int=31, version=4))).document()
    doc.update(change)
    with pytest.raises(rc.ReconciliationError):
        rc.check(doc)


def test_a_malformed_or_foreign_retained_document_fails_closed(tmp_path) -> None:
    aid = str(uuid.UUID(int=31, version=4))
    (tmp_path / f"{aid}.json").write_bytes(b"{}\n")
    with pytest.raises(rc.ReconciliationError):
        rc.read(tmp_path, aid)
    other = str(uuid.UUID(int=32, version=4))
    (tmp_path / f"{other}.json").write_bytes(du.canonical(rec(aid).document()))
    with pytest.raises(rc.ReconciliationError, match="another attempt"):
        rc.read(tmp_path, other)


def _unreconciled_qualification(tmp_path, cost="0.01"):
    qw = QWorld(tmp_path)
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, Accounting.UNRECONCILED, cost)
    return qw, loaded, aid


def test_qualification_reconciliation_retains_evidence_then_its_accounting(tmp_path) -> None:
    qw, loaded, aid = _unreconciled_qualification(tmp_path)
    loaded = rc.reconcile_qualification(loaded, rec(aid))
    assert (loaded.qdir / q.RECONCILIATIONS_DIR / f"{aid}.json").exists()
    last = q.parse(loaded.raw)[-1]
    assert (last["kind"], last["accounting"], last["cost_usd"]) == (
        "attempt_accounted",
        "reconciled",
        "0.03",
    )
    assert loaded.state.reconciliations == [(aid, Accounting.RECONCILED, "0.03")]
    assert rc.verify_accounting(loaded.state.reconciliations, loaded.qdir / "reconciliations") == ()


def test_no_accounting_event_without_its_retained_evidence(tmp_path, monkeypatch) -> None:
    qw, loaded, aid = _unreconciled_qualification(tmp_path)

    def boom(*a, **k):
        raise OSError("injected evidence write failure")

    monkeypatch.setattr(rc, "retain", boom)
    with pytest.raises(OSError):
        rc.reconcile_qualification(loaded, rec(aid))
    assert q.read(loaded.qdir).raw == loaded.raw  # no event: the evidence comes first


def test_a_crash_after_the_evidence_is_completed_by_repeating_it(tmp_path, monkeypatch) -> None:
    qw, loaded, aid = _unreconciled_qualification(tmp_path)

    def crash(*a, **k):
        raise RuntimeError("process died before the accounting event")

    monkeypatch.setattr(q, "record_accounting", crash)
    with pytest.raises(RuntimeError):
        rc.reconcile_qualification(loaded, rec(aid))
    monkeypatch.undo()
    fresh = q.read(loaded.qdir)
    assert fresh.state.attempts[aid].accounting is Accounting.UNRECONCILED
    assert (
        rc.verify_accounting([(aid, Accounting.RECONCILED, "0.03")], fresh.qdir / "reconciliations")
        == ()
    )
    # a conflicting second one: since QR-RV1 (owner ruling, M14B-4) an input that differs from
    # evidence retained without its event is RetainedReconciliationMismatch (exit 14), never a
    # ReconciliationError (12), and nothing is written
    with pytest.raises(rc.RetainedReconciliationMismatch, match="differs"):
        rc.reconcile_qualification(fresh, rec(aid, amount="0.05"))
    assert q.read(loaded.qdir).raw == fresh.raw
    done = rc.reconcile_qualification(fresh, rec(aid))
    assert done.state.attempts[aid].accounting is Accounting.RECONCILED


def test_a_reconciliation_below_the_known_cost_or_of_a_final_attempt_is_refused(tmp_path) -> None:
    qw, loaded, aid = _unreconciled_qualification(tmp_path, cost="0.10")
    with pytest.raises(rc.ReconciliationError, match="below"):
        rc.reconcile_qualification(loaded, rec(aid, amount="0.05"))
    loaded = rc.reconcile_qualification(loaded, rec(aid, amount="0.10"))
    with pytest.raises(rc.ReconciliationError, match="only an UNRECONCILED"):
        rc.reconcile_qualification(loaded, rec(aid, amount="0.10"))


def test_unresolved_is_retained_and_exhausts_the_cap(tmp_path) -> None:
    qw, loaded, aid = _unreconciled_qualification(tmp_path)
    loaded = rc.reconcile_qualification(loaded, rec(aid, result="unresolved", amount=None))
    assert loaded.state.attempts[aid].accounting is Accounting.UNRESOLVED
    assert q.parse(loaded.raw)[-1]["cost_usd"] is None


def test_verify_accounting_finds_missing_or_mismatched_evidence(tmp_path) -> None:
    aid = str(uuid.UUID(int=31, version=4))
    assert rc.verify_accounting([(aid, Accounting.RECONCILED, "0.03")], tmp_path) == (
        f"reconciliation_evidence_missing:{aid}",
    )
    rc.retain(tmp_path, rec(aid))
    assert rc.verify_accounting([(aid, Accounting.RECONCILED, "0.04")], tmp_path) == (
        f"reconciliation_evidence_mismatch:{aid}",
    )


def test_the_campaign_reconciliation_path_feeds_b1_unchanged(tmp_path) -> None:
    assert FIELDS[EventKind.ATTEMPT_ACCOUNTED] == ("reservation_id", "accounting", "cost_usd")
    w = World(tmp_path)
    log = AnchoredLog(w.anchor)
    rid = log.attempt("complete")
    log.accounted(rid, accounting="unreconciled", cost="0.02")
    old = log.write(w.manifest)
    raw = rc.reconcile_campaign(
        w.manifest,
        old,
        rec(rid, role="phase_a", amount="0.30"),
        campaign_dir=w.campaign,
        qualification_run_ids=frozenset(),
    )
    assert (w.campaign / "reconciliations" / f"{rid}.json").exists()
    added = parse_manifest(raw)[len(parse_manifest(old)) :]
    assert [e["kind"] for e in added] == ["attempt_accounted", "campaign_stopped"]  # A18.4 overrun
    assert added[1]["reasons"] == ["admission_or_budget"]
    assert rc.campaign_reconciliations(raw) == [(rid, Accounting.RECONCILED, "0.30")]
    assert (
        rc.verify_accounting(rc.campaign_reconciliations(raw), w.campaign / "reconciliations") == ()
    )


# --- Q7: the current provider identity -----------------------------------------------------------


class KeysOnly(Mapping):
    """An environment whose values can't be read: only its key names can be listed."""

    def __init__(self, *names: str) -> None:
        self._names = names

    def __getitem__(self, key):
        raise AssertionError("the provider key's value was read")

    def __iter__(self):
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)

    def get(self, key, default=None):
        raise AssertionError("the provider key's value was read")

    def values(self):
        raise AssertionError("values were read")

    def items(self):
        raise AssertionError("values were read")


def test_the_retained_declaration_with_the_variable_present_is_the_identity() -> None:
    section = idn.current_provider_section(
        (capacity_proof(),), KeysOnly("PATH", idn.PROVIDER_KEY_ENV)
    )
    assert section == {"name": "anthropic", "identity": PROVIDER_ID}


def test_without_the_variable_there_is_no_current_identity() -> None:
    assert idn.current_provider_section((capacity_proof(),), KeysOnly("PATH")) is None


def test_no_single_retained_declaration_is_no_identity() -> None:
    env = KeysOnly(idn.PROVIDER_KEY_ENV)
    assert idn.current_provider_section((), env) is None
    assert idn.current_provider_section((capacity_proof(), capacity_proof()), env) is None
    assert idn.current_provider_section((b"not a proof",), env) is None


def _admit(w, proofs, env):
    ev = w.evidence()
    ev["provider"] = idn.current_provider_section(proofs, env)
    return evaluate_qualification_admission(
        attempt_id=str(uuid.UUID(int=41, version=4)),
        unit=("bad-deployment-config", 0, 0),
        qualification_anchor=w.anchor,
        campaign_dir=w.campaign,
        evidence=ev,
        capacity_proofs=proofs,
        ledger_entries=[],
        now=NOW,
    )


def test_identity_admission_outcomes(tmp_path) -> None:
    w = World(tmp_path)
    env = KeysOnly(idn.PROVIDER_KEY_ENV)
    assert _admit(w, (capacity_proof(),), env).accepted
    missing = _admit(w, (capacity_proof(),), KeysOnly())
    assert {f.reason.value for f in missing.failures} == {"provider_identity_missing"}
    wrong = _admit(w, (capacity_proof(identity="anthropic-console-api-key-name:other"),), env)
    reasons = {f.reason.value for f in wrong.failures}
    assert {"provider_identity_mismatch", "provider_capacity_proof_other_identity"} <= reasons
    assert not wrong.accepted and not missing.accepted


def test_a_key_substitution_under_the_same_declaration_is_not_claimed_detectable(
    monkeypatch,
) -> None:
    """A19.7's accepted limitation: two different values under the same declaration give the
    same identity. (Both values are fixed placeholders, never a key.)"""
    import os

    monkeypatch.setenv(idn.PROVIDER_KEY_ENV, PLACEHOLDER + "-a")
    a = idn.current_provider_section((capacity_proof(),), os.environ)
    monkeypatch.setenv(idn.PROVIDER_KEY_ENV, PLACEHOLDER + "-b")
    b = idn.current_provider_section((capacity_proof(),), os.environ)
    assert a == b == {"name": "anthropic", "identity": PROVIDER_ID}


def test_the_identity_code_never_touches_a_value_or_hashes_anything() -> None:
    src = inspect.getsource(idn)
    for forbidden in (
        "environ[",
        "environ.get",
        ".get(",
        "hashlib",
        "sha256",
        "getenv",
        ".values(",
    ):
        assert forbidden not in src, forbidden


# --- the request gate's journal conditions, directly at the client seam --------------------------


def _durable_gate(tmp_path):
    from safeops.experiment.campaign.execution import provider as pv

    clock = Clock()
    server = Server(valid_action(), clock=clock)
    marker = du.AgentStageMarker(
        tmp_path, attempt_id=AID, run_id=RID, clock=lambda: "2027-01-01T00:00:00Z"
    )
    marker.persist()
    j = du.CallJournal(tmp_path, attempt_id=AID, run_id=RID, clock=lambda: "2027-01-01T00:00:00Z")
    gate = pv.RequestGate(marker, j)
    return pv, server, j, gate, pv.GuardedClient(gate, server.client())


def test_the_gate_refuses_once_the_journal_failed(tmp_path) -> None:
    """Even where a recorder error is swallowed, a failed journal stops every later request."""
    pv, server, j, gate, client = _durable_gate(tmp_path)
    j.fail("injected")
    with pytest.raises(pv.ProviderRequestRefused, match="journal failed"):
        client.messages.stream(model="m", max_tokens=1, messages=[])
    assert server.bodies == []


def test_the_gate_refuses_while_an_earlier_call_is_unjournaled(tmp_path) -> None:
    pv, server, j, gate, client = _durable_gate(tmp_path)
    gate.let_through = 1  # one request went out and its row is not durable yet (count 0)
    with pytest.raises(pv.ProviderRequestRefused, match="not yet durable"):
        client.messages.stream(model="m", max_tokens=1, messages=[])
    assert server.bodies == [] and j.failed is not None
