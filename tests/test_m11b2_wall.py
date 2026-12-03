"""Milestone 11B-2: the information wall over the new infrastructure (design §6; 0033 §14,
§17, §A3).

None of these is agent-visible, and none can become so through an import:
- the node image inventory;
- the bad-image preflight and its result;
- the pause-image lookup;
- the chaos-object listing;
- the pod-image residue check.

The Alert, IncidentRuntimeContext, the extractor and the gate are unchanged (M11B-1's wall
tests still pin them).
"""

from __future__ import annotations

import dataclasses

from safeops.context import Alert, IncidentRuntimeContext
from tests.test_information_wall import FORBIDDEN, PROTECTED, REPO_ROOT, _leaks, reachable_modules

NEW_EVALUATOR_MODULES = (
    "safeops.environment.preflight",  # 0033 §A3
    "safeops.environment.node",  # the image inventory joins the 0012 residue checks
    "safeops.environment.manager",  # chaos listing, pod-image residue
)


def test_the_new_infrastructure_is_unreachable_from_the_agent_side() -> None:
    reachable = reachable_modules(REPO_ROOT, "safeops", PROTECTED)
    assert not _leaks(reachable, FORBIDDEN)
    for module in (*NEW_EVALUATOR_MODULES, "safeops.kind_pause"):
        assert module not in reachable, module


def test_the_evaluator_modules_sit_behind_a_forbidden_root() -> None:
    for module in NEW_EVALUATOR_MODULES:
        assert _leaks({module}, FORBIDDEN), module


def test_the_agent_visible_shapes_are_unchanged() -> None:
    assert [f.name for f in dataclasses.fields(Alert)] == [
        "alert_name",
        "namespace",
        "target_service",
        "symptom",
        "fired_at",
    ]
    assert [f.name for f in dataclasses.fields(IncidentRuntimeContext)] == [
        "alert",
        "topology",
        "now",
    ]


def test_the_reader_tools_project_no_pod_annotations() -> None:
    """PodChaos marks a pod with chaos-mesh.org annotations; get_pods' projection drops every
    annotation (0033 §14), so a Chaos identity on a pod can't reach the agent through it."""
    import json

    from safeops.tools.kube import _pod

    pod = {
        "metadata": {
            "name": "payment-6d4-a",
            "namespace": "testbed",
            "labels": {"app": "payment"},
            "annotations": {
                "chaos-mesh.org/podchaos-sx-0123456789ab": "registry.k8s.io/pause:3.10",
                "chaos-mesh.org/origin-image": "safeops-testbed:f94176c42488",
            },
        },
        "spec": {"containers": [{"name": "payment", "image": "registry.k8s.io/pause:3.10"}]},
        "status": {"phase": "Running"},
    }
    text = json.dumps(_pod(pod))
    for token in ("chaos-mesh.org", "sx-0123456789ab", "podchaos", "origin-image", "annotations"):
        assert token not in text, token
