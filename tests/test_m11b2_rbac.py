"""Milestone 11B-2: the experiment-controller RBAC delta (decision 0033 §15), offline.

Exactly one rule is new: `create` on `networkchaos` and `podchaos` in the testbed namespace.
The reset sweep's existing `get/list/watch/delete` on every `chaos-mesh.org` kind is kept
unchanged. That is why delete on HTTPChaos, StressChaos or Schedule stays allowed and is never
asserted denied.

Every `can-i` row bootstrap checks live, for all three identities, is evaluated here against
the rendered system manifests with a small Role/RoleBinding evaluator. So the manifests and the
live expectations can't drift apart before a cluster exists.
"""

from __future__ import annotations

import pytest

from safeops import bootstrap, manifests
from safeops.cluster import load_cluster_config
from safeops.topology import load_topology

CFG = load_cluster_config()
TOPOLOGY = load_topology()
CLUSTER_SCOPED = {"nodes", "namespaces"}


def _system_objects() -> list[dict]:
    values = manifests.template_values(CFG, manifests.image_refs())
    return [
        o for f in manifests.manifest_files("system") for o in manifests.load_objects(f, values)
    ]


def _parse(resource: str, sub: str | None) -> tuple[str, str, str | None]:
    """'deployments.apps/orders' -> ('apps', 'deployments', 'orders'), with the subresource
    appended to the resource as RBAC names it ('statefulsets/scale')."""
    base, _, name = resource.partition("/")
    plural, _, group = base.partition(".")
    return group, f"{plural}/{sub}" if sub else plural, name or None


def allowed(sa: str, verb: str, resource: str, sub: str | None, ns: str) -> bool:
    """Whether `sa` (in the system namespace) may do this, by its Roles. RoleBindings only:
    a Role can't grant a cluster-scoped resource, and the manifests hold no ClusterRole."""
    group, res, name = _parse(resource, sub)
    if res.split("/")[0] in CLUSTER_SCOPED:
        return False
    objects = _system_objects()
    roles = {
        (o["metadata"]["namespace"], o["metadata"]["name"]): o
        for o in objects
        if o["kind"] == "Role"
    }
    for binding in (o for o in objects if o["kind"] == "RoleBinding"):
        if binding["metadata"]["namespace"] != ns:
            continue
        if not any(
            s.get("kind") == "ServiceAccount"
            and s.get("name") == sa
            and s.get("namespace") == CFG.system_namespace
            for s in binding["subjects"]
        ):
            continue
        role = roles.get((ns, binding["roleRef"]["name"]))
        for rule in (role or {}).get("rules", []):
            if (
                (group in rule["apiGroups"] or "*" in rule["apiGroups"])
                and (res in rule["resources"] or "*" in rule["resources"])
                and (verb in rule["verbs"] or "*" in rule["verbs"])
                and (not rule.get("resourceNames") or name in rule["resourceNames"])
            ):
                return True
    return False


IDENTITIES = {
    "experiment-controller": bootstrap.experiment_controller_rbac_expectations(CFG),
    "safeops-reader": bootstrap.reader_rbac_expectations(CFG),
    "safeops-executor": bootstrap.executor_rbac_expectations(CFG, TOPOLOGY),
}


@pytest.mark.parametrize("sa", sorted(IDENTITIES))
def test_every_live_can_i_row_holds_on_the_manifests(sa) -> None:
    wrong = [
        (verb, resource, sub, ns, want)
        for verb, resource, sub, ns, want in IDENTITIES[sa]
        if allowed(sa, verb, resource, sub, ns) != want
    ]
    assert not wrong, wrong


def _controller(verb, kind, ns=None, sub=None) -> bool:
    return allowed(
        "experiment-controller", verb, f"{kind}.chaos-mesh.org", sub, ns or CFG.namespace
    )


@pytest.mark.parametrize("kind", ["networkchaos", "podchaos"])
def test_the_controller_may_create_the_two_adopted_kinds(kind) -> None:
    assert _controller("create", kind)


@pytest.mark.parametrize(
    "kind", ["networkchaos", "podchaos", "httpchaos", "stresschaos", "schedules"]
)
@pytest.mark.parametrize("verb", ["get", "list", "watch", "delete"])
def test_the_reset_sweep_rights_are_kept_on_every_chaos_kind(kind, verb) -> None:
    assert _controller(verb, kind)


@pytest.mark.parametrize("kind", ["httpchaos", "stresschaos", "iochaos", "schedules", "workflows"])
def test_the_controller_may_create_no_other_chaos_kind(kind) -> None:
    assert not _controller("create", kind)


@pytest.mark.parametrize(
    "kind", ["networkchaos", "podchaos", "httpchaos", "stresschaos", "schedules"]
)
@pytest.mark.parametrize("verb", ["update", "patch"])
def test_the_controller_may_update_or_patch_no_chaos_kind(kind, verb) -> None:
    assert not _controller(verb, kind)


@pytest.mark.parametrize(
    "ns", [CFG.system_namespace, CFG.chaos_namespace, "default", "kube-system"]
)
@pytest.mark.parametrize("kind", ["networkchaos", "podchaos"])
def test_creating_chaos_is_testbed_only(ns, kind) -> None:
    assert not _controller("create", kind, ns)


def test_no_pod_delete_no_scale_subresource_no_nodes() -> None:
    c = "experiment-controller"
    assert not allowed(c, "delete", "pods", None, CFG.namespace)
    assert not allowed(c, "create", "pods", "exec", CFG.namespace)
    for verb in ("patch", "update"):
        assert not allowed(c, verb, "statefulsets.apps", "scale", CFG.namespace)
    for verb in ("get", "list", "watch"):
        assert not allowed(c, verb, "nodes", None, CFG.namespace)


@pytest.mark.parametrize("sa", ["safeops-reader", "safeops-executor"])
@pytest.mark.parametrize("kind", ["networkchaos", "podchaos"])
@pytest.mark.parametrize("verb", ["create", "update", "patch", "delete"])
def test_reader_and_executor_never_touch_chaos(sa, kind, verb) -> None:
    assert not allowed(sa, verb, f"{kind}.chaos-mesh.org", None, CFG.namespace)


def test_exactly_one_new_rule_and_the_sweep_rule_unchanged() -> None:
    lifecycle = next(
        o
        for o in _system_objects()
        if o["kind"] == "Role"
        and o["metadata"]["name"] == "experiment-controller-testbed-lifecycle"
    )
    chaos_rules = [r for r in lifecycle["rules"] if r["apiGroups"] == ["chaos-mesh.org"]]
    assert chaos_rules == [
        {
            "apiGroups": ["chaos-mesh.org"],
            "resources": ["*"],
            "verbs": ["get", "list", "watch", "delete"],
        },
        {
            "apiGroups": ["chaos-mesh.org"],
            "resources": ["networkchaos", "podchaos"],
            "verbs": ["create"],
        },
    ]
    # No StatefulSet broadening (0033 §15.3 is enforced in the M11B-3 backend, not RBAC).
    sts = [r for r in lifecycle["rules"] if any("statefulsets" in x for x in r["resources"])]
    assert sts == [
        {
            "apiGroups": ["apps"],
            "resources": ["deployments", "statefulsets"],
            "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
        }
    ]
    assert not [o for o in _system_objects() if o["kind"] in ("ClusterRole", "ClusterRoleBinding")]


def test_the_evaluator_can_fail() -> None:
    """The checker itself: an allowed row reads allowed, a denied row denied."""
    assert allowed("experiment-controller", "list", "pods", None, CFG.namespace)
    assert not allowed("experiment-controller", "list", "pods", None, "kube-system")
    assert not allowed("nobody", "list", "pods", None, CFG.namespace)
