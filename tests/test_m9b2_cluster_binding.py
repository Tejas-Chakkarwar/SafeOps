"""Milestone 9B-2 post-closure review: one ClusterConfig per runner, credentials resolved lazily.

`build_runner()` loads config/cluster.yaml once and threads that pure value into every
run-owned consumer that reaches the cluster. None of them builds a Kubectl (which resolves its
phase credential) while wiring: each builds its own phase's client at its first cluster use,
from the bound value, and never reads config/cluster.yaml again. The factory path requires the
bound value at construction, so a runner that lacks it can't start a run.

Offline: credential files point at nothing, no kubectl process runs (conftest's cluster guard
would refuse it), no provider client is built.
"""

from __future__ import annotations

import inspect
from datetime import timedelta

import pytest

import safeops.cluster
from safeops.cluster import ClusterConfig, Kubectl, Phase
from safeops.experiment import runner as runner_module
from safeops.experiment.runner import ExperimentRunner
from safeops.models import adapter as adapter_module
from safeops.tools.reader import ToolContext
from tests.conftest import FIXED_TIME, clock_reading, scratch_cluster_config


def _refuse_loading(*args, **kwargs):
    raise AssertionError("config/cluster.yaml was read again after wiring")


@pytest.fixture
def bound(tmp_path, monkeypatch):
    """Config A: the real cluster config with every credential path in an empty directory, so
    resolving any phase credential would raise. build_runner loads it exactly once."""
    a = scratch_cluster_config(tmp_path / "state")
    loads: list = []

    def load(*args, **kwargs):
        loads.append(args)
        return a

    monkeypatch.setattr(safeops.cluster, "load_cluster_config", load)
    return a, loads


@pytest.fixture
def kubectls(monkeypatch) -> list[tuple]:
    """Every Kubectl constructed: (the ClusterConfig it was built from, its phase)."""
    built: list[tuple] = []
    real_init = Kubectl.__init__

    def spy(self, cfg, phase, *args, **kwargs):
        built.append((cfg, phase))
        real_init(self, cfg, phase, *args, **kwargs)

    monkeypatch.setattr(Kubectl, "__init__", spy)
    return built


# --- the constructor invariant ----------------------------------------------------------------


class Watched:
    """A component that records any use, to prove a refused constructor touched nothing."""

    def __init__(self, uses: list) -> None:
        self._uses = uses

    def __getattr__(self, name):
        self._uses.append(name)
        raise AssertionError(f"{name} was used")


def _parts(uses: list) -> dict:
    names = inspect.signature(ExperimentRunner.__init__).parameters
    skip = ("self", "topology", "agent", "agent_factory", "cluster")
    return {name: Watched(uses) for name in names if name not in skip}


def test_a_factory_without_a_cluster_is_refused_at_construction() -> None:
    """Before any run: no reset, no clock reading, no load, no injection, no provider client."""
    uses: list = []
    built: list = []
    with pytest.raises(TypeError, match="agent_factory requires cluster"):
        ExperimentRunner(**_parts(uses), agent_factory=lambda r, c: built.append(r))
    assert uses == [] and built == []


def test_an_injected_agent_needs_no_cluster(tmp_path) -> None:
    r = ExperimentRunner(**_parts([]), agent=object())
    assert r._cluster is None and r.agent_factory is None


def test_a_factory_with_a_cluster_is_legal(tmp_path) -> None:
    cfg = scratch_cluster_config(tmp_path)
    r = ExperimentRunner(**_parts([]), agent_factory=lambda r, c: None, cluster=cfg)
    assert r._cluster is cfg


# --- wiring resolves no credential ------------------------------------------------------------


def test_build_runner_resolves_no_kubernetes_credential(bound, kubectls, monkeypatch) -> None:
    """Config A's reader, harness (runtime) and executor credential files don't exist. Wiring
    still succeeds, because it builds no Kubectl and resolves no phase credential; hoisting a
    Kubectl(cluster, Phase.READER or RUNTIME) into build_runner fails here."""
    a, loads = bound
    for path in (a.reader_kubeconfig_path, a.harness_kubeconfig_path, a.executor_kubeconfig_path):
        assert not path.exists()
    resolved: list = []
    real = safeops.cluster.kubeconfig_for
    monkeypatch.setattr(
        safeops.cluster,
        "kubeconfig_for",
        lambda cfg, phase: resolved.append(phase) or real(cfg, phase),
    )
    monkeypatch.setattr(adapter_module, "make_client", _refuse_loading)
    r = runner_module.build_runner()
    assert kubectls == [] and resolved == [] and len(loads) == 1 and r._cluster is a
    # And the check is live: building either run-use client now would fail on config A.
    for phase in (Phase.READER, Phase.RUNTIME):
        with pytest.raises(safeops.cluster.CredentialError):
            Kubectl(a, phase)


def test_the_one_loaded_config_reaches_every_run_owned_consumer(bound, kubectls) -> None:
    """Identity, not equality: the very object build_runner loaded."""
    a, loads = bound
    r = runner_module.build_runner()
    assert len(loads) == 1 and kubectls == []
    assert r._cluster is a
    assert r.injector._cluster is a
    assert r.records.provenance._cluster is a
    assert r.environment._cfg is a
    assert r.workload._cluster is a
    assert r.executor.reader.cfg is a and r.executor.writer.cfg is a
    assert r.executor.namespace == r.alerts.namespace == a.namespace


# --- first use derives from the bound config, never a reload ------------------------------------


@pytest.fixture
def built_under_a(bound, kubectls, monkeypatch, tmp_path):
    """A runner wired under config A; afterwards every config load raises (config B would be
    whatever the file says next), and phase credentials resolve to a placeholder path so the
    lazy clients can be constructed. No kubectl process runs."""
    a, loads = bound
    r = runner_module.build_runner()
    monkeypatch.setattr(safeops.cluster, "load_cluster_config", _refuse_loading)
    placeholder = tmp_path / "placeholder.kubeconfig"
    monkeypatch.setattr(safeops.cluster, "kubeconfig_for", lambda cfg, phase: placeholder)
    return r, a, kubectls


def test_the_injectors_first_cluster_use_builds_from_the_bound_config(built_under_a) -> None:
    r, a, kubectls = built_under_a
    k = r.injector._k()
    assert kubectls == [(a, Phase.RUNTIME)] and k.cfg is a
    assert r.injector._ns() == a.namespace


def test_the_agent_stage_reader_builds_from_the_bound_config(built_under_a, monkeypatch) -> None:
    r, a, kubectls = built_under_a
    monkeypatch.setattr(ToolContext, "for_run", _refuse_loading)  # the standalone loader
    seen: list = []
    r.agent_factory = lambda recorder, tool_context: seen.append((recorder, tool_context))
    reading = clock_reading()
    r._agent_for_run({"model_calls": [], "clock_before_load": reading})
    ((recorder, ctx),) = seen
    assert kubectls == [(a, Phase.READER)] and ctx.kubectl.cfg is a
    assert ctx.kubectl.phase is Phase.READER and ctx.namespace == a.namespace
    assert ctx.topology is r._topology  # the bound topology, too
    assert ctx.not_before == reading.host_after


def test_the_version_provenance_builds_from_the_bound_config(built_under_a, monkeypatch) -> None:
    r, a, kubectls = built_under_a
    reads: list = []

    def read(self, *args, **kwargs):
        reads.append((self.cfg, args))
        return '{"serverVersion": {"gitVersion": "v1.37.0"}}'

    monkeypatch.setattr(Kubectl, "read", read)
    assert r.records.provenance._kubernetes_version() == "v1.37.0"  # reached the lookup
    assert kubectls == [(a, Phase.RUNTIME)] and reads == [(a, ("version", "-o", "json"))]


def test_the_environment_load_and_alert_use_the_bound_config(built_under_a) -> None:
    r, a, kubectls = built_under_a
    assert r.environment.cfg is a  # reset, snapshots and verification
    assert r.workload._proxy().cfg is a  # the load generator's harness path
    assert r.alerts.namespace == a.namespace
    assert kubectls == []  # still lazy: none of these needed a client yet


def test_the_reset_and_verify_configuration_check_uses_the_bound_config(built_under_a) -> None:
    """Every reset and every verify_clean_state starts with _configuration(), whose desired-state
    staleness check renders the manifests under a cluster configuration. It must be the bound
    one: this path re-read config/cluster.yaml until the Milestone 9 review."""
    r, a, kubectls = built_under_a
    # The image lock is a separate check over config A's (empty, scratch) state directory.
    r.environment._image_check = False
    desired_state, desired_objects, rbac = r.environment._configuration()  # loads raise
    assert desired_state is not None and desired_objects and rbac
    assert kubectls == []  # a configuration check, no cluster client


# --- per-run time stays per run --------------------------------------------------------------


def test_two_runs_share_the_bound_config_but_not_their_evidence_floor(built_under_a) -> None:
    r, a, kubectls = built_under_a
    seen: list = []
    r.agent_factory = lambda recorder, tool_context: seen.append(tool_context)
    first, second = clock_reading(), clock_reading(at=FIXED_TIME + timedelta(minutes=20))
    r._agent_for_run({"model_calls": [], "clock_before_load": first})
    r._agent_for_run({"model_calls": [], "clock_before_load": second})
    c1, c2 = seen
    assert c1.kubectl is not c2.kubectl  # a fresh reader client per run
    assert c1.kubectl.cfg is c2.kubectl.cfg is a  # from the one bound config
    assert (c1.not_before, c2.not_before) == (first.host_after, second.host_after)
    assert c1.not_before != c2.not_before


def test_the_cluster_config_is_a_pure_value() -> None:
    """What makes binding it at wiring safe: a frozen dataclass of strings and paths."""
    import dataclasses

    assert dataclasses.is_dataclass(ClusterConfig)
    assert ClusterConfig.__dataclass_params__.frozen
