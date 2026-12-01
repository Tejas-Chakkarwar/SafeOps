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
    reason="the kubectl guard is opted out: this would be a real kubectl process",
)
def test_a_real_production_kubectl_is_refused_once(tmp_path, offline_guards) -> None:
    """A real production Kubectl, built with its default runner (nothing injected into it),
    runs one real read through its own exec path; the guard refuses the process."""
    cfg = load_cluster_config()
    kubeconfig = tmp_path / "reader.kubeconfig"  # never read: identity verification is off
    k = Kubectl(cfg, Phase.READER, kubeconfig=kubeconfig, verify_identity=False)
    before = offline_guards.counts["kubectl"]["actual"]
    offline_guards.expect("kubectl")
    with pytest.raises(BaseException) as exc:
        k.read("get", "pods", "-n", cfg.namespace)
    assert type(exc.value).__name__ == "LiveKubectlRefused"
    assert "kubectl" in str(exc.value)
    assert offline_guards.counts["kubectl"]["actual"] == before + 1
