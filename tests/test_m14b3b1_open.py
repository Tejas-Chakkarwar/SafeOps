"""M14B-3b-1 step 5: campaign `open` (0047 A19.1, A18.2, §9, §19; owner ruling for M14B-3a
Repair 1) and the coherent checkout observation (the B3a focused review's N-R3).

Offline: fabricated freezes, qualification manifests and checkouts (the B2/B3a fakes); git is a
fake runner. No provider, cluster or Docker."""

from __future__ import annotations

import inspect
import subprocess

import pytest
from m14b1_fakes import COMMIT, INSTANCE
from m14b2_fakes import NOW
from m14b3a_fakes import ALL_QUALIFIED, QWorld

from safeops.experiment.campaign import opening as op
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.execution import checkout as co
from safeops.experiment.campaign.manifest import Accounting, EventKind, parse_manifest
from safeops.experiment.campaign.state import Action
from safeops.experiment.source_tree import LOCATION_VARIABLES, STATUS_ARGV, git_argv

CLEAN = op.CheckoutObservation(head_commit=COMMIT, tree_clean=True)
AT = "2027-01-11T00:00:00Z"


@pytest.fixture
def qw(tmp_path) -> QWorld:
    return QWorld(tmp_path)


def succeeded(qw: QWorld, cost: str = "0.05") -> tuple[q.Loaded, str]:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, cost=cost)
    return q.close(loaded, at=qw.at()), rid


def do_open(qw: QWorld, observation=CLEAN, instance: str = INSTANCE) -> op.Opened:
    return op.open_campaign(
        manifest_path=qw.w.manifest,
        campaign_dir=qw.w.campaign,
        qualification_root=qw.root,
        observation=observation,
        cluster_instance=instance,
        at=AT,
    )


def settle(qw: QWorld, loaded: q.Loaded) -> q.Loaded:
    """What the qualification service does after every step (_settle): retain each required STOP,
    then close a success once the log authorizes it."""
    while loaded.state.required_stops:
        loaded = q.record_required_stop(loaded, at=qw.at())
    if loaded.state.close_basis_available() is q.QCloseBasis.SUCCEEDED:
        loaded = q.close(loaded, at=qw.at())
    return loaded


def refused(qw: QWorld, **kw) -> None:
    with pytest.raises(op.OpeningRefused):
        do_open(qw, **kw)
    assert not qw.w.manifest.exists()  # nothing written


# --- 1: the valid open ---------------------------------------------------------------------------


def test_1_qualification_success_and_the_pinned_checkout_open_one_event(qw) -> None:
    _, rid = succeeded(qw)
    opened = do_open(qw)
    assert opened.created and opened.trusted_run_ids == frozenset({rid})
    (event,) = parse_manifest(qw.w.manifest.read_bytes())
    assert event["kind"] == EventKind.CAMPAIGN_OPENED.value
    assert event["freeze_sha256"] == qw.w.anchor  # from the actual freeze bytes
    assert event["campaign_commit"] == COMMIT and event["cluster_instance"] == INSTANCE
    assert opened.state.anchored and opened.state.freeze_sha256 == qw.w.anchor


def test_open_ends_at_the_opening_state(qw) -> None:
    succeeded(qw)
    opened = do_open(qw)
    assert len(parse_manifest(opened.raw)) == 1  # no reservation, attempt, rebuild or review
    assert opened.state.next().action is Action.RESERVE  # what comes next, not done here
    assert not (qw.w.campaign / "rebuilds").exists()


# --- 2-6: qualification authority is require_qualification_success, exactly ----------------------


def test_2_an_unreconciled_qualification_refuses(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    settle(qw, qw.account(loaded, aid, Accounting.UNRECONCILED, cost="0.01"))
    refused(qw)


def test_3_an_unresolved_accounting_refuses(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    settle(qw, qw.account(loaded, aid, Accounting.UNRESOLVED, cost=None))
    refused(qw)


def test_4_an_unresolved_qualification_stop_refuses(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, cost="0.30")  # an overrun: one condition-5 STOP (A18.4)
    loaded = settle(qw, loaded)
    assert loaded.state.unresolved
    refused(qw)


def test_5_a_terminated_successful_qualification_refuses(qw) -> None:
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = settle(qw, qw.account(loaded, aid, cost="0.30"))  # the success's overrun STOP
    (stop,) = loaded.state.unresolved
    loaded = settle(qw, qw.review(loaded, stop, q.ReviewDisposition.TERMINATE))
    if loaded.state.close_basis_available() is q.QCloseBasis.FAILED:
        q.close(loaded, at=qw.at())
    refused(qw)


def test_5_a_terminated_qualification_refuses(qw) -> None:
    loaded, stop = qw.failed_attempt(qw.open())
    loaded = qw.review(loaded, stop, q.ReviewDisposition.TERMINATE)
    q.close(loaded, at=qw.at())
    refused(qw)


def _two_attempts(qw: QWorld, first: str, second: str) -> None:
    """A failed overrunning attempt, resumed, then a successful one: spend = first + second."""
    loaded = qw.open()
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=False)
    loaded = qw.account(loaded, aid, cost=first)
    while loaded.state.required_stops:
        loaded = q.record_required_stop(loaded, at=qw.at())
    for s in sorted(loaded.state.unresolved):
        loaded = qw.review(loaded, s)
    loaded, aid, rid = qw.started(loaded)
    loaded = qw.outcome(loaded, rid, ok=True)
    loaded = qw.account(loaded, aid, cost=second)
    while loaded.state.required_stops:
        loaded = q.record_required_stop(loaded, at=qw.at())
    for s in sorted(loaded.state.unresolved):
        loaded = qw.review(loaded, s)
    if loaded.state.close_basis_available() is q.QCloseBasis.SUCCEEDED:
        q.close(loaded, at=qw.at())


def test_6_spend_at_the_cap_is_exhausted_for_open_authority(qw) -> None:
    _two_attempts(qw, "0.40", "0.60")  # exactly $1.00: exhausted (the accepted reading)
    refused(qw)


def test_6_spend_below_the_cap_still_authorizes(qw) -> None:
    _two_attempts(qw, "0.40", "0.59")
    assert do_open(qw).created


def test_open_uses_require_qualification_success_and_nothing_else(qw, monkeypatch) -> None:
    succeeded(qw)
    calls = []
    real = op.require_qualification_success

    def spy(root, anchor):
        calls.append(anchor)
        return real(root, anchor)

    monkeypatch.setattr(op, "require_qualification_success", spy)
    do_open(qw)
    assert calls == [qw.w.anchor]
    src = inspect.getsource(op)
    assert "success_problems" not in src.split('"""', 2)[2]  # no duplicate success algorithm
    assert "q.read(" not in src and "qualification.read(" not in src


# --- 7-10: provenance and the freeze anchor ------------------------------------------------------


def test_7_a_dirty_tree_refuses(qw) -> None:
    succeeded(qw)
    refused(qw, observation=op.CheckoutObservation(COMMIT, False))


def test_8_a_moved_head_refuses(qw) -> None:
    succeeded(qw)
    refused(qw, observation=op.CheckoutObservation("2" * 40, True))
    refused(qw, observation=op.CheckoutObservation(None, True))


def test_9_a_freeze_mismatch_refuses(qw) -> None:
    succeeded(qw)
    (qw.w.campaign / "freeze.json").write_bytes(qw.w.freeze_raw + b" ")
    refused(qw)
    (qw.w.campaign / "freeze.json").unlink()
    refused(qw)


def test_10_no_caller_input_supplies_the_freeze_hash(qw) -> None:
    params = set(inspect.signature(op.open_campaign).parameters)
    assert params == {
        "manifest_path",
        "campaign_dir",
        "qualification_root",
        "observation",
        "cluster_instance",
        "at",
    }
    succeeded(qw)
    (qw.w.campaign / "freeze.sha256").write_text("0" * 64)  # a sibling file is no anchor
    assert do_open(qw).state.freeze_sha256 == qw.w.anchor


# --- 11-12: idempotency --------------------------------------------------------------------------


def test_11_an_identical_repeat_writes_nothing(qw) -> None:
    succeeded(qw)
    do_open(qw)
    before = qw.w.manifest.read_bytes()
    again = do_open(qw)
    assert not again.created and again.raw == before == qw.w.manifest.read_bytes()


def test_12_a_conflicting_repeat_fails_closed(qw) -> None:
    succeeded(qw)
    do_open(qw)
    before = qw.w.manifest.read_bytes()
    with pytest.raises(op.OpeningRefused, match="different campaign"):
        do_open(qw, instance="b" * 64)
    assert qw.w.manifest.read_bytes() == before


def test_a_later_qualification_change_never_rewrites_the_opening(qw) -> None:
    loaded, _ = succeeded(qw)
    do_open(qw)
    before = qw.w.manifest.read_bytes()
    loaded.manifest.write_bytes(loaded.raw + b"x")  # the qualification no longer reads
    with pytest.raises(op.OpeningRefused):
        do_open(qw)
    assert qw.w.manifest.read_bytes() == before


def test_open_refuses_an_unopened_qualification(qw) -> None:
    refused(qw)


# --- 13-14: the coherent observation -------------------------------------------------------------


def test_13_one_observation_feeds_both_provenance_layers(qw, monkeypatch) -> None:
    succeeded(qw)
    seen = {}
    real_gate, real_source = op.provenance_gate, op.parse_source

    def gate(surface, *, frozen_commit):
        seen["gate"] = (surface.head_commit, surface.tree_clean)
        return real_gate(surface, frozen_commit=frozen_commit)

    def source(value):
        seen["source"] = (value["commit"], value["tree_clean"])
        return real_source(value)

    monkeypatch.setattr(op, "provenance_gate", gate)
    monkeypatch.setattr(op, "parse_source", source)
    do_open(qw)
    assert seen["gate"] == seen["source"] == (COMMIT, True)


def test_observe_checkout_samples_git_once_each(tmp_path) -> None:
    calls = []

    def runner(argv, **kw):
        calls.append((argv, kw))
        out = COMMIT + "\n" if "rev-parse" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    obs = co.observe_checkout(tmp_path, runner=runner)
    assert obs == op.CheckoutObservation(COMMIT, True)
    # issue #11 (M14B-4b): the status probe is the one shared clean-tree argv; the M14 repair
    # (S5-OD1; decision 0051): both probes are fixed to the repository, location variables removed
    assert [a for a, _ in calls] == [
        list(git_argv(tmp_path, "rev-parse", "HEAD")),
        list(git_argv(tmp_path, *STATUS_ARGV[1:])),
    ]
    assert all(not set(kw["env"]) & set(LOCATION_VARIABLES) for _, kw in calls)
    assert all(kw["timeout"] == co.GIT_TIMEOUT_S and kw["check"] is False for _, kw in calls)


@pytest.mark.parametrize(
    ("rev", "status", "expected"),
    [
        ((0, COMMIT + "\n"), (0, " M x\n"), op.CheckoutObservation(COMMIT, False)),
        ((128, ""), (0, ""), op.CheckoutObservation(None, True)),
        ((0, COMMIT + "\n"), (1, ""), op.CheckoutObservation(COMMIT, False)),
        ((0, "\n"), (0, ""), op.CheckoutObservation(None, True)),
    ],
)
def test_observe_checkout_fails_closed(tmp_path, rev, status, expected) -> None:
    def runner(argv, **kw):
        code, out = rev if "rev-parse" in argv else status
        return subprocess.CompletedProcess(argv, code, out, "")

    assert co.observe_checkout(tmp_path, runner=runner) == expected


def test_observe_checkout_treats_a_git_failure_as_unreadable_and_dirty(tmp_path) -> None:
    def runner(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    assert co.observe_checkout(tmp_path, runner=runner) == op.CheckoutObservation(None, False)


@pytest.mark.parametrize(
    "obs",
    [
        op.CheckoutObservation(COMMIT, True),
        op.CheckoutObservation(COMMIT, False),
        op.CheckoutObservation("2" * 40, True),
        op.CheckoutObservation("2" * 40, False),
    ],
)
def test_14_coherent_inputs_never_reach_b3as_divergence_refusal(qw, obs) -> None:
    """Fed from one observation, the qualification surface and the admission evidence agree, so
    B3a's defensive 'two observations disagree' refusal is unreachable through this wiring; a
    provenance failure is the M14B-2 condition-6 refusal and STOP, exactly as before."""
    loaded = qw.open()
    loaded, _, _ = qw.reserve(loaded)
    admission = q.admit(
        loaded,
        campaign_dir=qw.w.campaign,
        surface=obs.family_surface(evaluated_commit=obs.head_commit, families=ALL_QUALIFIED),
        evidence=qw.w.evidence(source=obs.source_section()),
        capacity_proofs=(qw.w.proof,),
        now=NOW,
        at=qw.at(),
    )
    clean_at_commit = obs.head_commit == COMMIT and obs.tree_clean is True
    assert admission.decision.accepted is clean_at_commit
    if not clean_at_commit:
        kinds = [e["kind"] for e in q.parse(admission.loaded.raw)[-2:]]
        assert kinds == ["admission_refused", "qualification_stopped"]
