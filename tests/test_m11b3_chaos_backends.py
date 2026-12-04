"""Milestone 11B-3 Stage B: the Chaos Mesh, Postgres StatefulSet and db-pool compound backends
(decision 0033 §7.7-§7.10, §8, §14, §15, §16, §19.2, §A2; record shapes: 0034 §3.3).

Against the fabricated testbed of tests/m11b3_fakes.py. No cluster, no Chaos Mesh, no
provider. Pinned:
- the exact NetworkChaos (both delays) and PodChaos objects, with every field 0033 §A2 freezes
  as absent really absent (device, target, externalTargets, reorder, duration);
- the neutral Chaos object name: one prefix plus the first 12 hex characters of sha256(run_id);
- the Postgres StatefulSet allowlist and the PUT that differs only in spec.replicas;
- the db-pool compound's exact order, its compensation after a partial failure, and its clear().
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import inspect
import re

import pytest

from safeops.cluster import CommandError
from safeops.executor import executor as executor_mod
from safeops.faults import backends as be
from safeops.faults.backends import (
    ContainmentError,
    FaultCompensationFailed,
    FaultInjectionError,
    json_differences,
    network_delay_chaos,
    pod_failure_chaos,
)
from safeops.faults.injector import FaultBackendRef, InjectedFault
from safeops.faults.mechanisms import (
    CHAOS_NAME_PREFIX,
    MECHANISMS,
    PostgresReplicasVariant,
    chaos_object_name,
)
from safeops.faults.spec import load_fault_spec
from tests.m11b3_fakes import (
    CFG,
    RUN_ID,
    T0,
    FakeCluster,
    Untouchable,
    injector,
    without_server_fields,
)

CHAOS = FaultBackendRef("chaos-mesh", "2.8.8")
K8S = FaultBackendRef("kubernetes-api", None)
NAME = chaos_object_name(RUN_ID)


def _network(latency: str) -> dict:
    """0033 §A2's table, written out: the only fields the object may have."""
    return {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": "NetworkChaos",
        "metadata": {"name": NAME, "namespace": "testbed"},
        "spec": {
            "selector": {"namespaces": ["testbed"], "labelSelectors": {"app": "postgres"}},
            "mode": "all",
            "action": "delay",
            "direction": "to",
            "delay": {"latency": latency, "jitter": "0ms", "correlation": "0"},
        },
    }


# --- Chaos object names (0033 §14) --------------------------------------------------------------


def test_the_neutral_prefix_is_one_pinned_constant() -> None:
    assert CHAOS_NAME_PREFIX == "safeops-run-"
    source = inspect.getsource(__import__("safeops.faults.mechanisms", fromlist=["x"]))
    assert source.count('"safeops-run-"') == 1  # defined exactly once


def test_the_name_is_the_prefix_and_twelve_hex_of_the_run_id_hash() -> None:
    digest = hashlib.sha256(RUN_ID.encode()).hexdigest()
    assert NAME == "safeops-run-" + digest[:12]
    assert re.fullmatch(r"safeops-run-[0-9a-f]{12}", NAME)
    assert chaos_object_name(RUN_ID) == NAME  # same run id, same name
    assert chaos_object_name(RUN_ID + "x") != NAME  # another run, another suffix
    assert chaos_object_name("a")[len(CHAOS_NAME_PREFIX) :] != chaos_object_name("b")[12:]
    with pytest.raises(ValueError):
        chaos_object_name("")


def test_the_name_carries_no_fault_truth() -> None:
    words = {"fault", "variant", "mechanism", "backend", "chaos", "mesh", "delay", "latency"}
    words |= {"network", "pod", "failure", "pool", "postgres", "service", "target", "kubernetes"}
    for m in MECHANISMS.values():
        words |= {m.fault_id, m.action, *m.backends, m.target_service, m.affected_service}
        words |= {vid for vid, _ in m.variants}
        words |= set(m.fault_id.split("-")) | set(m.action.split("_"))
    words |= {"orders", "inventory", "payment", "gateway"}
    for name in (NAME, CHAOS_NAME_PREFIX):
        for word in words:
            if len(word) > 2:
                assert word not in name, (word, name)


# --- the NetworkChaos construction (0033 §A2) ----------------------------------------------------


@pytest.mark.parametrize("delay_ms, latency", [(150, "150ms"), (450, "450ms")])
def test_the_networkchaos_is_exactly_the_frozen_table(delay_ms, latency) -> None:
    obj = network_delay_chaos(NAME, "testbed", "postgres", delay_ms)
    assert obj == _network(latency)
    for absent in ("device", "duration", "target", "externalTargets", "reorder", "targetDevice"):
        assert absent not in obj["spec"] and absent not in obj["spec"]["delay"]


@pytest.mark.parametrize(
    "fault_id, latency", [("db-pool-exhaustion", "150ms"), ("network-latency", "450ms")]
)
def test_each_fault_creates_its_own_frozen_delay(fault_id, latency) -> None:
    k = FakeCluster()
    injector(k).inject(fault_id, 0, run_id=RUN_ID)
    created = [o for o in k.sent if o["kind"] == "NetworkChaos"]
    assert created == [_network(latency)]


def test_network_latency_creates_one_object_and_clear_deletes_it() -> None:
    k = FakeCluster()
    inj = injector(k)
    fault = inj.inject("network-latency", 0, run_id=RUN_ID)
    assert k.ops == [("create", "NetworkChaos", NAME)]
    assert fault.backends == (CHAOS,) and fault.backend == CHAOS
    assert fault.chaos == be.ChaosRef(
        "NetworkChaos", "networkchaos.chaos-mesh.org", NAME, "testbed"
    )
    inj.clear(fault)
    assert k.ops[-1] == ("delete", "NetworkChaos", NAME) and k.chaos == {}


# --- PodChaos (0033 §7.8, §14) -------------------------------------------------------------------


def test_the_podchaos_is_exactly_the_frozen_object() -> None:
    assert pod_failure_chaos(NAME, "testbed", "payment", 120) == {
        "apiVersion": "chaos-mesh.org/v1alpha1",
        "kind": "PodChaos",
        "metadata": {"name": NAME, "namespace": "testbed"},
        "spec": {
            "selector": {"namespaces": ["testbed"], "labelSelectors": {"app": "payment"}},
            "mode": "all",
            "action": "pod-failure",
            "duration": "120s",
        },
    }


def test_pod_failure_creates_once_and_clear_deletes() -> None:
    k = FakeCluster()
    inj = injector(k)
    fault = inj.inject("pod-failure", 0, run_id=RUN_ID)
    assert k.ops == [("create", "PodChaos", NAME)]  # no Schedule, no pod deletion
    (obj,) = k.sent
    assert obj["spec"]["duration"] == "120s" and obj["spec"]["mode"] == "all"
    text = repr(obj)
    for word in ("pause", "Schedule", "image", "containerNames", "gracePeriod"):
        assert word not in text
    assert fault.backends == (CHAOS,)
    inj.clear(fault)
    assert k.ops[-1] == ("delete", "PodChaos", NAME)


def test_the_pod_failure_spec_sets_no_pause_image() -> None:
    from safeops.faults.spec import FAULTS_DIR

    raw = (FAULTS_DIR / "pod-failure.yaml").read_text()
    body = "\n".join(line.split("#")[0] for line in raw.splitlines())
    assert "pause" not in body and "image" not in body


@pytest.mark.parametrize("fault_id", ["pod-failure", "network-latency", "db-pool-exhaustion"])
def test_a_chaos_mechanism_without_a_run_id_is_refused_before_contact(fault_id) -> None:
    with pytest.raises(ContainmentError, match="run id"):
        injector(Untouchable()).inject(fault_id, 0)


@pytest.mark.parametrize("fault_id", ["pod-failure", "network-latency", "db-pool-exhaustion"])
def test_the_chaos_backend_carries_the_installed_chart_version(fault_id) -> None:
    class NoVersion(Untouchable):
        cfg = dataclasses.replace(CFG, chaos_mesh_version="")

    with pytest.raises(ContainmentError, match="chart version"):
        injector(NoVersion()).inject(fault_id, 0, run_id=RUN_ID)


# --- the Postgres StatefulSet backend (0033 §7.10, §15.3) ----------------------------------------


def test_postgres_replicas_one_to_zero_and_nothing_else() -> None:
    k = FakeCluster()
    read = copy.deepcopy(k.obj("StatefulSet", "postgres"))
    inj = injector(k)
    fault = inj.inject("upstream-dependency-failure", 0)
    assert k.ops == [("get", "statefulset", "postgres"), ("replace", "StatefulSet", "postgres")]
    (sent,) = k.sent
    assert json_differences(without_server_fields(read), sent) == [("spec", "replicas")]
    assert (read["spec"]["replicas"], sent["spec"]["replicas"]) == (1, 0)
    assert sent["metadata"]["resourceVersion"] == read["metadata"]["resourceVersion"]
    assert fault.backends == (K8S,) and fault.captured == {"replicas": 1}
    inj.clear(fault)
    assert k.obj("StatefulSet", "postgres")["spec"]["replicas"] == 1
    # The restore differs from the original only in the resourceVersion the first PUT moved.
    restored = json_differences(without_server_fields(read), k.sent[-1])
    assert restored == [("metadata", "resourceVersion")]


@pytest.mark.parametrize("current", [0, 2, None, True])
def test_any_current_value_but_one_is_refused(current) -> None:
    k = FakeCluster()
    k.obj("StatefulSet", "postgres")["spec"]["replicas"] = current
    with pytest.raises(FaultInjectionError, match="not 1"):
        injector(k).inject("upstream-dependency-failure", 0)
    assert k.writes() == []


def _sts_spec(**target):
    spec = load_fault_spec("upstream-dependency-failure")
    return dataclasses.replace(
        spec,
        injection=dataclasses.replace(
            spec.injection, target=dataclasses.replace(spec.injection.target, **target)
        ),
    )


@pytest.mark.parametrize(
    "bent",
    [
        {"name": "redis"},  # another StatefulSet
        {"kind": "Deployment"},  # another kind
        {"field": "spec.serviceName"},  # another field
        {"field": "spec.replicas/scale"},  # the scale subresource
    ],
)
def test_the_allowlist_refuses_before_contact(bent) -> None:
    with pytest.raises(ContainmentError):
        injector(Untouchable()).inject_spec(_sts_spec(**bent), 0)


@pytest.mark.parametrize("replicas", [2, -1, 1])
def test_only_zero_may_be_injected(replicas) -> None:
    spec = load_fault_spec("upstream-dependency-failure")
    bent = dataclasses.replace(
        spec,
        injection=dataclasses.replace(
            spec.injection, variants=(PostgresReplicasVariant(replicas),)
        ),
    )
    with pytest.raises(ContainmentError):
        injector(Untouchable()).inject_spec(bent, 0)


def test_another_namespace_is_refused_before_contact() -> None:
    inj = injector(Untouchable())
    inj._namespace = "postgres-prod"
    with pytest.raises(ContainmentError, match="namespace"):
        inj.inject("upstream-dependency-failure", 0)


@pytest.mark.parametrize(
    "extra",
    [
        ("spec", "serviceName", "other-svc"),
        ("spec", "template", {"metadata": {}}),
        ("metadata", "labels", {"app": "x"}),
        ("spec", "updateStrategy", {"type": "OnDelete"}),
    ],
)
def test_a_put_changing_any_other_field_is_refused_before_it_is_sent(extra) -> None:
    k = FakeCluster()
    backend = be.PostgresReplicas(k, "testbed")

    def build(sts, value):
        sent = be._with_replicas(sts, value)
        sent[extra[0]][extra[1]] = extra[2]
        return sent

    with pytest.raises(ContainmentError, match="only spec.replicas"):
        backend._write(1, 0, build)
    assert k.writes() == []


def test_the_statefulset_backend_never_scales() -> None:
    """Code, not prose: no call and no string the backend sends names a scale operation."""
    import ast

    for obj in (be.PostgresReplicas, be._with_replicas, be.only_replicas_changed):
        tree = ast.parse(inspect.getsource(obj).lstrip())
        docstrings = {
            id(n.body[0].value)
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef | ast.ClassDef)
            and n.body
            and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert "scale" not in node.attr.lower(), node.attr
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) not in docstrings:
                    assert "scale" not in node.value.lower(), node.value
    assert be.POSTGRES_ALLOWLIST == {
        "namespace": "testbed",
        "kind": "StatefulSet",
        "name": "postgres",
        "field": "spec.replicas",
        "from": 1,
        "to": 0,
    }


# --- the db-pool compound (0033 §7.7) ------------------------------------------------------------


def _pool(k) -> str:
    return k.obj("ConfigMap", "db-pool-config")["data"]["max_pool_size"]


def test_the_compound_runs_chaos_then_configmap_then_restart() -> None:
    k = FakeCluster()
    cm = copy.deepcopy(k.obj("ConfigMap", "db-pool-config"))
    orders = copy.deepcopy(k.obj("Deployment", "orders"))
    fault = injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert k.writes() == [
        ("create", "NetworkChaos", NAME),
        ("replace", "ConfigMap", "db-pool-config"),
        ("replace", "Deployment", "orders"),
    ]
    assert k.ops[0] == ("get", "configmap", "db-pool-config")  # the pre-state, read first
    chaos, cm_sent, orders_sent = k.sent
    assert chaos == _network("150ms")
    # The ConfigMap: only max_pool_size, "10" -> "1", as strings, with its resourceVersion.
    assert json_differences(without_server_fields(cm), cm_sent) == [("data", "max_pool_size")]
    assert cm_sent["data"]["max_pool_size"] == "1"
    assert cm_sent["metadata"]["resourceVersion"] == cm["metadata"]["resourceVersion"]
    # The restart: the executor's template annotation, nothing else; default strategy kept.
    restart = ("spec", "template", "metadata", "annotations", executor_mod.RESTART_ANNOTATION)
    assert json_differences(without_server_fields(orders), orders_sent) == [restart]
    assert orders_sent["spec"]["template"]["metadata"]["annotations"][restart[-1]] == (
        T0.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    )
    assert orders_sent["spec"]["strategy"] == orders["spec"]["strategy"]  # never Recreate
    assert fault.backends == (CHAOS, K8S) and fault.backend is None
    assert fault.captured == {"max_pool_size": "10", "injected": "1"}


def test_the_restart_is_the_executors_template_restart() -> None:
    assert (
        inspect.getsource(executor_mod.ActionExecutor._restart_value).count(
            be.RESTART_TIMESTAMP_FORMAT
        )
        == 1
    )
    assert be.restart_annotation_value(T0) == "2026-12-03T12:00:00.000000Z"


@pytest.mark.parametrize("current", ["1", "5", "30", 10, "10 ", None])
def test_a_pool_not_exactly_the_string_10_is_refused_before_any_write(current) -> None:
    k = FakeCluster()
    if current is None:
        del k.obj("ConfigMap", "db-pool-config")["data"]["max_pool_size"]
    else:
        k.obj("ConfigMap", "db-pool-config")["data"]["max_pool_size"] = current
    with pytest.raises(FaultInjectionError, match="not the healthy '10'"):
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert k.writes() == []


def test_a_step_1_failure_runs_nothing_else() -> None:
    """A refused create: only the run's own Chaos object is deleted (absent is fine; decision
    0038 §3), and no other step runs."""
    k = FakeCluster()
    k.fail[("create", "NetworkChaos", NAME)] = CommandError("kubectl create failed: denied")
    with pytest.raises(CommandError, match="denied"):
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert k.writes() == [("create", "NetworkChaos", NAME), ("delete", "NetworkChaos", NAME)]
    assert _pool(k) == "10"


@pytest.mark.parametrize(
    ("fault_id", "kind"),
    [
        ("db-pool-exhaustion", "NetworkChaos"),
        ("network-latency", "NetworkChaos"),
        ("pod-failure", "PodChaos"),
    ],
)
def test_a_chaos_create_that_landed_then_failed_is_deleted(fault_id, kind) -> None:
    """Decision 0038 §3: the server stored the Chaos object, then the client errored. The run's
    object is deleted again and the original failure re-raised; nothing is reported injected."""
    k = FakeCluster()
    k.fail_after[("create", kind, NAME)] = CommandError("create timed out")
    with pytest.raises(CommandError, match="create timed out") as exc:
        injector(k).inject(fault_id, 0, run_id=RUN_ID)
    assert not isinstance(exc.value, FaultCompensationFailed)
    assert k.writes() == [("create", kind, NAME), ("delete", kind, NAME)] and k.chaos == {}
    assert any("compensated" in note for note in exc.value.__notes__)
    assert _pool(k) == "10"


def test_a_compensating_restore_that_landed_then_failed_still_restarts_orders() -> None:
    """Decision 0038 §3: the step-3 restart and then the compensating ConfigMap PUT both time out
    after apply. The pool is read back ("10"), so orders is still restarted on it."""
    k = FakeCluster()
    k.fail_after[("replace", "Deployment", "orders")] = CommandError("restart timed out")
    original_replace = k.replace
    configmaps = []

    def replace(objects):
        objects = list(objects)
        if objects[0]["kind"] == "ConfigMap":
            configmaps.append(objects[0])
            if len(configmaps) == 2:  # the compensating restore: stored, then an error
                original_replace(objects)
                raise CommandError("restore timed out")
        original_replace(objects)

    k.replace = replace
    with pytest.raises(CommandError, match="restart timed out") as exc:
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert not isinstance(exc.value, FaultCompensationFailed)
    restarts = [o for o in k.sent if o["kind"] == "Deployment"]
    assert len(restarts) == 2 and _restart_value(restarts[1]) > _restart_value(restarts[0])
    assert _pool(k) == "10" and k.chaos == {}


def test_a_step_2_failure_deletes_the_runs_chaos_and_keeps_the_original_error() -> None:
    k = FakeCluster()
    k.fail[("replace", "ConfigMap", "db-pool-config")] = CommandError("conflict")
    with pytest.raises(CommandError, match="conflict") as exc:
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert k.writes() == [
        ("create", "NetworkChaos", NAME),
        ("replace", "ConfigMap", "db-pool-config"),
        ("delete", "NetworkChaos", NAME),
    ]
    assert any("compensated" in n for n in exc.value.__notes__)
    assert k.chaos == {} and _pool(k) == "10"


def _restart_value(obj: dict) -> str | None:
    annotations = obj["spec"]["template"].get("metadata", {}).get("annotations") or {}
    return annotations.get(executor_mod.RESTART_ANNOTATION)


def test_a_step_3_failure_restores_the_pool_restarts_orders_then_deletes_the_chaos() -> None:
    """Issue #8: whether or not the failed restart landed, the restored pool is consumed by one
    more orders restart before the NetworkChaos is deleted."""
    k = FakeCluster()
    k.fail[("replace", "Deployment", "orders")] = CommandError("orders write failed")
    with pytest.raises(CommandError, match="orders write failed") as exc:
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert k.writes() == [
        ("create", "NetworkChaos", NAME),
        ("replace", "ConfigMap", "db-pool-config"),
        ("replace", "Deployment", "orders"),  # refused: never stored
        ("replace", "ConfigMap", "db-pool-config"),  # "1" -> the captured "10"
        ("replace", "Deployment", "orders"),  # the compensation restart, on "10"
        ("delete", "NetworkChaos", NAME),
    ]
    assert _pool(k) == "10" and k.chaos == {}
    assert _restart_value(k.obj("Deployment", "orders")) is not None
    assert any("compensated" in note for note in exc.value.__notes__)


def test_a_step_3_restart_that_landed_then_failed_is_restarted_again_on_the_restored_pool():
    """Issue #8, timeout after apply: the uncertain restart PUT is stored by the server (new
    orders pods may start on pool size 1), then the client errors. Compensation restores "10",
    restarts orders again with a strictly later value, deletes the NetworkChaos, and re-raises
    the original failure: nothing is reported injected, and no InjectedFault exists."""
    k = FakeCluster()
    k.fail_after[("replace", "Deployment", "orders")] = CommandError("restart timed out")
    inj = injector(k)
    with pytest.raises(CommandError, match="restart timed out") as exc:
        inj.inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert not isinstance(exc.value, FaultCompensationFailed)
    restarts = [o for o in k.sent if o["kind"] == "Deployment"]
    assert len(restarts) == 2  # the uncertain one (stored), then exactly one compensation
    first, second = (_restart_value(o) for o in restarts)
    assert first is not None and second is not None and second > first  # strictly later
    # The pool was back at "10" before the compensation restart was sent.
    order = [(o["kind"], o.get("data", {}).get("max_pool_size")) for o in k.sent]
    assert order == [
        ("NetworkChaos", None),
        ("ConfigMap", "1"),
        ("Deployment", None),
        ("ConfigMap", "10"),
        ("Deployment", None),
    ]
    assert k.writes()[-1] == ("delete", "NetworkChaos", NAME) and k.chaos == {}
    assert _pool(k) == "10"
    assert _restart_value(k.obj("Deployment", "orders")) == second  # the stored template
    assert any("restart orders" in note for note in exc.value.__notes__)


def test_a_failed_compensation_restart_surfaces_both_failures_and_still_deletes_the_chaos():
    k = FakeCluster()
    k.fail_after[("replace", "Deployment", "orders")] = CommandError("restart timed out")
    original_replace = k.replace
    deployments = []

    def replace(objects):
        objects = list(objects)
        if objects[0]["kind"] == "Deployment":
            deployments.append(objects[0])
            if len(deployments) == 2:  # the compensation restart
                raise CommandError("compensation restart failed")
        original_replace(objects)

    k.replace = replace
    with pytest.raises(FaultCompensationFailed) as exc:
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    text = str(exc.value)
    assert "restart timed out" in text and "compensation restart failed" in text
    assert isinstance(exc.value.__cause__, CommandError)  # the original, preserved
    assert ("delete", "NetworkChaos", NAME) in k.ops and k.chaos == {}
    assert _pool(k) == "10"


def test_a_failed_restore_skips_the_compensation_restart() -> None:
    """Restarting on "1" would undo nothing: the restart runs only after the restore."""
    k = FakeCluster()
    k.fail_after[("replace", "Deployment", "orders")] = CommandError("restart timed out")
    original_replace = k.replace
    kinds = []

    def replace(objects):
        objects = list(objects)
        kinds.append(objects[0]["kind"])
        if kinds.count("ConfigMap") == 2:
            raise CommandError("restore failed")
        original_replace(objects)

    k.replace = replace
    with pytest.raises(FaultCompensationFailed, match="restore failed"):
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert kinds.count("Deployment") == 1  # no second restart
    assert ("delete", "NetworkChaos", NAME) in k.ops


def test_a_failed_compensation_surfaces_both_failures() -> None:
    k = FakeCluster()
    k.fail[("replace", "Deployment", "orders")] = CommandError("orders write failed")

    original_replace = k.replace
    calls = []

    def replace(objects):
        objects = list(objects)
        calls.append(objects[0]["kind"])
        if calls.count("ConfigMap") == 2:  # the restore
            raise CommandError("restore failed")
        original_replace(objects)

    k.replace = replace
    with pytest.raises(FaultCompensationFailed) as exc:
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    text = str(exc.value)
    assert "orders write failed" in text and "restore failed" in text
    assert isinstance(exc.value.__cause__, CommandError)
    assert not isinstance(exc.value, FaultInjectionError)  # infrastructure, not injection_failed
    assert ("delete", "NetworkChaos", NAME) in k.ops  # every compensation step attempted


def test_clear_deletes_the_chaos_restores_the_key_and_restarts_orders() -> None:
    k = FakeCluster()
    inj = injector(k)
    fault = inj.inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    k.ops.clear()
    inj.clear(fault)
    assert k.writes() == [
        ("delete", "NetworkChaos", NAME),
        ("replace", "ConfigMap", "db-pool-config"),
        ("replace", "Deployment", "orders"),
    ]
    assert _pool(k) == "10"


@pytest.mark.parametrize(
    "target",
    [
        {"name": "orders-config"},
        {"key": "connection_timeout_ms"},
        {"restart": "gateway"},
        {"app": "orders"},
    ],
)
def test_the_compound_refuses_another_target_before_contact(target) -> None:
    spec = load_fault_spec("db-pool-exhaustion")
    bent = dataclasses.replace(
        spec,
        injection=dataclasses.replace(
            spec.injection, target=dataclasses.replace(spec.injection.target, **target)
        ),
    )
    with pytest.raises(ContainmentError):
        injector(Untouchable()).inject_spec(bent, 0, run_id=RUN_ID)


@pytest.mark.parametrize("pool, delay", [(2, 150), (1, 450), (10, 150)])
def test_the_compound_refuses_another_value_before_contact(pool, delay) -> None:
    from safeops.faults.mechanisms import PoolDelayVariant

    spec = load_fault_spec("db-pool-exhaustion")
    bent = dataclasses.replace(
        spec,
        injection=dataclasses.replace(spec.injection, variants=(PoolDelayVariant(pool, delay),)),
    )
    with pytest.raises(ContainmentError):
        injector(Untouchable()).inject_spec(bent, 0, run_id=RUN_ID)


def test_the_compound_records_its_backends_only_when_it_succeeded() -> None:
    k = FakeCluster()
    k.fail[("replace", "Deployment", "orders")] = CommandError("x")
    with pytest.raises(CommandError):
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)  # no InjectedFault exists
    fault = injector(FakeCluster()).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert [b.name for b in fault.backends] == ["chaos-mesh", "kubernetes-api"]


# --- the injected-fault record (0003 F1; 0034 §3.3) ----------------------------------------------


def test_an_injected_fault_names_its_backends_sorted_and_distinct() -> None:
    spec = load_fault_spec("db-pool-exhaustion")
    v = spec.injection.variants[0]
    with pytest.raises(ValueError, match="sorted"):
        InjectedFault(spec, 0, 0, v, None, T0, None, backends=(K8S, CHAOS))
    with pytest.raises(ValueError, match="sorted"):
        InjectedFault(spec, 0, 0, v, None, T0, None, backends=(CHAOS, CHAOS))
    with pytest.raises(ValueError, match="compound"):
        InjectedFault(spec, 0, 0, v, None, T0, CHAOS, backends=(CHAOS, K8S))
    with pytest.raises(ValueError, match="backends that ran"):
        InjectedFault(spec, 0, 0, v, None, T0, None)


# --- each allowlist holds on its own, not only behind the shared contract check ----------------


@pytest.fixture
def no_shared_contract(monkeypatch):
    """Disable check_contract, so the mechanism's own allowlist is what's tested."""
    monkeypatch.setattr(be, "check_contract", lambda spec, variant, ns: None)


@pytest.mark.parametrize(
    "bent, variant",
    [
        ({"name": "redis"}, 0),
        ({"kind": "Deployment"}, 0),
        ({"field": "spec.serviceName"}, 0),
        ({}, 2),
        ({}, -1),
    ],
)
def test_the_postgres_allowlist_holds_by_itself(no_shared_contract, bent, variant) -> None:
    spec = _sts_spec(**bent)
    with pytest.raises(ContainmentError):
        be.PostgresReplicas(Untouchable(), "testbed").apply(spec, PostgresReplicasVariant(variant))


def test_the_postgres_allowlist_refuses_another_namespace_by_itself(no_shared_contract) -> None:
    spec = load_fault_spec("upstream-dependency-failure")
    with pytest.raises(ContainmentError):
        be.PostgresReplicas(Untouchable(), "default").apply(spec, spec.injection.variants[0])


@pytest.mark.parametrize(
    "target, pool",
    [({"name": "orders-config"}, 1), ({"key": "log_level"}, 1), ({"restart": "gateway"}, 1),
     ({"app": "orders"}, 1), ({}, 2)],
)  # fmt: skip
def test_the_pool_allowlist_holds_by_itself(no_shared_contract, target, pool) -> None:
    from safeops.faults.mechanisms import PoolDelayVariant

    spec = load_fault_spec("db-pool-exhaustion")
    bent = dataclasses.replace(
        spec,
        injection=dataclasses.replace(
            spec.injection, target=dataclasses.replace(spec.injection.target, **target)
        ),
    )
    backend = be.PoolWithPostgresDelay(Untouchable(), "testbed", "2.8.8", RUN_ID, lambda: T0)
    with pytest.raises(ContainmentError):
        backend.apply(bent, PoolDelayVariant(pool, 150))


# --- M11B-3 review fixes (decision 0037) --------------------------------------------------------


def test_a_step_2_write_that_landed_is_restored_before_the_chaos_is_deleted() -> None:
    """A ConfigMap PUT the server applied but whose response was lost (a timeout)."""
    k = FakeCluster()
    k.fail_after[("replace", "ConfigMap", "db-pool-config")] = CommandError("timed out")
    with pytest.raises(CommandError, match="timed out") as exc:
        injector(k).inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    assert k.writes() == [
        ("create", "NetworkChaos", NAME),
        ("replace", "ConfigMap", "db-pool-config"),  # landed, then failed
        ("replace", "ConfigMap", "db-pool-config"),  # "1" -> "10"
        ("delete", "NetworkChaos", NAME),
    ]
    assert _pool(k) == "10" and k.chaos == {}
    assert any("compensated" in n for n in exc.value.__notes__)


def test_a_restart_value_is_always_later_than_the_one_on_the_template() -> None:
    before = "2026-12-03T12:00:00.000000Z"
    assert be.next_restart_value(None, T0) == before
    assert be.next_restart_value(before, T0) == "2026-12-03T12:00:00.000001Z"
    assert be.next_restart_value("2026-12-03T13:00:00Z", T0) == "2026-12-03T13:00:00.000001Z"
    assert be.next_restart_value("2026-12-03T11:00:00Z", T0) == before
    assert be.next_restart_value("not a time", T0) == before


def test_clear_restarts_orders_even_on_the_injections_clock_reading() -> None:
    """Inject and clear on one clock reading: clear's restart still changes the template."""
    k = FakeCluster()
    inj = injector(k)
    fault = inj.inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    key = executor_mod.RESTART_ANNOTATION
    first = k.obj("Deployment", "orders")["spec"]["template"]["metadata"]["annotations"][key]
    inj.clear(fault)
    second = k.obj("Deployment", "orders")["spec"]["template"]["metadata"]["annotations"][key]
    assert second > first


def test_db_pool_clear_after_remediation_only_deletes_the_chaos() -> None:
    k = FakeCluster()
    inj = injector(k)
    fault = inj.inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    k.obj("ConfigMap", "db-pool-config")["data"]["max_pool_size"] = "10"  # patch_configmap
    k.ops.clear()
    inj.clear(fault)
    assert k.writes() == [("delete", "NetworkChaos", NAME)]
