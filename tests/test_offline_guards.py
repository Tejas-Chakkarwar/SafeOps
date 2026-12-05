"""The offline escape guards (tests/conftest.py), each driven through its production path.

Each self-test declares the one refusal it provokes; the session fails unless the guards'
actual refusals equal the declared ones, so any other test that reached a real provider or a
real kubectl process (and even swallowed the refusal) fails the suite. No request leaves the
process and no subprocess runs: the guards refuse before either happens.
"""

from __future__ import annotations

import pytest

from safeops.cluster import Kubectl, Phase, load_cluster_config
from safeops.models.adapter import make_client

PLACEHOLDER = "offline-placeholder-not-a-credential"


@pytest.mark.skipif(
    __import__("os").environ.get("SAFEOPS_PROVIDER_TESTS") == "1",
    reason="the provider guard is opted out: this would be a real request",
)
def test_a_real_provider_client_is_refused_once(monkeypatch, offline_guards) -> None:
    """The production client (make_client: SDK retries 0) with a key set: its one request
    reaches the SDK's real transport, which the guard refuses. Not retried, not converted."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)
    before = offline_guards.counts["provider"]["actual"]
    offline_guards.expect("provider")
    client = make_client()
    with pytest.raises(BaseException) as exc:
        with client.messages.stream(
            model="claude-sonnet-5-5", max_tokens=1, messages=[{"role": "user", "content": "x"}]
        ) as stream:
            stream.get_final_message()
    # conftest is importable as both `conftest` and `tests.conftest`: compare by name.
    assert type(exc.value).__name__ == "LiveProviderRequestRefused"
    assert offline_guards.counts["provider"]["actual"] == before + 1  # one attempt, no retry


@pytest.mark.skipif(
    __import__("os").environ.get("SAFEOPS_CLUSTER_TESTS") == "1",
    reason="the cluster guard is opted out: this would be a real kubectl process",
)
def test_a_real_production_kubectl_is_refused_once(tmp_path, offline_guards) -> None:
    """A real production Kubectl, built with its default runner (nothing injected into it),
    runs one real read through its own exec path; the guard refuses the process."""
    cfg = load_cluster_config()
    kubeconfig = tmp_path / "reader.kubeconfig"  # never read: identity verification is off
    k = Kubectl(cfg, Phase.READER, kubeconfig=kubeconfig, verify_identity=False)
    before = offline_guards.counts["cluster"]["actual"]
    offline_guards.expect("cluster")
    with pytest.raises(BaseException) as exc:
        k.read("get", "pods", "-n", cfg.namespace)
    assert type(exc.value).__name__ == "LiveClusterRefused"
    assert "kubectl" in str(exc.value)
    assert offline_guards.counts["cluster"]["actual"] == before + 1


_CLUSTER_OPTED_OUT = pytest.mark.skipif(
    __import__("os").environ.get("SAFEOPS_CLUSTER_TESTS") == "1",
    reason="the cluster guard is opted out: this would reach the real cluster",
)


def _refused(exc, offline_guards, before: int, what: str) -> None:
    assert type(exc.value).__name__ == "LiveClusterRefused" and what in str(exc.value)
    assert offline_guards.counts["cluster"]["actual"] == before + 1


@_CLUSTER_OPTED_OUT
def test_the_executor_identity_check_is_refused_once(tmp_path, offline_guards) -> None:
    """The production PATCH client, with a usable (fabricated) executor credential and its
    default runner: its API-server identity check's docker process is refused."""
    from safeops.kube_patch import ExecutorPatchClient
    from tests.m8b2_fakes import credentials, scratch_cfg

    cfg = credentials(scratch_cfg(tmp_path))
    before = offline_guards.counts["cluster"]["actual"]
    offline_guards.expect("cluster")
    with pytest.raises(BaseException) as exc:
        ExecutorPatchClient(cfg)
    _refused(exc, offline_guards, before, "docker")


@_CLUSTER_OPTED_OUT
def test_the_executor_patch_connection_is_refused_once(tmp_path, offline_guards) -> None:
    """The production PATCH client past its identity check (a fake docker answers), with its
    default connection: the HTTPS connection to the API server is refused before anything,
    the credential included, is sent."""
    from safeops.kube_patch import ExecutorPatchClient
    from tests.m8b2_fakes import ProcessCluster, credentials, scratch_cfg

    cfg = credentials(scratch_cfg(tmp_path))
    client = ExecutorPatchClient(cfg, runner=ProcessCluster())
    before = offline_guards.counts["cluster"]["actual"]
    offline_guards.expect("cluster")
    with pytest.raises(BaseException) as exc:
        client.patch(
            kind="Deployment",
            name="orders",
            namespace=cfg.namespace,
            patch_type="merge",
            body_json='{"spec": {"replicas": 2}}',
            timeout_s=5,
        )
    _refused(exc, offline_guards, before, "HTTPS connection")


@_CLUSTER_OPTED_OUT
def test_node_inspection_is_refused_once(offline_guards) -> None:
    """The production node inspector with its default runner: its docker process is refused."""
    from safeops.environment.node import NodeInspector

    before = offline_guards.counts["cluster"]["actual"]
    offline_guards.expect("cluster")
    with pytest.raises(BaseException) as exc:
        NodeInspector(load_cluster_config()).residue()
    _refused(exc, offline_guards, before, "docker")


@_CLUSTER_OPTED_OUT
def test_the_quarantine_rebuild_is_refused_once(offline_guards) -> None:
    """The production quarantine rebuild, nothing injected (no `rebuild=`, no fake `_run`): its
    first child, `python -m safeops.bootstrap down`, reaches the module seam the guard patched
    and is refused before any process exists. The refusal is a BaseException, so the rebuild's
    own (TimeoutExpired, OSError) handler doesn't turn it into QuarantineFailed, and `up` is
    never attempted. The manager is built bare (construction has no side effects) and
    quarantine_and_rebuild is not used, so no marker is written."""
    import sys

    from safeops.environment.manager import EnvironmentManager

    before = offline_guards.counts["cluster"]["actual"]
    offline_guards.expect("cluster")
    with pytest.raises(BaseException) as exc:
        EnvironmentManager()._default_rebuild()
    _refused(exc, offline_guards, before, sys.executable)  # one attempt: down only


@_CLUSTER_OPTED_OUT
def test_a_real_production_logs_stream_is_refused_once(tmp_path, offline_guards) -> None:
    """Decision 0041 A1: the long-lived `kubectl logs -f` seam. A production Kubectl built with
    its default streamer (subprocess.Popen, nothing injected) starts one follower; the guard
    refuses the process before Popen can reach the operating system, counted exactly once."""
    import subprocess

    cfg = load_cluster_config()
    k = Kubectl(cfg, Phase.READER, kubeconfig=tmp_path / "r.kubeconfig", verify_identity=False)
    assert k._stream is not subprocess.Popen  # the guard swapped the real streamer
    before = offline_guards.counts["cluster"]["actual"]
    offline_guards.expect("cluster")
    with pytest.raises(BaseException) as exc:
        k.stream_logs("logs", "-f", "--timestamps", "orders-a", "-c", "orders", "-n", cfg.namespace)
    _refused(exc, offline_guards, before, "kubectl")


def test_an_injected_fake_streamer_is_kept_and_never_refused(tmp_path, offline_guards) -> None:
    cfg = load_cluster_config()
    started = []

    def fake(args, **kw):
        started.append(args)
        return "fake-process"

    k = Kubectl(
        cfg, Phase.READER, kubeconfig=tmp_path / "r.kubeconfig", verify_identity=False,
        streamer=fake,
    )  # fmt: skip
    before = offline_guards.counts["cluster"]["actual"]
    assert k.stream_logs("logs", "-f", "orders-a", "-n", cfg.namespace) == "fake-process"
    assert offline_guards.counts["cluster"]["actual"] == before
    assert started[0][:5] == ["kubectl", "--kubeconfig", str(tmp_path / "r.kubeconfig"),
                              "--context", cfg.kube_context]  # fmt: skip
