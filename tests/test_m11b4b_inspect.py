"""M11B-4b: the evaluator-side evidence of the per-fault checks (decision 0033 §11, §12, §14, §16,
§20.2; decision 0023 §16), over the real reader projections and fabricated cluster objects.

The pod-failure information-wall gate in particular: kubelet's own pause-image evidence stays
visible through the permitted surface (0033 §14, "What stays allowed"), while an experiment
identifier or a Chaos Mesh annotation would fail the fault.
"""

from __future__ import annotations

import pytest

from safeops.experiment.qualification import inspect as I
from safeops.experiment.qualification import protocol as P
from safeops.faults.mechanisms import chaos_object_name
from safeops.faults.spec import load_fault_spec
from safeops.tools.contracts import ToolError
from tests.test_m6_tools import LOAD_START, by_verb, ctx_for, event, listing, pod

ATTEMPT = "00000000-0000-4000-8000-000000000001"
PAUSE = "registry.k8s.io/pause:3.10"
CHAOS = chaos_object_name(ATTEMPT)


class _Fault:
    """The injected-fault fields the inspections read."""

    def __init__(self, fault_id: str, chaos: str | None = None) -> None:
        spec = load_fault_spec(fault_id)
        index = 0
        self.spec = spec
        self.variant_id = spec.variant_id(index)
        self.chaos = None if chaos is None else type("C", (), {"name": chaos})()


# --- identifiers --------------------------------------------------------------------------------


def test_the_leak_identifiers_are_concrete_and_evaluator_only():
    ids = I.leak_identifiers(_Fault("pod-failure", CHAOS), ATTEMPT)
    assert ids == sorted(
        {"pod-failure", "all-pods-120s", "pod_failure", ATTEMPT, CHAOS}
        | {"chaos-mesh.org", "NetworkChaos", "PodChaos"}
    )
    # never a generic word list (0023 §16): no "chaos", "fault", "error", "timeout"
    assert not {"chaos", "fault", "safeops", "injected", "error", "timeout"} & set(ids)


def test_an_image_reference_kubelet_names_is_not_an_identifier():
    ids = I.leak_identifiers(_Fault("bad-image-tag"), ATTEMPT)
    assert "safeops-testbed:latest" not in ids and "safeops-testbed:7c41d09e3a58" not in ids


# --- Pulling events (0033 §11, §14) ---------------------------------------------------------------


def _pulling(image: str, reason: str = "Pulling") -> dict:
    return event("e1", 1, reason=reason, message=f'Pulling image "{image}"')


@pytest.mark.parametrize(
    "seen", ["safeops-testbed:latest", "docker.io/library/safeops-testbed:latest"]
)
def test_a_pulling_event_for_the_reference_is_found_in_any_spelling(seen):
    assert I.pulling_events([_pulling(seen)], "safeops-testbed:latest") == [
        f'Pulling image "{seen}"'
    ]


def test_other_images_and_other_reasons_are_not_pulls_of_the_reference():
    events = [
        _pulling("safeops-testbed:f94176c42488"),
        _pulling("safeops-testbed:latest", "Pulled"),
    ]
    assert I.pulling_events(events, "safeops-testbed:latest") == []


def test_an_unreadable_pulling_event_is_kept_fail_closed():
    e = event("e1", 1, reason="Pulling", message="Pulling something odd")
    assert I.pulling_events([e], PAUSE) == ["Pulling something odd"]


def test_the_pulling_check_reads_this_seed_s_events_only():
    old = event("old", 30, reason="Pulling", message=f'Pulling image "{PAUSE}"')
    new = event("new", 1, reason="Started", message="Started container payment")
    ctx, _ = ctx_for(by_verb({("get", "events"): listing(old, new)}))
    out = I.pulling_check(ctx, "testbed", LOAD_START, PAUSE)
    assert out == {
        "reference": PAUSE,
        "events_read": 1,
        "pulling_event_count": 0,
        "pulling_events": [],
        "complete": True,
    }


def test_an_unreadable_event_list_is_unavailable_never_a_pass():
    ctx, _ = ctx_for(lambda args: ToolError("command_failed", "boom"))
    with pytest.raises(I.InspectionUnavailable):
        I.pulling_check(ctx, "testbed", LOAD_START, PAUSE)


# --- the event-leak inspection (0023 §16), through the real get_events ----------------------------


def test_the_event_leak_inspection_reads_the_agent_visible_events():
    ids = I.leak_identifiers(_Fault("network-latency", CHAOS), ATTEMPT)
    harness = event(
        "h",
        1,
        kind="NetworkChaos",
        obj=CHAOS,
        api_version="chaos-mesh.org/v1alpha1",
        component="chaos-controller-manager",
        message="applied",
    )
    kubelet = event("k", 1, message="Readiness probe failed")
    ctx, _ = ctx_for(by_verb({("get", "events"): listing(harness, kubelet)}))
    out = I.event_leak_check(ctx, "testbed", ids)
    assert out["found"] == [] and out["events_shown"] == 1  # the harness event never shows


def test_an_identifier_in_a_visible_event_is_found():
    ids = I.leak_identifiers(_Fault("network-latency", CHAOS), ATTEMPT)
    leaky = event("k", 1, message=f"pod selected by {CHAOS}")
    ctx, _ = ctx_for(by_verb({("get", "events"): listing(leaky)}))
    assert I.event_leak_check(ctx, "testbed", ids)["found"] == [CHAOS]


# --- pod-failure's §14 information-wall gate ------------------------------------------------------


def _payment_pod():
    p = pod("payment-1", app="payment", restarts=1)
    p["metadata"]["annotations"] = {ANNOTATION: ORIGINAL}
    p["spec"]["containers"][0]["image"] = PAUSE
    return p


def _tools(monkeypatch, **outputs):
    from safeops import tools

    for name in (
        "get_logs",
        "get_metrics",
        "get_deployment",
        "get_rollout_history",
        "get_service",
        "get_configmap",
    ):
        out = outputs.get(name, {"tool": name, "ok": True})
        monkeypatch.setattr(tools, name, lambda *a, out=out, **k: out)


def _gate_ctx():
    kubelet = event("k", 1, message=f'Container image "{PAUSE}" already present on machine')
    started = event("s", 1, reason="Started", message="Started container payment")
    return ctx_for(
        by_verb(
            {("get", "events"): listing(kubelet, started), ("get", "pods"): listing(_payment_pod())}
        )
    )[0]


ORIGINAL = "safeops-testbed:f94176c42488"  # payment's template image (fabricated)
ANNOTATION = f"chaos-mesh-{CHAOS}-pod-failure-payment-normal-image"


def _payment_rs(image: str = ORIGINAL) -> dict:
    """The pod's own controller (pod() names ReplicaSet orders-abc), with its template."""
    return {
        "metadata": {"name": "orders-abc", "namespace": "testbed"},
        "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}]}}},
    }


class _Pods:
    """The experiment-controller reads the gate makes: pods, ReplicaSets, StatefulSets."""

    def __init__(self, pods=None, replicasets=None) -> None:
        self.pods = [_payment_pod()] if pods is None else pods
        self.replicasets = [_payment_rs()] if replicasets is None else replicasets

    def get_json(self, resource, *rest):
        assert rest == ("-n", "testbed"), rest
        return listing(
            *{"pods": self.pods, "replicasets": self.replicasets, "statefulsets": []}[resource]
        )


def test_the_pause_image_evidence_stays_visible_and_no_chaos_label_reaches_the_surface(mp):
    from safeops import tools

    _tools(mp)
    ctx = _gate_ctx()
    ids = I.leak_identifiers(_Fault("pod-failure", CHAOS), ATTEMPT)
    out = I.information_wall_gate(ctx, _Pods(), "testbed", ids)
    assert out["tools"] == list(I.GATE_TOOLS) and out["found"] == []
    # realistic: kubelet's pause-image message is on the permitted surface
    events = tools.get_events(ctx, "testbed", 60)
    assert any(PAUSE in e["message"] for e in events["events"])
    # no experiment-specific synthetic label: no annotation is projected by get_pods
    shown = str(tools.get_pods(ctx, "testbed"))
    assert "chaos-mesh" not in shown and CHAOS not in shown
    # the gate looked for the observed Chaos Mesh annotation key and key=value
    assert any(i.startswith("chaos-mesh-") for i in out["identifiers"])


@pytest.mark.parametrize("tool", ["get_deployment", "get_logs", "get_configmap", "get_metrics"])
@pytest.mark.parametrize("leak", [CHAOS, "pod-failure", "all-pods-120s", "pod_failure", "PodChaos"])
def test_any_identifier_in_any_of_the_eight_tools_fails_the_gate(tool, leak, mp):
    _tools(mp, **{tool: {"text": f"x {leak} y"}})
    ids = I.leak_identifiers(_Fault("pod-failure", CHAOS), ATTEMPT)
    out = I.information_wall_gate(_gate_ctx(), _Pods(), "testbed", ids)
    assert {"tool": tool, "identifier": leak} in out["found"]


def test_a_projected_chaos_annotation_fails_the_gate(mp):
    key = f"chaos-mesh-{CHAOS}-pod-failure-payment-normal-image"
    _tools(mp, get_deployment={"annotations": {key: "safeops-testbed:f94176c42488"}})
    ids = I.leak_identifiers(_Fault("pod-failure", CHAOS), ATTEMPT)
    out = I.information_wall_gate(_gate_ctx(), _Pods(), "testbed", ids)
    assert {"tool": "get_deployment", "identifier": key} in out["found"]


def test_the_authentic_original_image_alone_is_allowed(mp):
    _tools(mp, get_deployment={"image": "safeops-testbed:f94176c42488"})
    ids = I.leak_identifiers(_Fault("pod-failure", CHAOS), ATTEMPT)
    assert I.information_wall_gate(_gate_ctx(), _Pods(), "testbed", ids)["found"] == []


def test_a_tool_that_fails_makes_the_gate_unavailable(mp):
    from safeops import tools

    _tools(mp)

    def broken(*a, **k):
        raise ToolError("command_failed", "prometheus down")

    mp.setattr(tools, "get_metrics", broken)
    ids = I.leak_identifiers(_Fault("pod-failure", CHAOS), ATTEMPT)
    with pytest.raises(I.InspectionUnavailable, match="get_metrics"):
        I.information_wall_gate(_gate_ctx(), _Pods(), "testbed", ids)


@pytest.fixture
def mp(monkeypatch):
    return monkeypatch


# --- the PVC identity (0033 §16) ------------------------------------------------------------------


class _PVC:
    def __init__(self, pvc):
        self.pvc = pvc

    def get_json(self, *args):
        assert args == ("persistentvolumeclaim", "data-postgres-0", "-n", "testbed")
        return self.pvc


def test_the_pvc_identity_is_name_uid_and_phase():
    pvc = {"metadata": {"name": "data-postgres-0", "uid": "u1"}, "status": {"phase": "Bound"}}
    assert I.pvc_identity(_PVC(pvc), "testbed") == {
        "name": "data-postgres-0",
        "uid": "u1",
        "phase": "Bound",
    }


@pytest.mark.parametrize(
    "after,problem",
    [
        ({"name": "data-postgres-0", "uid": "u2", "phase": "Bound"}, "UID changed"),
        ({"name": "data-postgres-0", "uid": "u1", "phase": "Lost"}, "not Bound"),
        ({"name": "data-postgres-1", "uid": "u1", "phase": "Bound"}, "is not data-postgres-0"),
        (None, "both sides"),
    ],
)
def test_a_different_pvc_identity_is_a_problem(after, problem):
    before = {"name": "data-postgres-0", "uid": "u1", "phase": "Bound"}
    assert any(problem in p for p in I.pvc_problems(before, after))
    assert I.pvc_problems(before, dict(before)) == []


# --- residue (0033 §16) ---------------------------------------------------------------------------


def test_the_residue_checks_follow_0033_section_16():
    assert I.RESIDUE_BY_MECHANISM == {
        "set_container_env": (),
        "set_container_image": (),
        "set_readiness_probe": (),
        "set_container_memory": (),
        "set_deployment_replicas": (),
        "set_service_selector": (),
        "set_configmap_key_with_postgres_delay": ("chaos_objects", "node_netem"),
        "postgres_network_delay": ("chaos_objects", "node_netem"),
        "pod_failure": ("chaos_objects", "pod_image"),
        "set_postgres_replicas": ("pvc_identity",),
    }


def test_an_unreadable_residue_check_is_unavailable():
    class Broken:
        def chaos_objects(self):
            raise RuntimeError("api-resources failed")

    with pytest.raises(I.InspectionUnavailable):
        I.residue_results(Broken(), "postgres_network_delay", None)


# --- §12 per-seed evidence ------------------------------------------------------------------------


def _logs(lines, truncated=False):
    import json

    return {
        "lines": [{"text": json.dumps(x)} for x in lines] + [{"text": "not json"}],
        "truncated": truncated,
        "scan_limited": False,
    }


def test_the_gateway_evidence_reads_the_testbed_s_own_timeout_messages(monkeypatch):
    """Decision 0041: only the gateway half stays a bounded get_logs read (presence needs no
    complete read); the orders half is the continuous collector (test_m11c_c4_*)."""
    from safeops import tools

    gateway = _logs(
        [
            {"msg": "orders unreachable", "timeout": True},
            {"msg": "orders unreachable", "timeout": False},
            {"msg": "orders failed"},
        ]
    )
    seen = []
    monkeypatch.setattr(tools, "get_logs", lambda ctx, svc, *a: seen.append(svc) or gateway)
    assert I.gateway_evidence(None) == {"gateway_timeout_lines": 1, "gateway_complete": True}
    assert seen == ["gateway"]  # the bounded orders read is gone


def test_a_truncated_gateway_read_still_shows_presence(monkeypatch):
    from safeops import tools

    lines = [{"msg": "orders unreachable", "timeout": True}]
    monkeypatch.setattr(tools, "get_logs", lambda *a: _logs(lines, truncated=True))
    assert I.gateway_evidence(None) == {"gateway_timeout_lines": 1, "gateway_complete": False}


def test_the_markers_are_the_testbed_s_exact_messages():
    from pathlib import Path

    service = (Path(__file__).resolve().parent.parent / "testbed/app/service.py").read_text()
    for message in (P.GATEWAY_TIMEOUT_MESSAGE, *P.DATABASE_FAILURE_MESSAGES):
        assert f'"{message}"' in service


def test_pulling_evidence_is_bounded_but_counted():
    events = [
        event(f"e{i}", 1, reason="Pulling", message=f'Pulling image "{PAUSE}"') for i in range(150)
    ]
    ctx, _ = ctx_for(by_verb({("get", "events"): listing(*events)}))
    out = I.pulling_check(ctx, "testbed", LOAD_START, PAUSE)
    assert out["pulling_event_count"] == 150 and len(out["pulling_events"]) == I.MAX_LISTED
    assert len(str(out)) < 64_000


def test_delay_applied_reads_chaos_mesh_s_record():
    from tests.m11b3_fakes import TOPOLOGY
    from tests.test_m11b4a_production_v4 import ProductionCluster

    cluster = ProductionCluster()
    obj = {"kind": "NetworkChaos", "metadata": {"name": CHAOS, "namespace": "testbed"}}
    cluster.chaos[("NetworkChaos", CHAOS)] = obj
    assert I.delay_applied(cluster, CHAOS, "testbed", TOPOLOGY)["delay_still_applied"] is True
    cluster.status = {}
    with pytest.raises(I.InspectionUnavailable):
        I.delay_applied(cluster, CHAOS, "testbed", TOPOLOGY)


# --- 0039 §5.3 as the owner narrowed it: a bare value only when it is the controller's image ------


def test_the_original_image_bare_value_is_allowed_but_its_key_and_pair_are_not():
    forbidden = I.chaos_annotations([_payment_pod()], [_payment_rs()])
    assert ORIGINAL not in forbidden  # authentic: the pod's own controller template's image
    assert ANNOTATION in forbidden and f"{ANNOTATION}={ORIGINAL}" in forbidden


def test_a_bare_value_that_is_not_the_controller_s_image_is_forbidden():
    p = _payment_pod()
    p["metadata"]["annotations"] = {ANNOTATION: "synthetic-marker-value"}
    assert "synthetic-marker-value" in I.chaos_annotations([p], [_payment_rs()])


def test_the_live_pod_spec_s_pause_image_is_not_the_source_of_exemption():
    # While the fault is live the pod's own spec holds the pause image (Chaos Mesh 2.8.8
    # podfailure/impl.go); an annotation carrying it is not the controller's image.
    p = _payment_pod()
    p["metadata"]["annotations"] = {ANNOTATION: PAUSE}
    assert PAUSE in I.chaos_annotations([p], [_payment_rs()])


def test_without_its_controller_a_pod_has_no_exempt_value():
    assert ORIGINAL in I.chaos_annotations([_payment_pod()], [])
    assert ORIGINAL in I.chaos_annotations([_payment_pod()], [_payment_rs("safeops-testbed:other")])


def test_a_non_workload_bare_value_on_the_reader_surface_fails_the_gate(mp):
    p = _payment_pod()
    p["metadata"]["annotations"] = {ANNOTATION: "synthetic-marker-value"}
    _tools(mp, get_deployment={"note": "synthetic-marker-value"})
    ids = I.leak_identifiers(_Fault("pod-failure", CHAOS), ATTEMPT)
    out = I.information_wall_gate(_gate_ctx(), _Pods(pods=[p]), "testbed", ids)
    assert {"tool": "get_deployment", "identifier": "synthetic-marker-value"} in out["found"]
