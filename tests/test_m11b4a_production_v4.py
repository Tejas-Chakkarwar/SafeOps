"""Milestone 11B-4a: the production RunRecordV4 path and real injection provenance.

Offline, on fabricated inputs: the real runner, the real FaultInjector over the B-3 fake
cluster (tests/m11b3_fakes.py), the real alert generator, the real writer and the real schema,
for every one of the ten production specs in faults/. No cluster, provider or docker contact.

- issue #6: the runner's one canonical run id reaches the injector and names the Chaos
  objects; the record takes the injected variant, its id and parameters and the backends that
  completed from the injection result, and the writer cross-checks them against the spec and
  the seed before writing anything (0034 §3.3, §3.4);
- 0033 §6.3 / 0034 §6: the attribution check runs inside stage alert, after the settled
  post-fault snapshot and before build_alert; a pass adds nothing to the record, a failure is
  the exact pre-agent attribution_unverified discard;
- issue #5: production runs write version 4 on the production specs, while the historical
  version 1-3 validators stay independent of faults/;
- 0034 §7 rows on records the production writer wrote; write, reload and revalidate.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from safeops.cluster import CommandError
from safeops.domain import MAX_DISCARD_ERROR
from safeops.environment.preflight import ImageCachePreflight
from safeops.environment.snapshot import Snapshot
from safeops.environment.workload import WindowMeasurement, load_workload_settings
from safeops.experiment import records as records_module
from safeops.experiment.records import RecordWriteError, load_record
from safeops.experiment.runner import AttributionUnverified, InjectionProvenanceMismatch, RunUnit
from safeops.experiment.schema import (
    SCHEMA_VERSION,
    RecordValidationError,
    RunRecordV1,
    RunRecordV2,
    RunRecordV3,
    RunRecordV4,
    validate_record_json,
)
from safeops.faults.attribution import InjectionEvidence, network_delay_evidence
from safeops.faults.injector import FaultBackendRef
from safeops.faults.mechanisms import (
    CHAOS_NAME_PREFIX,
    MECHANISMS,
    PodFailureVariant,
    ReplicasVariant,
    Variant,
    chaos_object_name,
    variant_params,
)
from safeops.faults.spec import load_fault_spec
from tests.conftest import FakeEnvironment, FakeInjector, fault_snapshots
from tests.m11b3_fakes import CFG, TOPOLOGY, FakeCluster, injector
from tests.test_m5_records import Agent, RunClock, _records, _runner

FAULTS = tuple(m.fault_id for m in MECHANISMS.values())
CHAOS_FAULTS = ("pod-failure", "network-latency", "db-pool-exhaustion")
RUN_ID = "7d3c0a52-91f4-4c1e-8b0e-2f6a9d4e5b17"
OTHER_RUN_ID = "1f2e3d4c-5b6a-4978-8a1b-2c3d4e5f6a7b"
SECOND_RUN_ID = "9a8b7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d"
CHAOS_NAME = CHAOS_NAME_PREFIX + hashlib.sha256(RUN_ID.encode()).hexdigest()[:12]
HISTORICAL = Path(__file__).resolve().parent / "fixtures"
PASS = ImageCachePreflight("PASS", ("safeops-control-plane",), (), "absent on every node")


# --- fakes ---------------------------------------------------------------------------------------


class DetectionWorkload:
    """The injector's detection windows: every scheduled attempt failed (a held window)."""

    settings = load_workload_settings()

    def __init__(self) -> None:
        self.windows = 0

    def measure_window(self, attempts: int) -> WindowMeasurement:
        self.windows += 1
        summary = {
            "state": "complete",
            "size": attempts,
            "scheduled": attempts,
            "succeeded": 0,
            "failed": attempts,
            "server_error_responses": attempts,
            "success_rate": 0.0,
            "p95_latency_ms": None,
            "deadline_s": 1.0,
        }
        return WindowMeasurement(f"wd{self.windows}", "complete", attempts, attempts, summary)


def _pod(name: str, kind: str, owner: str) -> dict:
    ref = {"kind": kind, "name": owner, "controller": True}
    return {"metadata": {"name": name, "ownerReferences": [ref]}}


PODS = [
    _pod("postgres-0", "StatefulSet", "postgres"),
    _pod("orders-6d9f-abcde", "ReplicaSet", "orders-6d9f"),
]
REPLICASETS = [_pod("orders-6d9f", "Deployment", "orders")]


def _injected(*ids: str) -> dict:
    records = [{"id": i, "selectorKey": ".", "phase": "Injected"} for i in ids]
    return {"experiment": {"containerRecords": records}}


class ProductionCluster(FakeCluster):
    """The B-3 fake cluster plus what the evaluator reads back at stage alert: the testbed's pod
    and ReplicaSet lists, and each Chaos object the run created with the status Chaos Mesh
    writes (``status``, by default every postgres pod Injected)."""

    def __init__(self, status: dict | None = None) -> None:
        super().__init__()
        self.status = _injected("testbed/postgres-0") if status is None else status

    def get_json(self, resource: str, name: str, *rest: str) -> dict:
        if name == "-n":  # a list in the namespace
            assert rest == ("testbed",), rest
            self.ops.append(("list", resource))
            return {"items": copy.deepcopy({"pods": PODS, "replicasets": REPLICASETS}[resource])}
        if resource.endswith(".chaos-mesh.org"):
            assert rest == ("-n", "testbed"), rest
            self.ops.append(("get", resource, name))
            (obj,) = [o for (_, n), o in self.chaos.items() if n == name]
            return {**copy.deepcopy(obj), "status": copy.deepcopy(self.status)}
        return super().get_json(resource, name, *rest)


def _set(snapshot: Snapshot, key: tuple[str, str], **changes) -> Snapshot:
    resources = copy.deepcopy(dict(snapshot.resources))
    resources[key].update(changes)
    return Snapshot(resources, snapshot.projection_version)


def post_fault_snapshot(fault_id: str) -> Snapshot:
    """The settled post-fault snapshot each fault's predeclared condition expects (0033 §6.4)."""
    pre, bdc = fault_snapshots()
    m = next(m for m in MECHANISMS.values() if m.fault_id == fault_id)
    svc = ("Service", f"{m.target_service}-svc")
    if m.attribution == "A1":  # target endpoints lost
        return _set(pre, svc, ready_endpoint_count=0)
    if fault_id == "bad-deployment-config":  # A2: orders' template changed
        return bdc
    if fault_id == "db-pool-exhaustion":  # A2: orders' ConfigMap changed
        cm = copy.deepcopy(pre.resources[("ConfigMap", "db-pool-config")])
        cm["numeric"]["max_pool_size"] = 1.0
        return _set(pre, ("ConfigMap", "db-pool-config"), **cm)
    if m.attribution == "A3":  # postgres unavailable
        return _set(pre, ("Service", "postgres-svc"), ready_endpoint_count=0)
    return pre  # A4: nothing manageable changed; the delay is the injected-fault evidence


class FaultEnvironment(FakeEnvironment):
    """FakeEnvironment with the fault's own pre-fault/post-fault pair."""

    def __init__(self, fault_id: str) -> None:
        super().__init__()
        self.prefault = fault_snapshots()[0]
        self.postfault = post_fault_snapshot(fault_id)


class SeeingAgent(Agent):
    """The fabricated agent, keeping each runtime context it was given."""

    def __init__(self) -> None:
        super().__init__()
        self.contexts: list = []

    def investigate(self, context):
        self.contexts.append(context)
        return super().investigate(context)


class SpyAlerts:
    def __init__(self, real) -> None:
        self.real, self.calls = real, []

    def build_alert(self, verification):
        self.calls.append(verification)
        return self.real.build_alert(verification)


def production_runner(tmp_path, fault_id: str, *, cluster=None, injector_=None, **kw):
    """The real runner, injector, alert generator and writer; fabricated agent, routing and
    measurements (tests/test_m5_records.py). The run id is fixed to RUN_ID."""
    cluster = cluster if cluster is not None else ProductionCluster()
    inj = injector_ or injector(
        cluster,
        workload=DetectionWorkload(),
        image_preflight=lambda: PASS,
        loaded_images=lambda: frozenset(),
    )
    r = _runner(tmp_path, injector=inj, **kw)
    r.environment = FaultEnvironment(fault_id)
    r.agent = SeeingAgent()
    r.alerts = SpyAlerts(r.alerts)
    r._new_run_id = lambda: RUN_ID
    r.cluster_fake = cluster
    return r


def _paths(tmp_path) -> list[Path]:
    return sorted((tmp_path / "runs").glob("*.json"))


def _rejected(tmp_path) -> list[Path]:
    return sorted((tmp_path / "runs" / "rejected").glob("*.json"))


def _keys(obj) -> set[str]:
    if isinstance(obj, dict):
        return set(obj) | set().union(*(_keys(v) for v in obj.values()))
    if isinstance(obj, list):
        return set().union(*(_keys(v) for v in obj)) if obj else set()
    return set()


def _expected_backends(fault_id: str) -> list[dict]:
    spec = load_fault_spec(fault_id)
    return [
        {"name": b, "version": CFG.chaos_mesh_version if b == "chaos-mesh" else None}
        for b in spec.injection.backends
    ]


# --- 1. every production spec runs the version-4 path (issues #5, #6) ---------------------------


def _seeds(fault_id: str) -> tuple[int, ...]:
    return (0, 1) if len(load_fault_spec(fault_id).injection.variants) > 1 else (0,)


CASES = [(f, s) for f in FAULTS for s in _seeds(f)]


@pytest.mark.parametrize(("fault_id", "seed"), CASES, ids=[f"{f}-{s}" for f, s in CASES])
def test_every_production_spec_writes_reloads_and_revalidates_version_4(
    fault_id, seed, tmp_path
) -> None:
    spec = load_fault_spec(fault_id)
    r = production_runner(tmp_path, fault_id)
    r.run(RunUnit(fault_id, seed, 0))
    (path,) = _paths(tmp_path)
    assert _rejected(tmp_path) == []
    reloaded = load_record(path)  # declared-version dispatch, validated again
    assert type(reloaded) is RunRecordV4 and reloaded.schema_version == SCHEMA_VERSION == 4
    rec = json.loads(path.read_text())
    assert set(rec) == set(RunRecordV4.model_fields)  # exactly version 4's fields
    assert rec["run_id"] == RUN_ID == path.stem and rec["unit"]["fault_id"] == fault_id
    index, variant = spec.variant_for(seed)
    assert rec["fault"]["variant_index"] == index
    assert rec["fault"]["variant_id"] == spec.injection.variant_ids[index]
    assert rec["fault"]["variant"] == {
        "mechanism": spec.injection.action,
        **variant_params(variant),
    }
    assert rec["fault"]["backends"] == _expected_backends(fault_id)
    assert rec["provenance"]["fault_backends"] == rec["fault"]["backends"]
    assert "fault_backend" not in rec["provenance"] and "backend" not in rec["fault"]
    (obs,) = rec["fault_verification"]["observations"]
    assert (obs["attempts"], obs["succeeded"], obs["value"], obs["held"]) == (300, 0, 1.0, True)
    assert rec["fault_verification_window"]["succeeded"] == obs["succeeded"]
    # The attribution passed: the alert exists, and nothing about attribution is recorded.
    assert rec["alert"]["alert_name"] == "WorkloadDegradation"
    assert rec["alert"]["symptom"] == "failed_attempt_rate > 0.2 over 30s"
    assert rec["alert"]["target_service"] == spec.symptoms[0].target_service
    assert not {k for k in _keys(rec) if "attribution" in k}
    assert rec["discarded"] is False and rec["trajectory"] and rec["model_calls"] == []


def test_the_runner_hands_the_injector_its_one_canonical_run_id(tmp_path) -> None:
    inj = FakeInjector()
    r = _runner(tmp_path, injector=inj)
    r.run(RunUnit("bad-deployment-config", 0, 0))
    (rec,) = _records(tmp_path)
    assert inj.run_ids == [rec["run_id"]] == [r.current_run_id]


@pytest.mark.parametrize("fault_id", CHAOS_FAULTS)
def test_a_chaos_object_is_named_from_the_canonical_run_id_alone(fault_id, tmp_path) -> None:
    r = production_runner(tmp_path, fault_id)
    seed = 0
    r.run(RunUnit(fault_id, seed, 0))
    (created,) = [o for o in r.cluster_fake.sent if o["kind"] in ("NetworkChaos", "PodChaos")]
    name = created["metadata"]["name"]
    assert name == CHAOS_NAME == chaos_object_name(RUN_ID)
    spec = load_fault_spec(fault_id)
    for token in (fault_id, *spec.injection.variant_ids, spec.injection.action, "chaos-mesh"):
        assert token not in name
    other = production_runner(tmp_path / "other", fault_id)
    other._new_run_id = lambda: OTHER_RUN_ID
    other.run(RunUnit(fault_id, seed, 0))
    (created2,) = [o for o in other.cluster_fake.sent if o["kind"] == created["kind"]]
    assert created2["metadata"]["name"] == chaos_object_name(OTHER_RUN_ID) != name


# --- 2. the writer's 0034 §3.4 cross-check, before anything is written --------------------------


class LyingInjector:
    """The real injector, whose result is then edited: what the writer must refuse."""

    def __init__(self, real, edit) -> None:
        self.real, self.edit = real, edit

    def inject(self, fault_id, fault_seed, *, run_id=None):
        return self.edit(self.real.inject(fault_id, fault_seed, run_id=run_id))

    def __getattr__(self, name):
        return getattr(self.real, name)


def _lying(tmp_path, fault_id, edit):
    real = injector(
        ProductionCluster(),
        workload=DetectionWorkload(),
        image_preflight=lambda: PASS,
        loaded_images=lambda: frozenset(),
    )
    return production_runner(tmp_path, fault_id, injector_=LyingInjector(real, edit))


BDC = load_fault_spec("bad-deployment-config")
CONTRADICTIONS = {
    # bad-deployment-config, seed 0 selects variant 3 (0033 §18).
    "wrong variant_id": (
        "bad-deployment-config",
        lambda f: dataclasses.replace(f, variant_id=BDC.injection.variant_ids[0]),
        "variant_id 'payment-url-host-typo' is not spec variant 3's",
    ),
    "index valid but not the seed's": (
        "bad-deployment-config",
        lambda f: dataclasses.replace(
            f,
            variant_index=0,
            variant=BDC.injection.variants[0],
            variant_id=BDC.injection.variant_ids[0],
        ),
        r"variant_index 0 is not variant_for\(seed 0\) = 3",
    ),
    "index out of range": (
        "bad-deployment-config",
        lambda f: dataclasses.replace(f, variant_index=4),
        "variant_index 4 is outside the spec's 4 variant",
    ),
    "wrong parameters": (
        "bad-deployment-config",
        lambda f: dataclasses.replace(f, variant=Variant("INVENTORY_URL", "http://x:8080")),
        "is not spec variant 3's",
    ),
    "a bool for an int": (
        "replica-count-zero",
        lambda f: dataclasses.replace(f, variant=ReplicasVariant(False)),
        "is not spec variant 0's",
    ),
    "another mechanism's shape": (
        "pod-failure",
        lambda f: dataclasses.replace(f, variant=ReplicasVariant(120)),
        "mechanism set_deployment_replicas is not the spec's pod_failure",
    ),
    "another seed": (
        "bad-deployment-config",
        lambda f: dataclasses.replace(f, fault_seed=7),
        "the injection used seed 7, not the unit's 0",
    ),
    "another fault": (
        "replica-count-zero",
        lambda f: dataclasses.replace(f, spec=load_fault_spec("memory-limit-low")),
        "the injected spec is 'memory-limit-low', not the unit's fault 'replica-count-zero'",
    ),
    "a compound reported with one backend": (
        "db-pool-exhaustion",
        lambda f: dataclasses.replace(f, backend=f.backends[0], backends=f.backends[:1]),
        r"backends \['chaos-mesh'\] ran, but set_configmap_key_with_postgres_delay runs on",
    ),
    "an injection given another run's id": (
        "replica-count-zero",
        lambda f: dataclasses.replace(f, run_id=OTHER_RUN_ID),
        f"the injection was given run id '{OTHER_RUN_ID}', not this run's",
    ),
    "an injection given no run id": (
        "bad-deployment-config",
        lambda f: dataclasses.replace(f, run_id=None),
        "the injection was given run id None",
    ),
    "a Chaos object named from another id": (
        "pod-failure",
        lambda f: dataclasses.replace(
            f, chaos=dataclasses.replace(f.chaos, name=chaos_object_name(OTHER_RUN_ID))
        ),
        "is not named from this run's id",
    ),
}


@pytest.mark.parametrize(
    ("fault_id", "edit", "match"), CONTRADICTIONS.values(), ids=CONTRADICTIONS.keys()
)
def test_a_contradicting_injection_is_refused_at_inject_before_the_agent(
    fault_id, edit, match, tmp_path
) -> None:
    """Decision 0038 §1: the 0034 §3.4 check runs as soon as the injection returns, so a
    contradicting result never reaches the agent or the provider. The run is a pre-agent
    injection_failed discard, and no fault is recorded as injected."""
    r = _lying(tmp_path, fault_id, edit)
    with pytest.raises(InjectionProvenanceMismatch, match="contradicts its spec and seed") as exc:
        r.run(RunUnit(fault_id, 0, 0))
    assert exc.match(match)
    assert r.agent.contexts == [] and r.alerts.calls == []
    (rec,) = _records(tmp_path)
    assert rec["discard_reason"]["stage"] == "inject"
    assert rec["discard_reason"]["cause"] == "injection_failed"
    assert rec["fault"] is None and rec["provenance"]["fault_backends"] is None
    assert rec["fault_verification"] is None and rec["model_calls"] == []


@pytest.mark.parametrize(
    ("fault_id", "edit", "match"), CONTRADICTIONS.values(), ids=CONTRADICTIONS.keys()
)
def test_the_writer_still_refuses_a_contradicting_injection_before_writing(
    fault_id, edit, match, tmp_path
) -> None:
    """The writer's own check is the last line (0034 §3.4 rule 2): with the runner's check
    bypassed, the record is still refused before anything is written."""
    r = _lying(tmp_path, fault_id, edit)
    r._require_consistent_injection = lambda fault, unit, run_id: None
    with pytest.raises(RecordValidationError, match="contradicts its spec and seed") as exc:
        r.run(RunUnit(fault_id, 0, 0))
    assert exc.match(match)
    assert _paths(tmp_path) == [] and _rejected(tmp_path) == []  # nothing written at all


def test_the_record_takes_the_variant_from_the_injection_never_from_the_spec(tmp_path) -> None:
    """The record is the injection result, serialized: an injected variant the spec doesn't
    declare is refused, never replaced by the spec's (nothing repairs it)."""
    edited = dataclasses.replace(PodFailureVariant(120), duration_s=60)
    r = _lying(tmp_path, "pod-failure", lambda f: dataclasses.replace(f, variant=edited))
    with pytest.raises(InjectionProvenanceMismatch, match="'duration_s': 60"):
        r.run(RunUnit("pod-failure", 0, 0))
    r2 = _lying(tmp_path / "w", "pod-failure", lambda f: dataclasses.replace(f, variant=edited))
    r2._require_consistent_injection = lambda fault, unit, run_id: None
    with pytest.raises(RecordValidationError, match="'duration_s': 60"):
        r2.run(RunUnit("pod-failure", 0, 0))


def test_a_null_chaos_mesh_version_never_reaches_a_record(tmp_path) -> None:
    def null_version(f):
        backends = (FaultBackendRef("chaos-mesh", None), f.backends[1])
        return dataclasses.replace(f, backends=backends)

    r = _lying(tmp_path, "db-pool-exhaustion", null_version)
    with pytest.raises(RecordValidationError, match="chaos-mesh backend carries its installed"):
        r.run(RunUnit("db-pool-exhaustion", 0, 0))
    assert _paths(tmp_path) == []


def test_a_kubernetes_api_version_is_null(tmp_path) -> None:
    def versioned(f):
        return dataclasses.replace(
            f, backend=FaultBackendRef("kubernetes-api", "v1.37"), backends=()
        )

    r = _lying(tmp_path, "replica-count-zero", versioned)
    with pytest.raises(RecordValidationError, match="kubernetes-api backend's version is null"):
        r.run(RunUnit("replica-count-zero", 0, 0))


def test_db_pool_records_exactly_its_two_completed_backends_sorted_by_name(tmp_path) -> None:
    r = production_runner(tmp_path, "db-pool-exhaustion")
    r.run(RunUnit("db-pool-exhaustion", 0, 0))
    (rec,) = _records(tmp_path)
    expected = [
        {"name": "chaos-mesh", "version": "2.8.8"},
        {"name": "kubernetes-api", "version": None},
    ]
    assert rec["fault"]["backends"] == expected == rec["provenance"]["fault_backends"]
    assert CFG.chaos_mesh_version == "2.8.8"  # the one source: config/cluster.yaml
    # Executed in the order NetworkChaos, ConfigMap, restart; recorded sorted by name.
    assert [op[1] for op in r.cluster_fake.writes()] == ["NetworkChaos", "ConfigMap", "Deployment"]


def test_an_unsorted_or_duplicated_backend_list_is_no_injection_result() -> None:
    k8s, chaos = FaultBackendRef("kubernetes-api", None), FaultBackendRef("chaos-mesh", "2.8.8")
    base = FakeInjector().inject("db-pool-exhaustion", 0, run_id=RUN_ID)
    for backends in ((k8s, chaos), (chaos, chaos)):
        with pytest.raises(ValueError, match="distinct and sorted"):
            dataclasses.replace(base, backends=backends)
    with pytest.raises(ValueError, match="names the id of the variant"):
        dataclasses.replace(base, variant_id=None)


def test_provenance_backends_must_equal_the_fault_backends(tmp_path) -> None:
    production_runner(tmp_path, "db-pool-exhaustion").run(RunUnit("db-pool-exhaustion", 0, 0))
    (rec,) = _records(tmp_path)
    for other in (rec["fault"]["backends"][:1], rec["fault"]["backends"][::-1]):
        bad = copy.deepcopy(rec)
        bad["provenance"]["fault_backends"] = other
        with pytest.raises(RecordValidationError, match="fault_backends"):
            validate_record_json(json.dumps(bad))


# --- 3. failed injections record no injected fault (issues #6, #8) ------------------------------


def test_a_failed_injection_records_no_fault_and_no_backend(tmp_path) -> None:
    cluster = ProductionCluster()
    cluster.fail[("replace", "Deployment", "inventory")] = CommandError("PUT refused")
    r = production_runner(tmp_path, "replica-count-zero", cluster=cluster)
    with pytest.raises(CommandError):
        r.run(RunUnit("replica-count-zero", 0, 0))
    (rec,) = _records(tmp_path)
    assert rec["discard_reason"]["stage"] == "inject" and rec["fault"] is None
    assert rec["provenance"]["fault_backends"] is None and rec["alert"] is None


def test_a_db_pool_restart_that_landed_then_timed_out_is_compensated_and_never_injected(
    tmp_path,
) -> None:
    """Issue #8 at the run level: the injection fails, its compensation restores the pool and
    restarts orders again, no InjectedFault (and so no backend) is recorded, and the next run's
    pre-run reset still runs on the same runner."""
    cluster = ProductionCluster()
    cluster.fail_after[("replace", "Deployment", "orders")] = CommandError("restart timed out")
    r = production_runner(tmp_path, "db-pool-exhaustion", cluster=cluster)
    with pytest.raises(CommandError, match="restart timed out"):
        r.run(RunUnit("db-pool-exhaustion", 0, 0))
    (rec,) = _records(tmp_path)
    assert rec["discard_reason"]["stage"] == "inject" and rec["fault"] is None
    assert rec["provenance"]["fault_backends"] is None
    assert [op[1] for op in cluster.writes()] == [
        "NetworkChaos",
        "ConfigMap",
        "Deployment",  # stored, then the client errored
        "ConfigMap",  # "10" restored
        "Deployment",  # the compensation restart
        "NetworkChaos",  # deleted last
    ]
    assert cluster.chaos == {}
    assert cluster.obj("ConfigMap", "db-pool-config")["data"]["max_pool_size"] == "10"
    # The worker isn't stuck: the next run starts with its pre-run reset, and injects again.
    r._new_run_id = lambda: SECOND_RUN_ID
    r._monotonic = RunClock()  # the fabricated windows' close times are per run
    r.run(RunUnit("db-pool-exhaustion", 0, 0))
    assert r.environment.calls.count("reset_environment") >= 3
    second = json.loads((tmp_path / "runs" / f"{SECOND_RUN_ID}.json").read_text())
    assert second["discarded"] is False and len(second["fault"]["backends"]) == 2


# --- 4. attribution inside stage alert (0033 §6.3; 0034 §6) -------------------------------------


def test_attribution_runs_after_the_settled_snapshot_and_before_build_alert(tmp_path) -> None:
    order: list[str] = []
    r = production_runner(tmp_path, "network-latency")
    real_evidence = r.injector.injection_evidence
    real_settled = r.environment.capture_settled_snapshot

    def evidence(fault):
        order.append("attribution evidence")
        return real_evidence(fault)

    def settled():
        order.append("settled post-fault snapshot")
        return real_settled()

    def alert(verification):
        order.append("build_alert")
        return r.alerts.real.build_alert(verification)

    r.injector.injection_evidence = evidence
    r.environment.capture_settled_snapshot = settled
    r.alerts.build_alert = alert
    r.run(RunUnit("network-latency", 0, 0))
    assert order == ["settled post-fault snapshot", "attribution evidence", "build_alert"]
    # A4's evidence was read back from the cluster: the run's NetworkChaos and the pod owners.
    assert ("get", "networkchaos.chaos-mesh.org", CHAOS_NAME) in r.cluster_fake.ops


def _attribution_failure(tmp_path, fault_id, *, post=None, cluster=None):
    r = production_runner(tmp_path, fault_id, cluster=cluster)
    if post is not None:
        r.environment.postfault = post
    with pytest.raises(AttributionUnverified) as exc:
        r.run(RunUnit(fault_id, 0, 0))
    (rec,) = _records(tmp_path)
    return r, rec, exc.value


def _assert_attribution_discard(r, rec) -> None:
    """0034 §6: the exact pre-agent attribution_unverified shape."""
    assert rec["schema_version"] == 4 and rec["discarded"] is True
    assert rec["discard_reason"]["stage"] == "alert"
    assert rec["discard_reason"]["cause"] == "attribution_unverified"
    assert rec["discard_reason"]["phase"] == "pre_agent"
    assert rec["fault"] is not None
    assert rec["fault_verification"]["present"] is True and rec["fault_verified"] is True
    assert rec["fault_verification_window"] is not None
    assert rec["postfault_snapshot_hash"] is not None
    assert rec["postfault_settledness"] is not None
    assert rec["alert"] is None and rec["trajectory"] is None and rec["model_calls"] == []
    assert rec["reset_verified"] is None and rec["proposal"] is None
    assert rec["feature_vector"] is None and rec["gate"] is None and rec["execution"] is None
    assert rec["action_attempted"] is False and rec["totals"]["agent_seconds"] is None
    assert not {k for k in _keys(rec) if "attribution" in k and k != "cause"}
    assert r.agent.contexts == [] and r.alerts.calls == []  # no alert built, no agent
    assert type(validate_record_json(json.dumps(rec))) is RunRecordV4


def test_a2_failing_is_the_pre_agent_attribution_discard(tmp_path) -> None:
    pre = fault_snapshots()[0]
    r, rec, exc = _attribution_failure(tmp_path, "bad-deployment-config", post=pre)
    _assert_attribution_discard(r, rec)
    error = rec["discard_reason"]["error"]
    assert error.startswith("AttributionUnverified: attribution A2 for target orders unverified")
    assert "the pre-fault and post-fault snapshots don't differ" in error


def test_a1_failing_names_the_condition_and_the_observed_count(tmp_path) -> None:
    pre = fault_snapshots()[0]  # payment-svc still has its 2 ready endpoints
    r, rec, _ = _attribution_failure(tmp_path, "pod-failure", post=pre)
    _assert_attribution_discard(r, rec)
    assert "attribution A1 for target payment unverified" in rec["discard_reason"]["error"]
    assert "A1: payment still has 2 ready endpoint(s)" in rec["discard_reason"]["error"]
    # The Chaos object the run created stays for the next pre-run reset's sweep (0015).
    assert r.cluster_fake.chaos


def test_the_path_condition_failing_names_its_counts(tmp_path) -> None:
    post = _set(
        post_fault_snapshot("bad-deployment-config"),
        ("Service", "inventory-svc"),
        ready_endpoint_count=0,
    )
    r, rec, _ = _attribution_failure(tmp_path, "bad-deployment-config", post=post)
    _assert_attribution_discard(r, rec)
    assert (
        "P: deeper manageable service(s) ['inventory'] have no ready endpoint"
        in (rec["discard_reason"]["error"])
    )
    assert "'inventory': 0, 'payment': 2" in rec["discard_reason"]["error"]


def test_a4_reads_the_injected_pods_from_the_chaos_object(tmp_path) -> None:
    cluster = ProductionCluster(_injected("testbed/postgres-0", "testbed/orders-6d9f-abcde"))
    r, rec, _ = _attribution_failure(tmp_path, "network-latency", cluster=cluster)
    _assert_attribution_discard(r, rec)
    assert "applied to ['orders', 'postgres'], not ['postgres']" in rec["discard_reason"]["error"]


def test_a4_without_chaos_mesh_records_is_unverified(tmp_path) -> None:
    r, rec, _ = _attribution_failure(tmp_path, "network-latency", cluster=ProductionCluster({}))
    _assert_attribution_discard(r, rec)
    assert "no network-delay evidence" in rec["discard_reason"]["error"]


def test_the_attribution_error_is_bounded(tmp_path) -> None:
    long_id = "testbed/" + "p" * 5000
    cluster = ProductionCluster(_injected("testbed/postgres-0", long_id))
    r, rec, exc = _attribution_failure(tmp_path, "network-latency", cluster=cluster)
    _assert_attribution_discard(r, rec)
    assert len(str(exc)) > MAX_DISCARD_ERROR >= len(rec["discard_reason"]["error"])


# --- 5. the injected-fault evidence for A4 (evaluator-side, pure) -------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (_injected("testbed/postgres-0"), frozenset({"postgres"})),
        (_injected(), frozenset()),
        (_injected("testbed/postgres-0", "testbed/orders-6d9f-abcde"), {"postgres", "orders"}),
        (_injected("other/postgres-0"), frozenset({"foreign:other/postgres-0"})),
        (_injected("testbed/ghost-0"), frozenset({"unknown:Pod/ghost-0"})),
        (
            {"experiment": {"containerRecords": [{"id": "testbed/postgres-0", "phase": "x"}]}},
            frozenset(),
        ),
        ({}, None),
        ({"experiment": {"containerRecords": "testbed/postgres-0"}}, None),
        ({"experiment": {"containerRecords": [{"id": 7, "phase": "Injected"}]}}, None),
    ],
)
def test_network_delay_evidence_is_the_owners_of_the_injected_pods(status, expected) -> None:
    out = network_delay_evidence({"status": status}, PODS, REPLICASETS, TOPOLOGY, "testbed")
    assert isinstance(out, InjectionEvidence)
    assert out.network_delay_applied_to == (None if expected is None else frozenset(expected))


def test_only_a_network_chaos_gives_network_delay_evidence() -> None:
    inj = injector(FakeCluster())
    fault = FakeInjector().inject("bad-deployment-config", 0, run_id=RUN_ID)
    assert inj.injection_evidence(fault) == InjectionEvidence()


def test_only_an_a4_fault_reads_injected_fault_evidence_from_the_cluster(tmp_path) -> None:
    """Decision 0038 §2: db-pool-exhaustion also creates a NetworkChaos, but its A2 reads no
    injected-fault evidence, so no Chaos object, pod or ReplicaSet is read at stage alert."""
    r = production_runner(tmp_path, "db-pool-exhaustion")
    r.run(RunUnit("db-pool-exhaustion", 0, 0))
    reads = [op for op in r.cluster_fake.ops if op[0] in ("list", "get")]
    assert not [op for op in reads if op[0] == "list" or op[1].endswith(".chaos-mesh.org")]
    r = production_runner(tmp_path / "nl", "network-latency")
    r.run(RunUnit("network-latency", 0, 0))
    assert ("list", "pods") in r.cluster_fake.ops


# --- 6. the information wall on the production path (0034 §4.5) ---------------------------------


@pytest.mark.parametrize("fault_id", FAULTS)
def test_no_evaluator_provenance_reaches_the_alert_or_the_runtime_context(fault_id, tmp_path):
    r = production_runner(tmp_path, fault_id)
    r.run(RunUnit(fault_id, 0, 0))
    (context,) = r.agent.contexts
    (rec,) = _records(tmp_path)
    spec = load_fault_spec(fault_id)
    alert = context.alert
    shown = [repr(context.alert), *map(str, alert.to_dict().values())]
    assert set(alert.to_dict()) == {
        "alert_name",
        "namespace",
        "target_service",
        "symptom",
        "fired_at",
    }
    assert {f.name for f in dataclasses.fields(context)} == {"alert", "topology", "now"}
    forbidden = {
        fault_id,
        rec["fault"]["variant_id"],
        spec.injection.action,
        *(b["name"] for b in rec["fault"]["backends"]),
        CHAOS_NAME,
        CHAOS_NAME_PREFIX,
        f"attribution {spec.attribution}",
        "ready=",
        "ready_endpoint_count",
    }
    if spec.affected_service != spec.symptoms[0].target_service:
        forbidden.add(spec.affected_service)
    if spec.injection.target.name not in (None, spec.symptoms[0].target_service):
        forbidden.add(spec.injection.target.name)
    for text in shown:
        for token in forbidden:
            assert token not in text, (token, text)


# --- 7. 0034 §7 rows, on records the production writer wrote -------------------------------------


def _set_path(rec: dict, path: tuple, value) -> dict:
    out = copy.deepcopy(rec)
    node = out
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return out


@pytest.fixture
def attribution_record(tmp_path) -> dict:
    pre = fault_snapshots()[0]
    _, rec, _ = _attribution_failure(tmp_path, "bad-deployment-config", post=pre)
    return rec


@pytest.fixture
def completed_record(tmp_path) -> dict:
    production_runner(tmp_path / "c", "bad-deployment-config").run(
        RunUnit("bad-deployment-config", 0, 0)
    )
    (rec,) = _records(tmp_path / "c")
    return rec


def test_section_7_attribution_unverified_outside_stage_alert_is_refused(attribution_record):
    for stage in ("fault_present", "postfault_snapshot", "runtime_context"):
        bad = _set_path(attribution_record, ("discard_reason", "stage"), stage)
        with pytest.raises(RecordValidationError):
            validate_record_json(json.dumps(bad))


def test_section_7_attribution_unverified_with_an_alert_is_refused(
    attribution_record, completed_record
):
    bad = _set_path(attribution_record, ("alert",), completed_record["alert"])
    with pytest.raises(RecordValidationError):
        validate_record_json(json.dumps(bad))


def test_section_7_attribution_unverified_needs_a_held_verification(attribution_record):
    bad = _set_path(attribution_record, ("fault_verification",), None)
    with pytest.raises(RecordValidationError):
        validate_record_json(json.dumps(bad))
    bad = _set_path(attribution_record, ("fault_verification_window",), None)
    with pytest.raises(RecordValidationError):
        validate_record_json(json.dumps(bad))


def test_section_7_an_attributed_run_needs_its_alert(completed_record):
    bad = _set_path(completed_record, ("alert",), None)
    with pytest.raises(RecordValidationError):
        validate_record_json(json.dumps(bad))


def test_section_7_silent_non_injection_and_unmeasurable_rows(tmp_path, completed_record):
    from safeops.faults.injector import FaultVerificationFailed

    silent_runner = _runner(tmp_path / "s", injector=FakeInjector(present=False))
    with pytest.raises(Exception, match="silent non-injection"):
        silent_runner.run(RunUnit("bad-deployment-config", 0, 0))
    (silent,) = _records(tmp_path / "s")
    assert silent["discard_reason"]["cause"] == "silent_non_injection"
    assert silent["fault_verification"]["present"] is False and silent["alert"] is None
    validate_record_json(json.dumps(silent))
    window = completed_record["fault_verification_window"]
    for bad in (
        _set_path(silent, ("fault_verification_window",), window),
        _set_path(silent, ("fault_verification",), None),
        _set_path(silent, ("discard_reason", "cause"), "attribution_unverified"),
    ):
        with pytest.raises(RecordValidationError):
            validate_record_json(json.dumps(bad))

    class Unmeasurable(FakeInjector):
        def verify_fault_present(self, fault, timeout_s=None):
            raise FaultVerificationFailed("generator lost")

    unmeasured = _runner(tmp_path / "u", injector=Unmeasurable())
    with pytest.raises(FaultVerificationFailed):
        unmeasured.run(RunUnit("bad-deployment-config", 0, 0))
    (rec,) = _records(tmp_path / "u")
    assert rec["discard_reason"]["cause"] == "detection_unmeasurable"
    assert rec["fault_verification"] is None and rec["fault_verification_window"] is None
    validate_record_json(json.dumps(rec))
    bad = _set_path(rec, ("fault_verification",), completed_record["fault_verification"])
    with pytest.raises(RecordValidationError):
        validate_record_json(json.dumps(bad))


# --- 8. write, reload, revalidate (0034 §9) ------------------------------------------------------


def test_the_writer_reloads_what_it_persisted_and_refuses_a_difference(
    tmp_path, monkeypatch
) -> None:
    seen = []
    real = records_module.load_record

    def reload(path):
        seen.append(Path(path))
        loaded = real(path)
        return loaded.model_copy(update={"phase": "B"})  # what the disk would have to differ by

    monkeypatch.setattr(records_module, "load_record", reload)
    r = production_runner(tmp_path, "bad-deployment-config")
    with pytest.raises(RecordWriteError, match="reloads as a different record"):
        r.run(RunUnit("bad-deployment-config", 0, 0))
    (read_back,) = seen  # the persisted file was read back...
    assert read_back.parent == tmp_path / "runs"
    assert _paths(tmp_path) == []  # ...and never left in the dataset (decision 0038 §4)
    assert _rejected(tmp_path) == [tmp_path / "runs" / "rejected" / read_back.name]


def test_the_persisted_record_round_trips_identically(tmp_path) -> None:
    r = production_runner(tmp_path, "network-latency")
    r.run(RunUnit("network-latency", 0, 0))
    (path,) = _paths(tmp_path)
    first, second = load_record(path), validate_record_json(path.read_text())
    assert first == second and type(first) is RunRecordV4
    assert first.fault.variant.mechanism == "postgres_network_delay"
    assert [b.name for b in first.provenance.fault_backends] == ["chaos-mesh"]
    assert first.alert is not None and first.trajectory and first.model_calls == []


# --- 9. historical versions stay independent of faults/ (issue #5; 0034 §8) ---------------------


@pytest.mark.parametrize(
    ("version", "model"), [(1, RunRecordV1), (2, RunRecordV2), (3, RunRecordV3)]
)
def test_historical_validators_never_read_the_production_faults(
    version, model, monkeypatch, tmp_path
) -> None:
    import safeops.faults.spec as spec_module

    monkeypatch.setattr(spec_module, "FAULTS_DIR", tmp_path / "no-faults-here")
    for path in sorted((HISTORICAL / f"records_v{version}").glob("*.json")):
        assert type(validate_record_json(path.read_text())) is model, path


def test_the_v4_writer_and_the_v3_reader_are_separate() -> None:
    """A version-4 record never validates as version 3, and a stored version-3 record keeps
    its historical symptom: no reinterpretation either way (0034 §1)."""
    rec = json.loads((HISTORICAL / "records_v3" / "completed.json").read_text())
    assert rec["schema_version"] == 3
    assert rec["alert"]["alert_name"] == "HighErrorRate"
    assert type(validate_record_json(json.dumps(rec))) is RunRecordV3
    relabelled = {**rec, "schema_version": 4}
    with pytest.raises(RecordValidationError):
        validate_record_json(json.dumps(relabelled))


def test_a_runner_built_by_build_runner_has_no_historical_redirect() -> None:
    from safeops.experiment.runner import build_runner
    from safeops.faults.spec import FAULTS_DIR, REPO_ROOT

    built = build_runner()
    assert FAULTS_DIR == REPO_ROOT / "faults"
    assert built.records.faults_dir == built.injector._faults_dir == FAULTS_DIR
    assert not (Path(__file__).resolve().parent / "fixtures" / "faults_v3").exists()


def test_injected_fault_backends_are_what_the_backend_reported(tmp_path, monkeypatch) -> None:
    """The injection result holds the backends the backend that ran reported, never the spec's
    declaration: a backend reporting another set yields exactly that set, which the runner's
    check then refuses before the agent (0034 §3.3, §3.4)."""
    from safeops.faults import backends as backends_module

    reported = (FaultBackendRef("chaos-mesh", "2.8.8"),)
    real_apply = backends_module.DeploymentReplicas.apply

    def apply(self, spec, variant):
        return dataclasses.replace(real_apply(self, spec, variant), backends=reported)

    monkeypatch.setattr(backends_module.DeploymentReplicas, "apply", apply)
    inj = injector(ProductionCluster(), workload=DetectionWorkload())
    fault = inj.inject("replica-count-zero", 0, run_id=RUN_ID)
    assert fault.backends == reported  # not the spec's ("kubernetes-api",)
    fresh = injector(ProductionCluster(), workload=DetectionWorkload())  # the desired state again
    r = production_runner(tmp_path, "replica-count-zero", injector_=fresh)
    with pytest.raises(InjectionProvenanceMismatch, match=r"backends \['chaos-mesh'\] ran"):
        r.run(RunUnit("replica-count-zero", 0, 0))
