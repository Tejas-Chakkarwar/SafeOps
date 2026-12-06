"""Decision 0041 in the qualification harness: the collector's lifecycle around the workload,
incomplete evidence as an evidence-read stop, teardown on every path, version-2 bundles for
every family, the §12 gate's defense in depth, the corrected documentation and the
information wall. Offline: the M11B-4b rig with its FakeCollector."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from safeops.experiment.qualification import continuity as C
from safeops.experiment.qualification import harness as H
from safeops.experiment.qualification import inspect as I
from safeops.experiment.qualification import protocol as P
from safeops.experiment.qualification import state as S
from safeops.experiment.qualification.bundle import SeedBundle
from safeops.faults.spec import qualification_seeds
from tests.m11b4b_fakes import Rig, family_rig, passing_evidence

RUN = "00000000-0000-4000-8000-0000000000ff"
REPO = Path(__file__).resolve().parent.parent
ENV = P.OutcomeClass.ENVIRONMENT_STOP


def seed(tmp_path, monkeypatch, fault_id, *, evidence=None, rig_hook=None):
    passing_evidence(monkeypatch, overrides=evidence)
    rig = Rig(tmp_path, fault_id)
    if rig_hook:
        rig_hook(rig)
    b = rig.harness.run_seed(P.family_of(fault_id), fault_id, 0, RUN)
    return rig, b


def _timeline(rig):
    real = rig.workload.start_workload

    def start():
        rig.collector_calls.append(("load",))
        real()

    rig.workload.start_workload = start


# --- lifecycle (0041 A1, A2) ----------------------------------------------------------------------


@pytest.mark.parametrize("fault_id", [P.NETWORK, P.UPSTREAM])
def test_the_collector_starts_before_the_load_and_finalizes_once_at_the_read(
    tmp_path, monkeypatch, fault_id
):
    rig, b = seed(tmp_path, monkeypatch, fault_id, rig_hook=_timeline)
    names = [c[0] for c in rig.collector_calls]
    # workload_started_at is recorded once start_workload() has returned (2026-12-06 fix)
    assert names == ["start", "load", "workload", "finalize", "close"]
    (collector,) = rig.collectors
    e = C.DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
    assert e.not_before == collector.not_before and e.complete
    assert e.decision_read_time > e.fired_at == b.alert.fired_at
    assert e.injected_at == b.fault.injected_at
    assert b.outcome.outcome is P.OutcomeClass.PASS and b.bundle_version == 2


def test_network_and_upstream_take_their_classes_from_the_same_collector(tmp_path, monkeypatch):
    _, net = seed(tmp_path / "n", monkeypatch, P.NETWORK)
    _, up = seed(tmp_path / "u", monkeypatch, P.UPSTREAM)
    n, u = (C.DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
            for b in (net, up))  # fmt: skip
    assert n.delayed and not n.unavailable and u.unavailable and not u.delayed
    assert type(n) is type(u) and n.instances and u.instances


def test_non_dependency_faults_build_no_collector(tmp_path, monkeypatch):
    rig, b = seed(tmp_path, monkeypatch, "bad-deployment-config")
    assert rig.collectors == [] and b.distinctness_evidence is None


def test_a_collector_that_can_t_start_stops_the_seed_before_any_load(tmp_path, monkeypatch):
    def broken(rig):
        real = rig.harness.dependency_collector

        def make(nb):
            c = real(nb)
            c.start_error = I.InspectionUnavailable("the orders-a follower exited (1)")
            return c

        rig.harness.dependency_collector = make

    rig, b = seed(tmp_path, monkeypatch, P.NETWORK, rig_hook=broken)
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, "infrastructure_failure")
    assert "collector didn't start" in b.outcome.detail
    assert "start" not in rig.workload.calls and b.distinctness_evidence is None
    assert ("close",) in rig.collector_calls


# --- incomplete evidence is an evidence-read stop (0041 §10, §13) ---------------------------------


@pytest.mark.parametrize("fault_id", [P.NETWORK, P.UPSTREAM])
def test_incomplete_evidence_stops_the_seed_and_is_kept(tmp_path, monkeypatch, fault_id):
    rig, b = seed(tmp_path, monkeypatch, fault_id,
                  evidence={"distinct": lambda f, r: {"incomplete": True}})  # fmt: skip
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, "infrastructure_failure")
    assert "§12 dependency evidence incomplete" in b.outcome.detail
    assert not b.outcome.counts_against_fault
    e = C.DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
    assert not e.complete and e.incomplete_reasons and not e.delayed and not e.unavailable
    assert ("close",) in rig.collector_calls


def test_upstream_positive_lines_don_t_rescue_an_incomplete_collector(tmp_path, monkeypatch):
    _, b = seed(tmp_path, monkeypatch, P.UPSTREAM,
                evidence={"distinct": lambda f, r: {"incomplete": True, "pre": 4}})  # fmt: skip
    e = C.DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
    assert b.outcome.outcome is ENV and not e.unavailable
    assert e.failures.whole_interval_count >= 3  # the real positive lines are preserved


def test_a_post_alert_failure_is_evidence_not_a_seed_stop(tmp_path, monkeypatch):
    _, b = seed(tmp_path, monkeypatch, P.NETWORK,
                evidence={"distinct": lambda f, r: {"post": 1}})  # fmt: skip
    e = C.DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
    assert b.outcome.outcome is P.OutcomeClass.PASS  # the gate judges it, not the seed
    assert e.complete and not e.delayed and e.failures.post_alert_count == 1


def test_pre_alert_onset_failures_keep_a_network_seed_delayed(tmp_path, monkeypatch):
    _, b = seed(tmp_path, monkeypatch, P.NETWORK,
                evidence={"distinct": lambda f, r: {"pre": 5}})  # fmt: skip
    e = C.DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
    assert e.delayed and e.failures.pre_alert_count == 5


# --- teardown on every path (0041 A1; the amendment's BaseException rule) -------------------------


def _raise_in_load(exc):
    def hook(rig):
        def start():
            raise exc

        rig.workload.start_workload = start

    return hook


def test_an_interrupted_seed_closes_its_followers_and_still_interrupts(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, P.NETWORK)
    _raise_in_load(KeyboardInterrupt())(rig)
    with pytest.raises(KeyboardInterrupt):
        rig.harness.run_seed("C4", P.NETWORK, 0, RUN)
    assert rig.collector_calls[-1] == ("close",)


def test_a_start_that_fails_keeps_the_conservative_cleanup_and_records_no_start(
    tmp_path, monkeypatch
):
    """run["loaded"] is set before the call (a lost response may still have started the load),
    so the generator is stopped; workload_started_at is never recorded for a failed start."""
    rig, b = seed(tmp_path, monkeypatch, P.NETWORK,
                  rig_hook=_raise_in_load(RuntimeError("response lost")))  # fmt: skip
    assert "stop" in rig.workload.calls
    assert not any(c[0] == "workload" for c in rig.collector_calls)
    assert rig.collectors[0].workload_started_at is None


@pytest.mark.parametrize("fault_id", [P.NETWORK, P.UPSTREAM])
def test_an_instance_that_was_never_followed_stops_the_seed(tmp_path, monkeypatch, fault_id):
    _, b = seed(tmp_path, monkeypatch, fault_id, evidence={
        "distinct": lambda f, r: {"unfollowed": True, "pre": 0, "tracebacks": 0}})  # fmt: skip
    assert (b.outcome.outcome, b.outcome.cause) == (ENV, "infrastructure_failure")
    e = C.DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
    assert e.instances[0].attachments == 0 and e.instances[0].retained_records == 0
    assert not e.complete and any(C.NO_FOLLOWER in r for r in e.incomplete_reasons)


def test_a_failing_seed_closes_its_followers(tmp_path, monkeypatch):
    rig, b = seed(tmp_path, monkeypatch, P.UPSTREAM,
                  rig_hook=_raise_in_load(RuntimeError("generator crashed")))  # fmt: skip
    assert b.outcome.outcome is P.OutcomeClass.HARNESS_DEFECT
    assert rig.collector_calls[-1] == ("close",)


# --- version-2 bundles, version 1 untouched -------------------------------------------------------


@pytest.mark.parametrize(
    "fault_id",
    ["bad-deployment-config", "replica-count-zero", "pod-failure", P.NETWORK, P.UPSTREAM,
     "db-pool-exhaustion"],
)  # fmt: skip
def test_every_new_bundle_is_version_2(tmp_path, monkeypatch, fault_id):
    _, b = seed(tmp_path, monkeypatch, fault_id)
    assert b.bundle_version == 2
    assert (b.distinctness_evidence is not None) is (fault_id in (P.NETWORK, P.UPSTREAM))


def _v1_from(b) -> dict:
    data = json.loads(b.model_dump_json())
    data["bundle_version"] = 1
    data["distinctness_evidence"] = {  # the historical shape (what C4 d09d70db stored)
        "postgres_ready_endpoints": 1,
        "gateway_timeout_lines": 200,
        "database_failure_lines": 0,
        "orders_complete": False,
        "gateway_complete": False,
    }
    return data


def test_a_historical_version_1_bundle_still_loads_and_is_never_rewritten(tmp_path, monkeypatch):
    rig, b = seed(tmp_path, monkeypatch, P.NETWORK)
    v1 = SeedBundle.model_validate_json(json.dumps(_v1_from(b)))
    assert v1.bundle_version == 1 and H.dependency_evidence(v1) is None
    path = rig.store.seed_path(b)
    os.chmod(path, stat.S_IWUSR | stat.S_IRUSR)
    path.write_text(json.dumps(_v1_from(b)))
    os.chmod(path, 0o444)
    before = path.read_bytes()
    assert [s.bundle_version for s in rig.store.seeds()] == [1]
    assert path.read_bytes() == before


def _with_evidence(b, **changes) -> str:
    data = json.loads(b.model_dump_json())
    data["distinctness_evidence"].update(changes)
    return json.dumps(data)


@pytest.mark.parametrize(
    "changes",
    [{"delayed": False}, {"complete": False}, {"fault_id": P.UPSTREAM},
     {"fired_at": "2026-12-03T11:00:00Z"}, {"injected_at": "2026-12-03T11:00:00Z"}],
)  # fmt: skip
def test_contradictory_version_2_evidence_is_rejected(tmp_path, monkeypatch, changes):
    _, b = seed(tmp_path, monkeypatch, P.NETWORK)
    with pytest.raises(ValueError):
        SeedBundle.model_validate_json(_with_evidence(b, **changes))


def test_a_passing_dependency_seed_must_carry_its_evidence(tmp_path, monkeypatch):
    _, b = seed(tmp_path, monkeypatch, P.UPSTREAM)
    data = json.loads(b.model_dump_json())
    data["distinctness_evidence"] = None
    with pytest.raises(ValueError, match="carries its §12 collector evidence"):
        SeedBundle.model_validate_json(json.dumps(data))


def test_incomplete_evidence_can_only_be_an_evidence_read_stop(tmp_path, monkeypatch):
    """A passing bundle whose §12 evidence is valid but incomplete: only 0041 §10's rule can
    refuse it (every other item and check passed)."""
    _, b = seed(tmp_path, monkeypatch, P.NETWORK)
    data = json.loads(b.model_dump_json())
    data["distinctness_evidence"] = _incomplete(b).distinctness_evidence
    with pytest.raises(ValueError, match="evidence-read stop"):
        SeedBundle.model_validate_json(json.dumps(data))


# --- the gate: defense in depth writes no record (0041 A10) ---------------------------------------


def _incomplete(b):
    """The bundle with its §12 evidence turned incomplete (one retained record the follower
    never delivered), every derived value re-derived so the evidence itself still validates."""
    e = json.loads(json.dumps(b.distinctness_evidence))
    e["instances"][0].update(missing_records=1, full_match=False, gap=True, complete=False)
    instances = [C.InstanceEvidence.model_validate_json(json.dumps(i)) for i in e["instances"]]
    e["incomplete_reasons"] = C.evidence_reasons(
        C.DependencyEvidence.model_construct(
            instances=instances,
            ordering_problems=e["ordering_problems"],
            drain_result=e["drain_result"],
        )
    )
    e.update(complete=False, delayed=False, unavailable=False)
    C.DependencyEvidence.model_validate_json(json.dumps(e))  # still valid, just incomplete
    return SeedBundle.model_construct(**{**dict(b), "distinctness_evidence": e})


def _c4_seeds(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = family_rig(tmp_path)
    for family in ("C1", "C2", "C3"):
        rig.harness.run_family(family, rig.harness.global_preflight())
    return rig


def test_incomplete_evidence_reaching_the_gate_raises_before_any_record(tmp_path, monkeypatch):
    rig = _c4_seeds(tmp_path, monkeypatch)
    net = [rig.harness.run_seed("C4", P.NETWORK, s, RUN) for s in qualification_seeds(1)]
    up = [rig.harness.run_seed("C4", P.UPSTREAM, s, RUN) for s in qualification_seeds(1)]
    with pytest.raises(H._Stop) as exc:
        rig.harness.distinctness_gate(RUN, [_incomplete(net[0])] + net[1:] + up)
    assert exc.value.outcome is P.OutcomeClass.HARNESS_DEFECT
    assert exc.value.cause == "harness_exception" and "no gate record" in exc.value.detail
    assert rig.store.records("gates") == []
    # a bundle with no version-2 evidence at all is refused the same way
    with pytest.raises(H._Stop):
        rig.harness.distinctness_gate(RUN, [SeedBundle.model_construct(
            **{**dict(net[0]), "bundle_version": 1})] + net[1:] + up)  # fmt: skip


def test_the_family_run_then_stops_at_its_own_reference(tmp_path, monkeypatch):
    rig = _c4_seeds(tmp_path, monkeypatch)
    real = rig.harness.distinctness_gate

    def gate(family_run_id, seeds):
        return real(family_run_id, [_incomplete(seeds[0])] + seeds[1:])

    rig.harness.distinctness_gate = gate
    with pytest.raises(H.FamilyRunStopped, match="family-run:") as exc:
        rig.harness.run_family("C4", rig.harness.global_preflight())
    assert isinstance(exc.value, H.QualificationRefused)  # the CLI reports it, no traceback
    assert rig.store.records("gates") == [] and rig.store.records("calibration") == []
    (run,) = [r for r in rig.store.records("family-runs") if r.family == "C4"]
    state, detail = rig.harness.state("C4")
    assert state == S.STOPPED and f"family-run:{run.family_run_id}" in detail


# --- documentation and the information wall -------------------------------------------------------


def test_the_three_timing_docstrings_state_the_0041_rule():
    for obj in (H.evaluate_distinctness, I.gateway_evidence, S.DistinctnessGateRecord):
        doc = obj.__doc__ or ""
        assert "fired_at" in doc and "numeric" in doc, obj
        assert "no timing threshold" not in doc and "Timing is descriptive only" not in doc


def test_the_agent_tools_are_untouched_and_never_reach_the_stream():
    diff = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", "safeops/tools"], cwd=REPO, check=False
    )
    assert diff.returncode == 0, "safeops/tools changed"
    for root in ("safeops/tools", "safeops/agent", "safeops/models", "safeops/features",
                 "safeops/gate"):  # fmt: skip
        for path in (REPO / root).rglob("*.py"):
            text = path.read_text()
            assert "stream_logs" not in text and "qualification" not in text, path


def test_the_collector_is_behind_the_information_wall():
    from tests.test_information_wall import FORBIDDEN, _leaks, reachable_modules

    for protected in ("safeops.agent", "safeops.tools"):
        reachable = reachable_modules(REPO, "safeops", (protected,))
        assert "safeops.experiment.qualification.collector" not in reachable
        assert not _leaks(reachable, FORBIDDEN)
