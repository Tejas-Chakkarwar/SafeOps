"""Milestone 11B-3 test fakes: a fabricated testbed for the fault-injection backends.

The objects are the real testbed manifests (rendered offline exactly as reset renders them),
made to look like what the API server returns: a resourceVersion, a uid, managedFields, a
status, and the defaulted fields a live object carries (a Deployment's RollingUpdate 25%/25%
strategy, a Service's clusterIP and type, a StatefulSet's update strategy). Every call is
logged, in order, so a test can assert exactly what was read, written, created and deleted.

No cluster, no docker, no provider: every injection here is fabricated.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime

from safeops import manifests
from safeops.cluster import load_cluster_config
from safeops.faults.injector import FaultInjector
from safeops.topology import load_topology

CFG = load_cluster_config()
TOPOLOGY = load_topology()
T0 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
RUN_ID = "0b6f3c1e-5a52-4d8e-9a43-6f1d2b7c8e90"
RESOURCE = {
    "Deployment": "deployment",
    "Service": "service",
    "StatefulSet": "statefulset",
    "ConfigMap": "configmap",
}


def _liveify(obj: dict, rv: int) -> dict:
    obj = copy.deepcopy(obj)
    meta = obj["metadata"]
    meta["resourceVersion"] = str(rv)
    meta["uid"] = f"00000000-0000-0000-0000-{rv:012d}"
    meta["managedFields"] = [{"manager": "kubectl", "operation": "Apply"}]
    kind = obj["kind"]
    if kind == "Deployment":
        obj["spec"]["strategy"] = {
            "type": "RollingUpdate",
            "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"},
        }
        obj["spec"]["revisionHistoryLimit"] = 10
        obj["status"] = {"replicas": 2, "readyReplicas": 2}
    elif kind == "Service":
        obj["spec"].setdefault("clusterIP", "10.96.0.42")
        obj["spec"]["type"] = "ClusterIP"
        obj["spec"]["sessionAffinity"] = "None"
        obj["status"] = {"loadBalancer": {}}
    elif kind == "StatefulSet":
        obj["spec"]["podManagementPolicy"] = "OrderedReady"
        obj["spec"]["updateStrategy"] = {"type": "RollingUpdate"}
        obj["spec"]["revisionHistoryLimit"] = 10
        obj["status"] = {"replicas": 1, "readyReplicas": 1, "currentRevision": "postgres-1"}
    return obj


def live_objects() -> dict[tuple[str, str], dict]:
    """The testbed as the API server would return it, keyed by (resource, name)."""
    values = manifests.template_values(CFG, manifests.image_refs())
    out = {}
    rv = 100
    for f in manifests.manifest_files("testbed"):
        for obj in manifests.load_objects(f, values):
            if obj["kind"] in RESOURCE:
                rv += 1
                out[(RESOURCE[obj["kind"]], obj["metadata"]["name"])] = _liveify(obj, rv)
    return out


class FakeCluster:
    """The guarded Kubectl's surface the backends use: get_json, replace, create, delete.
    ``fail`` maps an op key, e.g. ("replace", "ConfigMap", "db-pool-config"), to the exception
    that op raises (once)."""

    def __init__(self, objects: dict | None = None) -> None:
        self.cfg = CFG
        self.store = live_objects() if objects is None else objects
        self.ops: list[tuple] = []
        self.sent: list[dict] = []  # every object replaced or created, as sent
        self.fail: dict[tuple, Exception] = {}
        # Like ``fail``, but raised AFTER the write is stored: a request the server applied
        # whose response was lost (a timeout).
        self.fail_after: dict[tuple, Exception] = {}
        self.chaos: dict[tuple[str, str], dict] = {}
        self._rv = 1000

    def _maybe_fail(self, key: tuple) -> None:
        exc = self.fail.pop(key, None)
        if exc is not None:
            raise exc

    def obj(self, kind: str, name: str) -> dict:
        return self.store[(RESOURCE[kind], name)]

    def get_json(self, resource: str, name: str, *rest: str) -> dict:
        assert rest == ("-n", "testbed"), rest
        self.ops.append(("get", resource, name))
        self._maybe_fail(("get", resource, name))
        return copy.deepcopy(self.store[(resource, name)])

    def replace(self, objects) -> None:
        objects = list(objects)
        assert len(objects) == 1, "one object per write"
        obj = copy.deepcopy(objects[0])
        key = ("replace", obj["kind"], obj["metadata"]["name"])
        self.ops.append(key)
        self.sent.append(copy.deepcopy(obj))
        self._maybe_fail(key)
        stored = self.store[(RESOURCE[obj["kind"]], obj["metadata"]["name"])]
        if obj["metadata"].get("resourceVersion") != stored["metadata"]["resourceVersion"]:
            raise AssertionError("a PUT must carry the object's current resourceVersion")
        self._rv += 1
        obj["metadata"]["resourceVersion"] = str(self._rv)
        obj["status"] = stored.get("status")
        self.store[(RESOURCE[obj["kind"]], obj["metadata"]["name"])] = obj
        exc = self.fail_after.pop(key, None)
        if exc is not None:
            raise exc

    def create(self, objects) -> None:
        objects = list(objects)
        assert len(objects) == 1
        obj = copy.deepcopy(objects[0])
        key = ("create", obj["kind"], obj["metadata"]["name"])
        self.ops.append(key)
        self.sent.append(copy.deepcopy(obj))
        self._maybe_fail(key)
        self.chaos[(obj["kind"], obj["metadata"]["name"])] = obj
        exc = self.fail_after.pop(key, None)
        if exc is not None:
            raise exc

    def delete(self, resource: str, kind: str, name: str, namespace: str, timeout_s=180) -> None:
        assert namespace == "testbed"
        key = ("delete", kind, name)
        self.ops.append(key)
        self._maybe_fail(key)
        self.chaos.pop((kind, name), None)

    def writes(self) -> list[tuple]:
        return [op for op in self.ops if op[0] in ("replace", "create", "delete")]


class Untouchable:
    """A Kubectl that fails the test if anything reaches the cluster: containment and the
    bad-image gates must refuse before any contact."""

    cfg = CFG

    def __getattr__(self, name):
        raise AssertionError(f"the cluster was touched ({name}) after an invalid injection")


def injector(kubectl, **kw) -> FaultInjector:
    inj = FaultInjector(kubectl=kubectl, topology=TOPOLOGY, wall_clock=lambda: T0, **kw)
    inj._namespace = "testbed"
    return inj


def without_server_fields(obj: dict) -> dict:
    obj = copy.deepcopy(obj)
    obj.pop("status", None)
    obj["metadata"].pop("managedFields", None)
    return obj
