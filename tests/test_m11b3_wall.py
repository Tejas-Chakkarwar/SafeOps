"""Milestone 11B-3: the information wall over the production catalog and its backends (design
§6; decision 0033 §5, §14, §17; 0034 §4.5).

- The new ground-truth modules (the frozen mechanism table and the backends) sit behind a
  forbidden root and are unreachable from the agent, extractor, gate and tools.
- The reader surface on fabricated pod-failure and network-delay evidence: the Chaos objects
  are named by the real run-derived name, and no tool output carries a Chaos Mesh kind, API
  group, annotation, object name, fault id, variant id or mechanism name. Kubelet's own
  messages about the pause image stay (authentic evidence, 0033 §14; 0023 §16).

Offline, fabricated objects only.
"""

from __future__ import annotations

import json

from safeops.faults.mechanisms import MECHANISMS, chaos_object_name
from safeops.tools import get_events, get_pods
from safeops.tools.canonical import canonical_json
from tests.m11b3_fakes import RUN_ID
from tests.test_information_wall import FORBIDDEN, PROTECTED, REPO_ROOT, _leaks, reachable_modules
from tests.test_m6_tools import by_verb, ctx_for, event, listing, pod

NAME = chaos_object_name(RUN_ID)
B3_MODULES = ("safeops.faults.mechanisms", "safeops.faults.backends")


def _catalog_truth() -> set[str]:
    tokens = {NAME, "chaos-mesh.org", "PodChaos", "NetworkChaos", "podchaos", "networkchaos"}
    for m in MECHANISMS.values():
        tokens |= {m.fault_id, m.action, *(vid for vid, _ in m.variants)}
    return tokens


def test_the_b3_modules_are_behind_the_wall() -> None:
    reachable = reachable_modules(REPO_ROOT, "safeops", PROTECTED)
    assert not _leaks(reachable, FORBIDDEN)
    for module in B3_MODULES:
        assert module not in reachable and _leaks({module}, FORBIDDEN), module


def test_pod_failure_evidence_reaches_the_agent_without_chaos_identity() -> None:
    failed = pod("payment-7c9-a", app="payment", ready=False, restarts=2)
    failed["metadata"]["annotations"] = {
        f"chaos-mesh.org/{NAME}": "registry.k8s.io/pause:3.10",
        "chaos-mesh.org/origin-image": "safeops-testbed:f94176c42488",
    }
    events = [
        event(
            "e-chaos",
            1,
            reason="Applied",
            kind="PodChaos",
            obj=NAME,
            api_version="chaos-mesh.org/v1alpha1",
            component="chaos-controller-manager",
            message=f"Successfully apply chaos for testbed/payment-7c9-a ({NAME})",
        ),
        event(
            "e-pulled",
            1,
            reason="Pulled",
            obj="payment-7c9-a",
            message='Container image "registry.k8s.io/pause:3.10" already present on machine',
        ),
        event(
            "e-restart",
            1,
            reason="Killing",
            obj="payment-7c9-a",
            message="Container payment definition changed, will be restarted",
        ),
    ]
    ctx, _ = ctx_for(
        by_verb({("get", "pods"): listing(failed), ("get", "events"): listing(*events)})
    )
    shown = canonical_json(get_pods(ctx, "testbed")) + canonical_json(get_events(ctx, "testbed", 5))
    for token in _catalog_truth():
        assert token not in shown, token
    assert "already present on machine" in shown  # kubelet's own message is kept, not filtered
    assert "definition changed" in shown


def test_network_delay_evidence_reaches_the_agent_without_chaos_identity() -> None:
    events = [
        event(
            "e-net",
            1,
            reason="Applied",
            kind="NetworkChaos",
            obj=NAME,
            api_version="chaos-mesh.org/v1alpha1",
            component="chaos-controller-manager",
        ),
        event("e-daemon", 1, reason="Injected", component="chaos-daemon", obj="postgres-0"),
        event("e-ok", 1, reason="Started", obj="postgres-0"),
    ]
    ctx, _ = ctx_for(by_verb({("get", "events"): listing(*events)}))
    out = get_events(ctx, "testbed", 5)
    assert [e["reason"] for e in out["events"]] == ["Started"]
    text = json.dumps(out)
    for token in _catalog_truth():
        assert token not in text, token
