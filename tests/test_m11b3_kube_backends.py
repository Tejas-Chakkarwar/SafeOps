"""Milestone 11B-3 Stage A: the Kubernetes-API fault backends (decision 0033 §7.1-§7.6, §10,
§11, §16, §19.2, §A3).

Every injection here runs against a fabricated testbed (tests/m11b3_fakes.py): the real
manifests, as the API server would return them. No cluster, no docker, no provider.

Pinned for each mechanism:
- exactly what one PUT changes, against the object read (nothing else differs), with the read
  object's resourceVersion and without server-owned fields;
- the frozen pre-state, and the refusal of a no-op;
- Recreate only on the three faults of 0033 §10, set in the same write as the broken template,
  with rollingUpdate removed; clear() restores strategy and template together, in one write;
- bad-image-tag: imagePullPolicy Never, the loaded-image refusal and the B-2 node-cache
  preflight, both before any Kubernetes contact;
- containment: anything outside the frozen mechanism is refused before contact.
"""

from __future__ import annotations

import copy
import dataclasses
import json

import pytest

from safeops import manifests
from safeops.environment.node import normalize_image_ref
from safeops.environment.preflight import (
    BAD_IMAGE_FROZEN_REFS,
    CACHE_PRESENT,
    INSPECTION_UNAVAILABLE,
    PASS,
    ImageCachePreflight,
)
from safeops.faults import backends as be
from safeops.faults.backends import ContainmentError, FaultInjectionError, json_differences
from safeops.faults.injector import (
    BadImagePreflightFailed,
    FaultBackendRef,
    default_bad_image_preflight,
)
from safeops.faults.mechanisms import MECHANISMS, RECREATE, RECREATE_ACTIONS
from safeops.faults.spec import load_fault_spec
from tests.m11b3_fakes import (
    CFG,
    FakeCluster,
    Untouchable,
    injector,
    without_server_fields,
)

K8S = FaultBackendRef("kubernetes-api", None)
PASSED = ImageCachePreflight(PASS, ("safeops-control-plane",), (), "absent")
DEFAULT_STRATEGY = {
    "type": "RollingUpdate",
    "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"},
}


def _no_loaded() -> frozenset[str]:
    return frozenset({"docker.io/library/safeops-testbed:f94176c42488"})


def _inj(k, **kw):
    kw.setdefault("image_preflight", lambda: PASSED)
    kw.setdefault("loaded_images", _no_loaded)
    return injector(k, **kw)


def _seeds_by_variant(fault_id: str) -> dict[int, int]:
    """One seed for each variant index (0033 §18's first-coverage seeds)."""
    spec = load_fault_spec(fault_id)
    out: dict[int, int] = {}
    for seed in range(20):
        out.setdefault(spec.variant_for(seed)[0], seed)
    return out


def _paths(fault_id: str) -> set[tuple]:
    """The JSON paths each Recreate fault's write may change (container index 0)."""
    c = ("spec", "template", "spec", "containers", 0)
    return {
        "bad-image-tag": {("spec", "strategy", "rollingUpdate"), ("spec", "strategy", "type")}
        | {(*c, "image"), (*c, "imagePullPolicy")},
        "readiness-probe-misconfig": {
            ("spec", "strategy", "rollingUpdate"),
            ("spec", "strategy", "type"),
            (*c, "readinessProbe", "httpGet", "path"),
            (*c, "readinessProbe", "httpGet", "port"),
        },
        "memory-limit-low": {
            ("spec", "strategy", "rollingUpdate"),
            ("spec", "strategy", "type"),
            (*c, "resources", "requests", "memory"),
            (*c, "resources", "limits", "memory"),
        },
    }[fault_id]


RECREATE_FAULTS = ("bad-image-tag", "readiness-probe-misconfig", "memory-limit-low")
RECREATE_CASES = [(f, i) for f in RECREATE_FAULTS for i in range(2)]


# --- the frozen Recreate set (0033 §10 rule 2) -----------------------------------------------


def test_exactly_the_three_frozen_faults_set_recreate() -> None:
    assert {MECHANISMS[a].fault_id for a in RECREATE_ACTIONS} == set(RECREATE_FAULTS)
    for m in MECHANISMS.values():
        spec = load_fault_spec(m.fault_id)
        assert spec.injection.strategy == (RECREATE if m.fault_id in RECREATE_FAULTS else None)


# --- the Recreate template faults: one PUT (0033 §7.2, §7.3, §7.5, §10) -----------------------


@pytest.mark.parametrize("fault_id, index", RECREATE_CASES)
def test_one_put_sets_recreate_and_the_broken_template_together(fault_id, index) -> None:
    k = FakeCluster()
    name = MECHANISMS[load_fault_spec(fault_id).injection.action].target.name
    read = copy.deepcopy(k.obj("Deployment", name))
    fault = _inj(k).inject(fault_id, _seeds_by_variant(fault_id)[index])
    assert fault.variant_index == index
    assert k.writes() == [("replace", "Deployment", name)]  # ONE write
    (sent,) = k.sent
    # Recreate, with no rollingUpdate (the API rejects the pair).
    assert sent["spec"]["strategy"] == {"type": "Recreate"}
    assert "rollingUpdate" not in sent["spec"]["strategy"]
    # resourceVersion of the read object; no server-owned fields.
    assert sent["metadata"]["resourceVersion"] == read["metadata"]["resourceVersion"]
    assert "status" not in sent and "managedFields" not in sent["metadata"]
    # Nothing but the strategy and the fault's own fields differs.
    diffs = set(json_differences(without_server_fields(read), sent))
    assert diffs and diffs <= _paths(fault_id), diffs
    assert ("spec", "strategy", "type") in diffs and ("spec", "strategy", "rollingUpdate") in diffs
    assert fault.backends == (K8S,) and fault.backend == K8S
    assert fault.captured["strategy"] == DEFAULT_STRATEGY


@pytest.mark.parametrize(
    "index, image", [(0, "safeops-testbed:latest"), (1, "safeops-testbed:7c41d09e3a58")]
)
def test_bad_image_sets_the_frozen_reference_and_never_explicitly(index, image) -> None:
    k = FakeCluster()
    _inj(k).inject("bad-image-tag", _seeds_by_variant("bad-image-tag")[index])
    (c,) = k.sent[0]["spec"]["template"]["spec"]["containers"]
    assert c["image"] == image
    # Explicit, never the API default (":latest" would default to Always).
    assert c["imagePullPolicy"] == "Never"


@pytest.mark.parametrize("index, path, port", [(0, "/ready", "http"), (1, "/readyz", 8081)])
def test_the_probe_variant_replaces_only_its_httpget_path_and_port(index, path, port) -> None:
    k = FakeCluster()
    before = copy.deepcopy(k.obj("Deployment", "payment"))
    _inj(k).inject(
        "readiness-probe-misconfig", _seeds_by_variant("readiness-probe-misconfig")[index]
    )
    (c,) = k.sent[0]["spec"]["template"]["spec"]["containers"]
    (b,) = before["spec"]["template"]["spec"]["containers"]
    assert c["readinessProbe"]["httpGet"] == {"path": path, "port": port}
    assert c["readinessProbe"]["periodSeconds"] == b["readinessProbe"]["periodSeconds"] == 5
    assert c["livenessProbe"] == b["livenessProbe"]  # no liveness or startup probe fault


@pytest.mark.parametrize("index, mib", [(0, 32), (1, 48)])
def test_memory_request_and_limit_move_together_and_cpu_is_unchanged(index, mib) -> None:
    k = FakeCluster()
    before = copy.deepcopy(k.obj("Deployment", "inventory"))
    _inj(k).inject("memory-limit-low", _seeds_by_variant("memory-limit-low")[index])
    (c,) = k.sent[0]["spec"]["template"]["spec"]["containers"]
    (b,) = before["spec"]["template"]["spec"]["containers"]
    assert c["resources"]["requests"]["memory"] == c["resources"]["limits"]["memory"] == f"{mib}Mi"
    assert c["resources"]["requests"]["cpu"] == b["resources"]["requests"]["cpu"]
    assert c["resources"]["limits"]["cpu"] == b["resources"]["limits"]["cpu"]


@pytest.mark.parametrize("fault_id, index", RECREATE_CASES)
def test_clear_restores_strategy_and_template_in_one_write(fault_id, index) -> None:
    k = FakeCluster()
    name = MECHANISMS[load_fault_spec(fault_id).injection.action].target.name
    original = without_server_fields(k.obj("Deployment", name))
    inj = _inj(k)
    fault = inj.inject(fault_id, _seeds_by_variant(fault_id)[index])
    k.ops.clear()
    inj.clear(fault)
    assert k.writes() == [("replace", "Deployment", name)]  # strategy + template: one write
    restored = without_server_fields(k.obj("Deployment", name))
    restored["metadata"]["resourceVersion"] = original["metadata"]["resourceVersion"]
    assert restored == original
    assert restored["spec"]["strategy"] == DEFAULT_STRATEGY


@pytest.mark.parametrize("fault_id, index", RECREATE_CASES)
def test_an_already_injected_template_is_a_refused_no_op(fault_id, index) -> None:
    k = FakeCluster()
    seed = _seeds_by_variant(fault_id)[index]
    _inj(k).inject(fault_id, seed)
    name = k.sent[0]["metadata"]["name"]
    # The broken template is in place, the strategy healthy again: still a no-op.
    k.obj("Deployment", name)["spec"]["strategy"] = copy.deepcopy(DEFAULT_STRATEGY)
    k.ops.clear()
    with pytest.raises(FaultInjectionError, match="no-op"):
        _inj(k).inject(fault_id, seed)
    assert k.writes() == []


@pytest.mark.parametrize("fault_id", RECREATE_FAULTS)
def test_a_leftover_recreate_is_refused_before_any_write(fault_id) -> None:
    k = FakeCluster()
    name = MECHANISMS[load_fault_spec(fault_id).injection.action].target.name
    k.obj("Deployment", name)["spec"]["strategy"] = {"type": "Recreate"}
    with pytest.raises(FaultInjectionError, match="already uses Recreate"):
        _inj(k).inject(fault_id, 0)
    assert k.writes() == []


@pytest.mark.parametrize("fault_id", RECREATE_FAULTS)
def test_clear_refuses_a_deployment_changed_since_injection(fault_id) -> None:
    k = FakeCluster()
    inj = _inj(k)
    fault = inj.inject(fault_id, 0)
    name = k.sent[0]["metadata"]["name"]
    k.obj("Deployment", name)["spec"]["strategy"] = copy.deepcopy(DEFAULT_STRATEGY)
    k.ops.clear()
    with pytest.raises(FaultInjectionError, match="changed since injection"):
        inj.clear(fault)
    assert k.writes() == []


def test_a_put_without_resource_version_is_refused() -> None:
    k = FakeCluster()
    del k.obj("Deployment", "payment")["metadata"]["resourceVersion"]
    with pytest.raises(FaultInjectionError, match="resourceVersion"):
        _inj(k).inject("readiness-probe-misconfig", 0)
    assert k.writes() == []


def test_a_probe_without_httpget_is_refused() -> None:
    k = FakeCluster()
    del k.obj("Deployment", "payment")["spec"]["template"]["spec"]["containers"][0][
        "readinessProbe"
    ]
    with pytest.raises(FaultInjectionError, match="readinessProbe.httpGet"):
        _inj(k).inject("readiness-probe-misconfig", 0)
    assert k.writes() == []


# --- bad-image-tag's gates (0033 §11, §A3) ------------------------------------------------------


def test_neither_frozen_bad_image_is_a_controlled_healthy_image() -> None:
    """0033 §11 obligation 2: the collision test against image_refs()."""
    refs = manifests.image_refs()
    normalized = {normalize_image_ref(r) for r in refs.values()}
    for bad in BAD_IMAGE_FROZEN_REFS:
        assert bad not in refs.values() and normalize_image_ref(bad) not in normalized
    spec = load_fault_spec("bad-image-tag")
    assert tuple(v.image for v in spec.injection.variants) == BAD_IMAGE_FROZEN_REFS


def test_the_preflight_runs_before_any_kubernetes_contact() -> None:
    k = FakeCluster()
    order: list = []

    def preflight():
        order.append(("preflight", list(k.ops)))
        return PASSED

    def loaded():
        order.append(("loaded", list(k.ops)))
        return _no_loaded()

    _inj(k, image_preflight=preflight, loaded_images=loaded).inject("bad-image-tag", 0)
    assert order == [("loaded", []), ("preflight", [])]  # both before the first read
    assert k.ops == [("get", "deployment", "inventory"), ("replace", "Deployment", "inventory")]


@pytest.mark.parametrize("status", [CACHE_PRESENT, INSPECTION_UNAVAILABLE])
def test_a_failed_preflight_stops_before_kubernetes(status) -> None:
    result = ImageCachePreflight(status, ("n",), (), "detail")
    with pytest.raises(BadImagePreflightFailed, match=status) as exc:
        _inj(Untouchable(), image_preflight=lambda: result).inject("bad-image-tag", 0)
    assert exc.value.preflight is result
    assert isinstance(exc.value, FaultInjectionError)  # a pre-agent injection failure


@pytest.mark.parametrize("bad", BAD_IMAGE_FROZEN_REFS)
@pytest.mark.parametrize("form", ["as-written", "normalized"])
def test_a_loaded_image_is_refused_before_the_preflight(bad, form) -> None:
    loaded = frozenset({bad if form == "as-written" else normalize_image_ref(bad)})
    seed = 0 if bad.endswith(":7c41d09e3a58") else 1  # seed 0 -> variant 1, seed 1 -> variant 0

    def preflight():
        raise AssertionError("the preflight must not run for a loaded image")

    with pytest.raises(BadImagePreflightFailed, match="is a loaded image"):
        _inj(Untouchable(), image_preflight=preflight, loaded_images=lambda: loaded).inject(
            "bad-image-tag", seed
        )


def test_the_loaded_image_record_is_read_and_unreadable_is_refused(tmp_path) -> None:
    (tmp_path / "images.json").write_text(
        json.dumps(
            {
                "built": {"testbed": {"ref": "safeops-testbed:aaaaaaaaaaaa"}},
                "running": {"docker.io/library/safeops-testbed:latest": ["x"]},
            }
        )
    )
    loaded = be.loaded_image_refs(tmp_path)
    assert "safeops-testbed:aaaaaaaaaaaa" in loaded
    assert "docker.io/library/safeops-testbed:aaaaaaaaaaaa" in loaded
    assert be.image_lock_problem("safeops-testbed:latest", loaded)  # running counts too
    for ref in manifests.image_refs().values():
        assert normalize_image_ref(ref) in loaded  # what the current source builds
    assert be.image_lock_problem("safeops-testbed:7c41d09e3a58", loaded) is None
    (tmp_path / "images.json").write_text("{not json")
    with pytest.raises(FaultInjectionError, match="loaded images"):
        be.loaded_image_refs(tmp_path)


def test_the_default_preflight_fails_closed_without_a_harness_kubeconfig(tmp_path) -> None:
    cfg = dataclasses.replace(CFG, harness_kubeconfig_path=tmp_path / "missing.kubeconfig")
    result = default_bad_image_preflight(cfg)
    assert result.status == INSPECTION_UNAVAILABLE and not result.passed


def test_the_injector_reuses_the_b2_preflight_without_its_own_inspection() -> None:
    """0036: B-2 owns normalization, node discovery and the inventory. B-3 calls it."""
    import ast
    import inspect

    for module in (be, __import__("safeops.faults.injector", fromlist=["x"])):
        src = inspect.getsource(module)
        assert "docker" not in src.replace("docker.io", ""), module.__name__
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.FunctionDef):
                assert node.name not in (
                    "normalize_image_ref",
                    "image_inventory",
                    "kind_node_containers",
                )


# --- replica-count-zero (0033 §7.6) ------------------------------------------------------------


def test_replicas_two_to_zero_and_nothing_else() -> None:
    k = FakeCluster()
    read = copy.deepcopy(k.obj("Deployment", "inventory"))
    fault = _inj(k).inject("replica-count-zero", 0)
    (sent,) = k.sent
    assert json_differences(without_server_fields(read), sent) == [("spec", "replicas")]
    assert sent["spec"]["replicas"] == 0 and read["spec"]["replicas"] == 2
    assert sent["metadata"]["resourceVersion"] == read["metadata"]["resourceVersion"]
    assert sent["spec"]["strategy"] == DEFAULT_STRATEGY  # no Recreate here
    assert fault.captured == {"replicas": 2}
    k.ops.clear()
    _inj(k).clear(fault)
    assert k.writes() == [("replace", "Deployment", "inventory")]
    assert k.obj("Deployment", "inventory")["spec"]["replicas"] == 2


@pytest.mark.parametrize("current", [0, 1, 3, None, True])
def test_replicas_other_than_the_healthy_two_are_refused(current) -> None:
    k = FakeCluster()
    k.obj("Deployment", "inventory")["spec"]["replicas"] = current
    with pytest.raises(FaultInjectionError, match="not the healthy 2"):
        _inj(k).inject("replica-count-zero", 0)
    assert k.writes() == []


# --- service-selector-mismatch (0033 §7.4) -----------------------------------------------------


@pytest.mark.parametrize("index, app", [(0, "paymnet"), (1, "payments")])
def test_the_selector_is_replaced_and_nothing_else(index, app) -> None:
    k = FakeCluster()
    read = copy.deepcopy(k.obj("Service", "payment-svc"))
    fault = _inj(k).inject(
        "service-selector-mismatch", _seeds_by_variant("service-selector-mismatch")[index]
    )
    (sent,) = k.sent
    assert sent["spec"]["selector"] == {"app": app}
    assert json_differences(without_server_fields(read), sent) == [("spec", "selector", "app")]
    for field in ("ports", "type", "clusterIP"):
        assert sent["spec"][field] == read["spec"][field]
    assert sent["metadata"].get("annotations") == read["metadata"].get("annotations")
    assert sent["metadata"]["resourceVersion"] == read["metadata"]["resourceVersion"]
    k.ops.clear()
    _inj(k).clear(fault)
    assert k.obj("Service", "payment-svc")["spec"]["selector"] == {"app": "payment"}


def test_an_already_broken_selector_is_a_refused_no_op() -> None:
    k = FakeCluster()
    k.obj("Service", "payment-svc")["spec"]["selector"] = {"app": "payments"}
    with pytest.raises(FaultInjectionError, match="no-op"):
        _inj(k).inject("service-selector-mismatch", 0)  # seed 0 -> variant 1, "payments"
    assert k.writes() == []


# --- bad-deployment-config: unchanged mechanism, no strategy (0033 §7.1) -----------------------


@pytest.mark.parametrize("seed", [0, 1, 5, 7, 2])
def test_bdc_changes_one_env_value_and_never_the_strategy(seed) -> None:
    k = FakeCluster()
    read = copy.deepcopy(k.obj("Deployment", "orders"))
    fault = _inj(k).inject("bad-deployment-config", seed)
    (sent,) = k.sent
    diffs = json_differences(without_server_fields(read), sent)
    assert len(diffs) == 1 and diffs[0][:5] == ("spec", "template", "spec", "containers", 0)
    assert diffs[0][5] == "env" and diffs[0][-1] == "value"
    assert sent["spec"]["strategy"] == DEFAULT_STRATEGY
    assert fault.previous_value in ("http://payment-svc:8080", "http://inventory-svc:8080")
    assert fault.backends == (K8S,)
    k.ops.clear()
    _inj(k).clear(fault)
    assert (
        without_server_fields(k.obj("Deployment", "orders"))["spec"]
        == without_server_fields(read)["spec"]
    )


# --- the injected fault: evaluator bookkeeping (0034 §3) ----------------------------------------


@pytest.mark.parametrize(
    "fault_id",
    [
        m.fault_id
        for m in MECHANISMS.values()
        if m.backends == ("kubernetes-api",) and m.fault_id != "upstream-dependency-failure"
    ],
)
def test_a_single_backend_fault_records_exactly_its_backend(fault_id) -> None:
    fault = _inj(FakeCluster()).inject(fault_id, 0)
    spec = load_fault_spec(fault_id)
    assert fault.backends == (K8S,) and fault.backend == K8S and fault.chaos is None
    assert fault.variant_id == spec.injection.variant_ids[fault.variant_index]


# --- containment: refused before any contact (0033 §15.3, §19.2) -------------------------------


def _bent(fault_id: str, **changes):
    spec = load_fault_spec(fault_id)
    inj = spec.injection
    target_changes = {
        k: v for k, v in changes.items() if k in ("kind", "name", "container", "field")
    }
    inj_changes = {k: v for k, v in changes.items() if k in ("strategy", "backends", "variants")}
    if target_changes:
        inj_changes["target"] = dataclasses.replace(inj.target, **target_changes)
    return dataclasses.replace(spec, injection=dataclasses.replace(inj, **inj_changes))


STAGE_A = [
    "bad-deployment-config",
    "bad-image-tag",
    "readiness-probe-misconfig",
    "service-selector-mismatch",
    "memory-limit-low",
    "replica-count-zero",
]


OUT_OF_CONTRACT = [
    {"name": "gateway"},  # wrong resource name
    {"kind": "StatefulSet"},  # wrong kind
    {"backends": ("chaos-mesh",)},  # wrong backend
    {"strategy": "Recreate"},  # Recreate where 0033 doesn't put it
    {"strategy": None},  # Recreate missing where 0033 requires it
]
CONTAINMENT_CASES = [
    (f, c)
    for f in STAGE_A
    for c in OUT_OF_CONTRACT
    if _bent(f, **c).injection != load_fault_spec(f).injection  # a real deviation only
]


@pytest.mark.parametrize("fault_id, change", CONTAINMENT_CASES)
def test_out_of_contract_injection_is_refused_before_contact(fault_id, change) -> None:
    with pytest.raises(ContainmentError):
        _inj(Untouchable()).inject_spec(_bent(fault_id, **change), 0)


@pytest.mark.parametrize("fault_id", [f for f in STAGE_A if load_fault_spec(f).injection.container])
def test_a_wrong_container_is_refused_before_contact(fault_id) -> None:
    with pytest.raises(ContainmentError):
        _inj(Untouchable()).inject_spec(_bent(fault_id, container="sidecar"), 0)


@pytest.mark.parametrize("fault_id", STAGE_A)
def test_a_wrong_injected_value_is_refused_before_contact(fault_id) -> None:
    spec = load_fault_spec(fault_id)
    v = spec.injection.variants[0]
    field = dataclasses.fields(v)[-1]
    current = getattr(v, field.name)
    other = current + 1 if isinstance(current, int) else current + "x"
    bent = dataclasses.replace(
        spec,
        injection=dataclasses.replace(
            spec.injection,
            variants=(dataclasses.replace(v, **{field.name: other}), *spec.injection.variants[1:]),
        ),
    )
    with pytest.raises(ContainmentError, match="frozen variants"):
        _inj(Untouchable()).inject_spec(bent, 0 if len(spec.injection.variants) == 1 else 1)


@pytest.mark.parametrize("fault_id", STAGE_A)
def test_another_namespace_is_refused_before_contact(fault_id) -> None:
    inj = _inj(Untouchable())
    inj._namespace = "default"
    with pytest.raises(ContainmentError, match="namespace"):
        inj.inject(fault_id, 0)


def test_an_unknown_mechanism_fails_closed() -> None:
    spec = load_fault_spec("replica-count-zero")
    bent = dataclasses.replace(
        spec, injection=dataclasses.replace(spec.injection, action="patch_anything")
    )
    with pytest.raises(Exception, match="not implemented|not a frozen mechanism"):
        _inj(Untouchable()).inject_spec(bent, 0)


def test_containment_also_refuses_a_spec_under_another_fault_id() -> None:
    spec = dataclasses.replace(load_fault_spec("replica-count-zero"), id="bad-image-tag")
    with pytest.raises(ContainmentError, match="is not 'replica-count-zero'"):
        be.check_contract(spec, spec.injection.variants[0], "testbed")


# --- M11B-3 review fixes (decision 0037) --------------------------------------------------------


@pytest.mark.parametrize(
    "fault_id, seed, leftover",
    [
        # seed 0 -> variant 1 (48Mi); inventory left at the other variant's 32Mi
        ("memory-limit-low", 0, ("resources", {"requests": {"cpu": "100m", "memory": "32Mi"},
                                               "limits": {"cpu": "500m", "memory": "32Mi"}})),
        ("bad-image-tag", 0, ("image", "safeops-testbed:latest")),
        ("readiness-probe-misconfig", 0, ("readinessProbe", {"httpGet": {"path": "/ready",
                                                                       "port": "http"},
                                                           "periodSeconds": 5})),
    ],
)  # fmt: skip
def test_a_template_fault_starts_only_from_the_desired_state(fault_id, seed, leftover) -> None:
    """A leftover from an earlier fault is never captured as the pre-injection state."""
    k = FakeCluster()
    name = MECHANISMS[load_fault_spec(fault_id).injection.action].target.name
    (c,) = k.obj("Deployment", name)["spec"]["template"]["spec"]["containers"]
    c[leftover[0]] = leftover[1]
    with pytest.raises(FaultInjectionError, match="not in its desired state"):
        _inj(k).inject(fault_id, seed)
    assert k.writes() == []


def test_a_template_fault_refuses_any_other_drift_too() -> None:
    k = FakeCluster()
    k.obj("Deployment", "payment")["spec"]["replicas"] = 3
    with pytest.raises(FaultInjectionError, match="not in its desired state"):
        _inj(k).inject("readiness-probe-misconfig", 0)
    assert k.writes() == []


def test_a_selector_fault_starts_only_from_the_desired_selector() -> None:
    k = FakeCluster()
    k.obj("Service", "payment-svc")["spec"]["selector"] = {"app": "paymnet"}  # a leftover
    with pytest.raises(FaultInjectionError, match="not the healthy pre-state"):
        _inj(k).inject("service-selector-mismatch", 0)  # seed 0 -> "payments"
    assert k.writes() == []


def test_a_bool_where_a_value_is_frozen_is_refused_before_contact() -> None:
    from safeops.faults.mechanisms import ReplicasVariant

    spec = load_fault_spec("replica-count-zero")
    bent = dataclasses.replace(
        spec, injection=dataclasses.replace(spec.injection, variants=(ReplicasVariant(False),))
    )
    assert ReplicasVariant(False) == ReplicasVariant(0)  # why equality alone isn't enough
    with pytest.raises(ContainmentError, match="boolean"):
        _inj(Untouchable()).inject_spec(bent, 0)


@pytest.mark.parametrize("fault_id", RECREATE_FAULTS)
def test_clear_after_remediation_still_restores_the_strategy(fault_id) -> None:
    """Rollback (or the resources patch) repairs the template but leaves Recreate (0033 §7.2);
    clear() then restores the strategy, with the template, in one write."""
    k = FakeCluster()
    inj = _inj(k)
    fault = inj.inject(fault_id, 0)
    name = k.sent[0]["metadata"]["name"]
    (c,) = k.obj("Deployment", name)["spec"]["template"]["spec"]["containers"]
    for key, value in fault.captured["fields"].items():  # the remediation's effect
        c[key] = copy.deepcopy(value)
    k.ops.clear()
    inj.clear(fault)
    assert k.writes() == [("replace", "Deployment", name)]
    assert k.obj("Deployment", name)["spec"]["strategy"] == DEFAULT_STRATEGY


@pytest.mark.parametrize(
    "fault_id, kind, name, repair",
    [
        ("replica-count-zero", "Deployment", "inventory", ("spec", "replicas", 2)),
        ("service-selector-mismatch", "Service", "payment-svc",
         ("spec", "selector", {"app": "payment"})),
    ],
)  # fmt: skip
def test_clear_after_remediation_has_nothing_to_write(fault_id, kind, name, repair) -> None:
    k = FakeCluster()
    inj = _inj(k)
    fault = inj.inject(fault_id, 0)
    k.obj(kind, name)[repair[0]][repair[1]] = repair[2]
    k.ops.clear()
    inj.clear(fault)
    assert k.writes() == []


def test_bdc_clear_after_rollback_has_nothing_to_write() -> None:
    k = FakeCluster()
    inj = _inj(k)
    fault = inj.inject("bad-deployment-config", 0)
    (c,) = k.obj("Deployment", "orders")["spec"]["template"]["spec"]["containers"]
    entry = next(e for e in c["env"] if e["name"] == fault.variant.env)
    entry["value"] = fault.previous_value  # rollback_deployment's effect on the value
    k.ops.clear()
    inj.clear(fault)
    assert k.writes() == []
