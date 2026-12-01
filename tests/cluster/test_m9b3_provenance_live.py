"""Milestone 9B-3, live and read-only: the Kubernetes server-version provenance boundary and the
live testbed's clean state. Run by node id with SAFEOPS_CLUSTER_TESTS=1 only (never `make
cluster-test`, never with the provider opted in).

No runner stage runs: no reset, no load, no fault, no gate, no executor, no remediation, no
provider request. The configuration is loaded once, when a test runs, never at import. The
credentials are the production ones for each path: server-version provenance is harness
provenance, read with Phase.RUNTIME (ProvenanceSource's own choice); nothing here uses
Phase.EXECUTOR.
"""

from __future__ import annotations

import json
import os

import pytest

import safeops.cluster
from safeops.cluster import ClusterConfig, Kubectl, Phase

pytestmark = pytest.mark.skipif(
    os.environ.get("SAFEOPS_CLUSTER_TESTS") != "1",
    reason="live cluster (Milestone 9B-3, read-only): SAFEOPS_CLUSTER_TESTS=1, by node id",
)

STABILITY = "testbed not stable within the stabilization window"


@pytest.fixture
def cluster() -> ClusterConfig:
    """One ClusterConfig, loaded now (at test execution), never at module import."""
    assert os.environ.get("SAFEOPS_PROVIDER_TESTS") != "1", "cluster acceptance is provider-free"
    return safeops.cluster.load_cluster_config()


def _direct_server_version(cluster: ClusterConfig) -> str:
    """Proof A: the runtime (harness) identity reads the real server version; any credential,
    context or network failure raises here, never swallowed."""
    runtime = Kubectl(cluster, Phase.RUNTIME)
    return json.loads(runtime.read("version", "-o", "json"))["serverVersion"]["gitVersion"]


def test_the_runtime_identity_reads_the_real_server_version(cluster) -> None:
    version = _direct_server_version(cluster)
    assert version.startswith("v1.")
    print(f"\nM9B3-CLUSTER direct server version {version} (Phase.RUNTIME)")


def test_bound_runtime_provenance_reads_real_server_version_without_runner_stages(
    cluster, monkeypatch
) -> None:
    """Proof B: the production ProvenanceSource, given the bound config and no client, builds its
    own client through safeops.cluster.Kubectl (the name _kubernetes_version imports at call
    time). The spy records what that construction received and delegates to the real class,
    so the real runtime credential and the real cluster are used. Its identity capture is the
    proof of binding; the refusing loader is only a tripwire for a future regression (with
    cluster= given, the current code can't reach it)."""
    from safeops.experiment.records import ProvenanceSource

    direct = _direct_server_version(cluster)
    captured: list[tuple] = []
    fallback_calls: list = []
    real_kubectl = safeops.cluster.Kubectl

    def spy(cfg, phase, *args, **kwargs):
        captured.append((cfg, phase))
        return real_kubectl(cfg, phase, *args, **kwargs)

    def refuse(*args, **kwargs):
        fallback_calls.append(args)
        raise AssertionError("ProvenanceSource read config/cluster.yaml instead of its binding")

    monkeypatch.setattr(safeops.cluster, "Kubectl", spy)
    monkeypatch.setattr(safeops.cluster, "load_cluster_config", refuse)
    source = ProvenanceSource(cluster=cluster)  # kubectl=None: the production construction
    assert source._kubectl is None
    version = source._kubernetes_version()
    assert version is not None and version == direct
    ((cfg, phase),) = captured
    assert cfg is cluster and phase is Phase.RUNTIME
    assert fallback_calls == []
    print(f"\nM9B3-CLUSTER provenance server version {version}; captured cfg is cluster; RUNTIME")


def test_live_environment_is_clean_without_reset_or_workload_start(cluster) -> None:
    """EnvironmentManager.verify_clean_state() only: stabilization wait, snapshot diff, chaos and
    unexpected objects, node residue. All reads. Dependencies are explicit: the bound cluster,
    the bound topology condition, and image_check=False (the image lock is separately owned).
    A first result whose only problem is the stabilization timeout is retried once, through the
    same read-only path; a ConfigurationError is misconfiguration and propagates as such."""
    from safeops.environment.manager import EnvironmentManager
    from safeops.topology import load_topology_condition

    env = EnvironmentManager(
        cluster=cluster, topology=load_topology_condition().topology, image_check=False
    )
    first = env.verify_clean_state()
    outcome = "clean" if first.clean else None
    result = first
    if not first.clean and all(p.startswith(STABILITY) for p in first.problems):
        print(f"\nM9B3-CLUSTER first result: stabilization timeout {list(first.problems)}")
        result = env.verify_clean_state()
        outcome = "clean after one stabilization retry" if result.clean else None
    if outcome is None:
        stability_only = all(p.startswith(STABILITY) for p in result.problems)
        outcome = "persistent stabilization timeout" if stability_only else "dirty residue"
    print(f"\nM9B3-CLUSTER clean state: {outcome}; problems {list(result.problems)[:10]}")
    assert result.clean, outcome
