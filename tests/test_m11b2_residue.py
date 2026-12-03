"""Milestone 11B-2: NetworkChaos and PodChaos residue, fail closed (decision 0033 §16; 0012;
0021; 0022).

Ownership is the testbed namespace, whole (decisions 0021, 0022). Every chaos-mesh.org object
in it is SafeOps's: reset sweeps it, and verify reports it while it remains. Objects in other
namespaces are never listed, swept or reported.

Proofs for each mechanism:
- the chaos-object check: any NetworkChaos or PodChaos object, active or finished, is
  residue. The listing must serve both adopted kinds, or it can't establish anything.
- NetworkChaos: the existing netem qdisc check on the node (0012), unchanged.
- PodChaos: the new pod-image check. Every running testbed container runs its own workload
  template's image, which catches a pause swap that was never restored.

Fabricated objects and fakes only; no cluster.
"""

from __future__ import annotations

import copy

import pytest
import yaml

from safeops.environment.manager import (
    ADOPTED_CHAOS_RESOURCES,
    ChaosInspectionError,
    chaos_resources,
    pod_image_residue,
)
from safeops.environment.node import NodeCheckError, parse_qdisc_output
from tests.test_lifecycle import FakeKubectl, _cfg, _desired_objects, _env

LISTING = (
    "networkchaos                              chaos-mesh.org/v1alpha1   true   NetworkChaos\n"
    "podchaos                                  chaos-mesh.org/v1alpha1   true   PodChaos\n"
    "podnetworkchaos                           chaos-mesh.org/v1alpha1   true   PodNetworkChaos\n"
    "httpchaos                                 chaos-mesh.org/v1alpha1   true   HTTPChaos\n"
    "schedules        sc                       chaos-mesh.org/v1alpha1   true   Schedule\n"
)


# --- the chaos listing ------------------------------------------------------------------------


def test_every_served_chaos_kind_is_listed() -> None:
    found = chaos_resources(LISTING)
    assert ("networkchaos.chaos-mesh.org", "NetworkChaos") in found
    assert ("podchaos.chaos-mesh.org", "PodChaos") in found
    assert ("schedules.chaos-mesh.org", "Schedule") in found  # a short name doesn't confuse it
    assert len(found) == 5
    assert ADOPTED_CHAOS_RESOURCES == ("networkchaos", "podchaos")


@pytest.mark.parametrize(
    "listing, missing",
    [
        ("", "['networkchaos', 'podchaos']"),
        ("networkchaos   chaos-mesh.org/v1alpha1   true   NetworkChaos\n", "['podchaos']"),
        ("podchaos   chaos-mesh.org/v1alpha1   true   PodChaos\n", "['networkchaos']"),
    ],
)
def test_a_listing_without_an_adopted_kind_fails_closed(listing, missing) -> None:
    with pytest.raises(ChaosInspectionError, match=missing.replace("[", r"\[").replace("]", r"\]")):
        chaos_resources(listing)


@pytest.mark.parametrize(
    "line",
    [
        "networkchaos NetworkChaos",
        "networkchaos   chaos-mesh.org/v1alpha1   false   NetworkChaos",
        "networkchaos   other.example/v1   true   NetworkChaos",
        "garbage",
    ],
)
def test_a_malformed_listing_fails_closed(line) -> None:
    with pytest.raises(ChaosInspectionError):
        chaos_resources(LISTING + line + "\n")


# --- the chaos-object check, through verify ---------------------------------------------------


class ChaosKubectl(FakeKubectl):
    def __init__(self, live, objects: dict[str, list[dict]], listing: str = LISTING) -> None:
        super().__init__(live)
        self.objects, self.listing = objects, listing

    def get_json(self, kinds, *args):
        if kinds.endswith(".chaos-mesh.org"):
            return {"items": self.objects.get(kinds, [])}
        return super().get_json(kinds, *args)

    def read(self, *args):
        assert args[0] == "api-resources"
        return self.listing


def _verify(tmp_path, objects, listing=LISTING):
    cfg = _cfg(tmp_path)
    k = ChaosKubectl(copy.deepcopy(_desired_objects(cfg)), objects, listing)

    class Node:
        def residue(self):
            return []

    env = _env(tmp_path, kubectl=k, node=Node())
    env.wait_stabilization_window = lambda: True
    env.capture_snapshot = lambda: __import__(
        "safeops.environment.desired", fromlist=["load_desired_state"]
    ).load_desired_state()
    env._unexpected = lambda *a: []
    env._pod_image_residue = lambda: []
    return env.verify_clean_state()


def test_no_chaos_object_is_clean(tmp_path) -> None:
    assert _verify(tmp_path, {}).clean


@pytest.mark.parametrize(
    "resource, kind",
    [("networkchaos.chaos-mesh.org", "NetworkChaos"), ("podchaos.chaos-mesh.org", "PodChaos")],
)
@pytest.mark.parametrize("phase", ["Running", "Finished", "Paused"])
def test_an_adopted_chaos_object_is_residue_whatever_its_phase(
    tmp_path, resource, kind, phase
) -> None:
    obj = {
        "metadata": {"name": "sx-0123456789ab", "namespace": "testbed"},
        "status": {"phase": phase},
    }
    result = _verify(tmp_path, {resource: [obj]})
    assert not result.clean
    assert f"{kind}/sx-0123456789ab ({resource}) still present" in result.problems


def test_chaos_mesh_own_podnetworkchaos_is_residue_too(tmp_path) -> None:
    obj = {"metadata": {"name": "postgres-0", "namespace": "testbed"}}
    result = _verify(tmp_path, {"podnetworkchaos.chaos-mesh.org": [obj]})
    assert (
        "PodNetworkChaos/postgres-0 (podnetworkchaos.chaos-mesh.org) still present"
        in result.problems
    )


def test_an_unservable_listing_is_dirty_not_clean(tmp_path) -> None:
    result = _verify(
        tmp_path, {}, listing="networkchaos   chaos-mesh.org/v1alpha1   true   NetworkChaos\n"
    )
    assert not result.clean
    assert any(
        "could not be evaluated (fail closed)" in p and "podchaos" in p for p in result.problems
    )


def test_reset_sweeps_both_adopted_kinds(tmp_path) -> None:
    cfg = _cfg(tmp_path)
    objects = {
        "networkchaos.chaos-mesh.org": [{"metadata": {"name": "sx-aaaaaaaaaaaa"}}],
        "podchaos.chaos-mesh.org": [{"metadata": {"name": "sx-bbbbbbbbbbbb"}}],
    }
    k = ChaosKubectl(copy.deepcopy(_desired_objects(cfg)), objects)
    env = _env(tmp_path, kubectl=k)
    env.wait_stabilization_window = lambda: True
    env.reset_environment()
    assert k.ops[:2] == [
        ("delete", "NetworkChaos", "sx-aaaaaaaaaaaa"),
        ("delete", "PodChaos", "sx-bbbbbbbbbbbb"),
    ]


def test_only_the_testbed_namespace_is_listed(tmp_path) -> None:
    """Objects elsewhere are never seen, so never swept or reported (0021, 0022)."""
    cfg = _cfg(tmp_path)
    k = ChaosKubectl(copy.deepcopy(_desired_objects(cfg)), {})
    seen = []
    original = k.get_json

    def get_json(kinds, *args):
        seen.append((kinds, args))
        return original(kinds, *args)

    k.get_json = get_json
    env = _env(tmp_path, kubectl=k)
    env._chaos_objects()
    assert seen and all(args == ("-n", cfg.namespace) for kinds, args in seen)


# --- NetworkChaos: the netem check (0012), unchanged ------------------------------------------


def test_netem_left_in_any_namespace_is_residue() -> None:
    out = (
        "net:[4026531840] qdisc noqueue 0: dev lo root refcnt 2\n"
        "net:[4026532999] qdisc netem 8001: dev eth0 root refcnt 2 limit 1000 delay 450ms\n"
    )
    found = parse_qdisc_output(out)
    assert len(found) == 1 and "netem" in found[0] and "4026532999" in found[0]


def test_an_uninspectable_namespace_fails_closed() -> None:
    with pytest.raises(NodeCheckError):
        parse_qdisc_output("SAFEOPS_QDISC_INSPECTION_ERROR: net:[1] tc missing\n")


# --- PodChaos: the pod-image check (0033 §16) -------------------------------------------------


IMAGE = "safeops-testbed:f94176c42488"
PAUSE = "registry.k8s.io/pause:3.10"


def _rs(name, image=IMAGE, containers=("payment",)) -> dict:
    return {
        "metadata": {"name": name},
        "spec": {
            "template": {"spec": {"containers": [{"name": c, "image": image} for c in containers]}}
        },
    }


def _pod(name, owner=("ReplicaSet", "payment-6d4"), images=(("payment", IMAGE),)) -> dict:
    meta: dict = {"name": name}
    if owner:
        meta["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "controller": True}]
    return {"metadata": meta, "spec": {"containers": [{"name": n, "image": i} for n, i in images]}}


def test_pods_running_their_templates_images_are_clean() -> None:
    sts = {
        "metadata": {"name": "postgres"},
        "spec": {
            "template": {"spec": {"containers": [{"name": "postgres", "image": "postgres:16"}]}}
        },
    }
    pods = [
        _pod("payment-6d4-a"),
        _pod("payment-6d4-b"),
        _pod("postgres-0", ("StatefulSet", "postgres"), (("postgres", "postgres:16"),)),
    ]
    assert pod_image_residue(pods, [_rs("payment-6d4")], [sts]) == []


def test_a_pause_swap_left_behind_is_residue() -> None:
    pods = [_pod("payment-6d4-a"), _pod("payment-6d4-b", images=(("payment", PAUSE),))]
    found = pod_image_residue(pods, [_rs("payment-6d4")], [])
    assert len(found) == 1 and "payment-6d4-b" in found[0] and PAUSE in found[0]


@pytest.mark.parametrize(
    "pod, replicasets, match",
    [
        (_pod("orphan", owner=None), [_rs("payment-6d4")], "no owning workload template"),
        (
            _pod("p", owner=("ReplicaSet", "gone")),
            [_rs("payment-6d4")],
            "no owning workload template",
        ),
        (_pod("p", owner=("Job", "x")), [_rs("payment-6d4")], "no owning workload template"),
        (
            _pod("p", images=(("payment", IMAGE), ("sidecar", PAUSE))),
            [_rs("payment-6d4")],
            "differ from",
        ),
    ],
)
def test_an_unresolvable_pod_is_reported_never_passed(pod, replicasets, match) -> None:
    found = pod_image_residue([pod], replicasets, [])
    assert len(found) == 1 and match in found[0]


def test_init_containers_are_checked_too() -> None:
    rs = _rs("payment-6d4")
    rs["spec"]["template"]["spec"]["initContainers"] = [{"name": "init", "image": IMAGE}]
    pod = _pod("payment-6d4-a")
    pod["spec"]["initContainers"] = [{"name": "init", "image": PAUSE}]
    assert "container init runs image" in pod_image_residue([pod], [rs], [])[0]


def test_verify_runs_the_pod_image_check(tmp_path) -> None:
    cfg = _cfg(tmp_path)
    k = ChaosKubectl(copy.deepcopy(_desired_objects(cfg)), {})

    class Node:
        def residue(self):
            return []

    env = _env(tmp_path, kubectl=k, node=Node())
    env.wait_stabilization_window = lambda: True
    env.capture_snapshot = lambda: __import__(
        "safeops.environment.desired", fromlist=["load_desired_state"]
    ).load_desired_state()
    env._unexpected = lambda *a: []
    env._pod_image_residue = lambda: ["Pod/payment-x: container payment runs image 'pause'"]
    result = env.verify_clean_state()
    assert not result.clean and result.problems == (
        "Pod/payment-x: container payment runs image 'pause'",
    )


# --- data preservation pin (0033 §16) ---------------------------------------------------------


def test_the_postgres_statefulset_keeps_its_pvc_by_default() -> None:
    """No persistentVolumeClaimRetentionPolicy: Kubernetes' default Retain keeps data-postgres-0
    across a scale to zero (upstream-dependency-failure)."""
    from safeops import manifests

    sts = [
        o
        for o in yaml.safe_load_all(
            (manifests.MANIFEST_DIR / "testbed" / "postgres.yaml").read_text()
        )
        if o and o.get("kind") == "StatefulSet"
    ]
    assert len(sts) == 1 and "persistentVolumeClaimRetentionPolicy" not in sts[0]["spec"]


# --- stability waits out a StatefulSet rollout before verify reads pod images -------------------


def _sts(status: dict, generation: int = 2) -> dict:
    return {
        "metadata": {"name": "postgres", "generation": generation},
        "spec": {"replicas": 1},
        "status": {"observedGeneration": 2, "readyReplicas": 1, **status},
    }


def test_stability_waits_for_a_statefulset_rollout() -> None:
    """The old pod stays Ready mid-rollout; stability holds verify back until the revisions
    converge, so the pod-image check never sees a pod mid-update."""
    from safeops.environment.manager import stability_problems

    def problems(sts):
        return [p for p in stability_problems([], [sts], [], [], []) if "StatefulSet" in p]

    assert problems(_sts({"currentRevision": "a", "updateRevision": "a"})) == []
    assert problems(_sts({"currentRevision": "a", "updateRevision": "b"})) == [
        "StatefulSet/postgres: rollout in progress"
    ]
    unobserved = _sts({"currentRevision": "a", "updateRevision": "a"}, generation=3)
    assert problems(unobserved) == ["StatefulSet/postgres: spec change not yet observed"]


def test_a_chaos_listing_failure_is_a_failed_cluster_read() -> None:
    """Decision 0036 §1: the CLI maps it as a cluster error, and a pre-run reset reports it
    as not clean (pre_run_dirty) instead of crashing."""
    from safeops.cluster import CommandError

    assert issubclass(ChaosInspectionError, CommandError)


@pytest.mark.historical_v3_run_path  # the V3 writer path (until M11B-4)
def test_a_chaos_listing_failure_at_pre_run_reset_is_a_discard_not_a_crash(
    offline_runner_factory,
) -> None:
    from safeops.experiment.runner import PreRunDiscard, RunUnit

    r = offline_runner_factory()

    def failing_reset():
        chaos_resources("networkchaos   chaos-mesh.org/v1alpha1   true   NetworkChaos\n")

    r.environment.reset_environment = failing_reset
    with pytest.raises(PreRunDiscard, match="pre-run reset failed: the API serves no"):
        r.run(RunUnit("bad-deployment-config", 0, 0))


def test_the_cli_maps_a_chaos_listing_failure_to_the_cluster_exit(monkeypatch) -> None:
    from typer.testing import CliRunner

    from safeops import cli
    from safeops.environment import manager

    class Env:
        def reset_environment(self):
            raise ChaosInspectionError("the API serves no ['podchaos'] (chaos-mesh.org)")

    monkeypatch.setattr(manager, "EnvironmentManager", Env)
    result = CliRunner().invoke(cli.app, ["reset"])
    assert result.exit_code == cli.EXIT_CLUSTER and "podchaos" in result.output
