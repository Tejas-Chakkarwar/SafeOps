"""Offline M11C qualification rig (M11B-4b): the real injector, 0034 §3.4 check, alert
generator, attribution verifier, ActionExecutor envelope, EffectivenessVerifier and HarmChecker
over fabricated cluster, workload and evidence. No provider, no cluster, no docker."""

from __future__ import annotations

import copy
import itertools
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from safeops.domain import RecommendedAction
from safeops.environment.manager import CleanStateResult, SettledSnapshot
from safeops.environment.preflight import ImageCachePreflight
from safeops.environment.workload import SteadyState, WindowMeasurement, load_workload_settings
from safeops.executor.executor import ActionExecutor
from safeops.experiment.qualification import inspect as I
from safeops.experiment.qualification import protocol as P
from safeops.experiment.qualification.harness import QualificationHarness
from safeops.experiment.qualification.invalidation import affected
from safeops.experiment.qualification.state import QualificationStore
from safeops.faults.alerts import AlertGenerator
from safeops.policy import load_action_semantics
from safeops.topology import load_topology
from safeops.verify.effectiveness import EffectivenessVerifier
from safeops.verify.harm import HarmChecker
from tests.m8_executor_fakes import FakeCluster as ExecCluster
from tests.m8_executor_fakes import FakeReader, FakeWriter, RecordingAudit
from tests.m11b3_fakes import injector as make_injector
from tests.m11b3_fakes import live_objects
from tests.test_m11b4a_production_v4 import ProductionCluster, post_fault_snapshot

COMMIT = "a" * 40
INFRA = "sha256:" + "b" * 64
T0 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
PASS = ImageCachePreflight("PASS", ("safeops-control-plane",), (), "absent on every node")
TOPOLOGY = load_topology()
ALL_FAULTS = tuple(f for fam in P.FAMILY_ORDER for f in P.FAMILIES[fam])


class Clock:
    """One shared fake time: windows advance it; nothing sleeps."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class WallClock:
    def __init__(self) -> None:
        self.n = itertools.count()

    def __call__(self) -> datetime:
        return T0 + timedelta(seconds=next(self.n))


def _window(
    wid: str, size: int, succeeded: int, *, five_xx: int | None = None
) -> WindowMeasurement:
    failed = size - succeeded
    summary = {
        "state": "complete",
        "size": size,
        "scheduled": size,
        "succeeded": succeeded,
        "failed": failed,
        "server_error_responses": failed if five_xx is None else five_xx,
        "success_rate": succeeded / size,
        "p95_latency_ms": 12.5 if succeeded else None,
        "deadline_s": 1.0,
    }
    return WindowMeasurement(wid, "complete", size, size, summary)


class QualWorkload:
    """The one generator: a passing baseline, held detection windows, and recovery windows
    that recover (``recovers``) or stay broken. Each window advances the shared clock by the
    configured window time, so a 120 s budget fits three windows."""

    def __init__(self, clock: Clock, *, recovers: bool = True, baseline: int | None = None):
        self.settings = load_workload_settings()
        self.clock = clock
        self.recovers = recovers
        self.baseline = baseline
        self.calls: list[str] = []
        self.n = itertools.count()

    def start_workload(self) -> None:
        self.calls.append("start")

    def stop_workload(self) -> None:
        self.calls.append("stop")

    def verify_steady_state(self) -> SteadyState:
        self.calls.append("steady")
        n = self.settings.window_attempts
        ok = n if self.baseline is None else self.baseline
        return SteadyState(f"s{next(self.n)}", "complete", n, n, ok, 297, ok / n, 10.0)

    def measure_window(self, attempts: int) -> WindowMeasurement:
        self.calls.append("detect")
        return _window(f"d{next(self.n)}", attempts, 0)

    def measure_recovery_window(self) -> WindowMeasurement:
        self.calls.append("recover")
        self.clock.t += self.settings.closes_after_s(self.settings.window_attempts)
        n = self.settings.window_attempts
        return _window(f"r{next(self.n)}", n, n if self.recovers else 0)


class QualEnvironment:
    """Reset restores the live objects and sweeps chaos; verify is clean; snapshots are the
    fault's desired-state / settled post-fault pair (0033 §6.4)."""

    def __init__(self, fault_id: str, cluster: ProductionCluster) -> None:
        from tests.conftest import fault_snapshots

        self.cluster = cluster
        self.prefault = fault_snapshots()[0]
        self.postfault = post_fault_snapshot(fault_id)
        self.calls: list[str] = []
        self.pre_clean = True
        self.post_clean = True
        self.settled = True
        self.reset_raises: Exception | None = None
        self.residue: dict[str, list[str]] = {"node": [], "pod": []}

    def reset_environment(self) -> None:
        # A reset after the fault was live is the post-run one (its verify is post_clean).
        self.post_phase = "settled" in self.calls[self._last_reset() :]
        self.calls.append("reset")
        if self.reset_raises is not None:
            raise self.reset_raises
        self.cluster.store = live_objects()
        self.cluster.chaos.clear()

    def verify_clean_state(self) -> CleanStateResult:
        self.calls.append("verify")
        clean = self.post_clean if getattr(self, "post_phase", False) else self.pre_clean
        return CleanStateResult(clean, () if clean else ("Deployment/orders: drift",))

    def _last_reset(self) -> int:
        return max((i for i, c in enumerate(self.calls) if c == "reset"), default=0)

    def capture_snapshot(self):
        injected = "settled" in self.calls[self._last_reset() :]
        self.calls.append("snapshot")
        return self.postfault if injected else self.prefault

    def capture_settled_snapshot(self) -> SettledSnapshot:
        self.calls.append("settled")
        changes = () if self.settled else ("Deployment/payment: still changing",)
        return SettledSnapshot(
            self.postfault, self.settled, 3 if self.settled else 12, 10.0, changes
        )

    def wait_stabilization_window(self) -> bool:
        self.calls.append("stabilize")
        return True

    # the residue checks EnvironmentResidue reads
    def _chaos_objects(self):
        return [(f"{k.lower()}.chaos-mesh.org", k, n) for (k, n) in self.cluster.chaos]

    def _nodes(self):
        env = self

        class Nodes:
            def residue(self):
                return list(env.residue["node"])

        return Nodes()

    def _pod_image_residue(self):
        return list(self.residue["pod"])


def _deployment(name: str, uid: str, replicas: int = 2) -> dict:
    return {
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": "testbed", "uid": uid},
        "spec": {"replicas": replicas, "template": _template(name, f"{name}:2")},
    }


def _template(name: str, image: str) -> dict:
    return {
        "metadata": {"labels": {"app": name}},
        "spec": {
            "containers": [
                {
                    "name": name,
                    "image": image,
                    "resources": {
                        "requests": {"cpu": "100m", "memory": "256Mi"},
                        "limits": {"cpu": "500m", "memory": "512Mi"},
                    },
                }
            ]
        },
    }


def _rs(owner: str, uid: str, revision: str) -> dict:
    return {
        "kind": "ReplicaSet",
        "metadata": {
            "name": f"{owner}-rs{revision}",
            "namespace": "testbed",
            "annotations": {"deployment.kubernetes.io/revision": revision},
            "ownerReferences": [
                {"kind": "Deployment", "name": owner, "uid": uid, "controller": True}
            ],
        },
        "spec": {"template": _template(owner, f"{owner}:{revision}")},
    }


def executor_objects() -> dict:
    objs: dict = {}
    for name in ("orders", "inventory", "payment", "gateway"):
        uid = f"uid-{name}"
        objs[("Deployment", name)] = _deployment(name, uid)
        for rev in ("1", "2"):
            objs[("ReplicaSet", f"{name}-rs{rev}")] = _rs(name, uid, rev)
    objs[("Service", "payment-svc")] = {
        "kind": "Service",
        "metadata": {"name": "payment-svc", "namespace": "testbed"},
        "spec": {"selector": {"app": "paymnet"}, "ports": [{"port": 8080}]},
    }
    objs[("ConfigMap", "db-pool-config")] = {
        "kind": "ConfigMap",
        "metadata": {"name": "db-pool-config", "namespace": "testbed"},
        "data": {"max_pool_size": "1"},
    }
    return objs


class SpyExecutor(ActionExecutor):
    """The production ActionExecutor, recording each action it was asked to apply."""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.applied: list[RecommendedAction] = []

    def apply(self, action):
        self.applied.append(action)
        return super().apply(action)


def make_executor(script=()) -> SpyExecutor:
    cluster = ExecCluster(executor_objects())
    audit = RecordingAudit(run_id=None)
    return SpyExecutor(
        semantics=load_action_semantics(),
        topology=TOPOLOGY,
        namespace="testbed",
        reader=FakeReader(cluster),
        writer=FakeWriter(cluster, script),
        audit=audit,
        clock=lambda: T0,
        sleep=lambda s: None,
    )


def passing_evidence(monkeypatch, *, overrides: dict | None = None) -> dict:
    """The inspections, fabricated: every read completes and finds nothing it shouldn't."""
    calls: dict[str, list] = {k: [] for k in ("leak", "pulling", "wall", "distinct", "pvc")}
    overrides = overrides or {}

    def leak(ctx, ns, ids):
        calls["leak"].append(ids)
        return overrides.get("leak") or {"identifiers": ids, "found": [], "complete": True}

    def pulling(ctx, ns, nb, ref):
        calls["pulling"].append(ref)
        return overrides.get(("pulling", ref)) or {
            "reference": ref,
            "events_read": 3,
            "pulling_event_count": 0,
            "pulling_events": [],
            "complete": True,
        }

    def wall(ctx, k, ns, ids):
        calls["wall"].append(ids)
        return overrides.get("wall") or {
            "tools": list(I.GATE_TOOLS),
            "identifiers": ids,
            "found": [],
            "complete": True,
        }

    def gateway(ctx):
        calls["distinct"].append("gateway")
        return {
            "gateway_timeout_lines": overrides.get("gateway_timeouts", 40),
            "gateway_complete": False,
        }

    pvc_values = iter(overrides.get("pvc") or [])

    def pvc(k, ns):
        calls["pvc"].append(ns)
        return next(pvc_values, {"name": "data-postgres-0", "uid": "uid-pvc-1", "phase": "Bound"})

    monkeypatch.setattr(I, "event_leak_check", leak)
    monkeypatch.setattr(I, "pulling_check", pulling)
    monkeypatch.setattr(I, "information_wall_gate", wall)
    monkeypatch.setattr(I, "gateway_evidence", gateway)
    # The §12 orders collector (decision 0041): the Rig's FakeCollector reads this script.
    import tests.m11b4b_fakes as fakes

    monkeypatch.setattr(fakes, "COLLECTOR_SCRIPT", overrides.get("distinct"))
    monkeypatch.setattr(I, "pvc_identity", pvc)
    return calls


COLLECTOR_SCRIPT = None  # passing_evidence's "distinct" override: (fault_id, ready) -> dict


def _stamp(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


class FakeCollector:
    """The §12 orders collector over synthetic records (decision 0041), its evidence assembled
    by the real continuity.dependency_evidence. Defaults: an upstream seed's orders log shows
    pool-exhausted lines, a network seed's shows tracebacks only. A script may set "endpoints",
    "pre"/"post" failure counts, "tracebacks", "incomplete" (the follower missed a record) and
    "unfollowed" (the instance never had a follower)."""

    def __init__(self, not_before: datetime, calls: list) -> None:
        self.not_before = not_before
        self.calls = calls
        self.workload_started_at = None
        self.start_error: Exception | None = None

    def start(self) -> None:
        self.calls.append(("start", self.not_before))
        if self.start_error is not None:
            raise self.start_error

    def mark_workload_started(self, at: datetime) -> None:
        self.workload_started_at = at
        self.calls.append(("workload", at))

    def finalize(
        self,
        *,
        fault_id,
        decision_read_time,
        injected_at,
        fired_at,
        postgres_ready_endpoints,
        gateway_timeout_lines,
        gateway_complete,
    ):
        from safeops.experiment.qualification import continuity as C

        self.calls.append(("finalize", decision_read_time))
        script = (COLLECTOR_SCRIPT or (lambda f, r: {}))(fault_id, postgres_ready_endpoints)
        upstream = fault_id == P.UPSTREAM
        pre = script.get("pre", 3 if upstream else 0)
        post = script.get("post", 0)
        lines = []
        onset = injected_at + (fired_at - injected_at) / 2
        for i in range(pre):
            lines.append(
                (
                    onset + timedelta(microseconds=i),
                    json.dumps({"level": "error", "msg": "database connection pool exhausted"}),
                )
            )
        for i in range(post):
            lines.append(
                (
                    fired_at + timedelta(microseconds=i),
                    json.dumps({"level": "error", "msg": "database error"}),
                )
            )
        for i in range(script.get("tracebacks", 0 if upstream else 46)):
            lines.append(
                (onset + timedelta(microseconds=500 + i), "Traceback (most recent call last):")
            )
        lines.sort()
        data = b"".join(f"{_stamp(t)} {x}\n".encode() for t, x in lines)
        records, _m, _t = C.parse_records(data)
        captured = records[:-1] if script.get("incomplete") and records else records
        topo = [
            C.PodState(
                pod="orders-a",
                uid="uid-orders-a",
                container="orders",
                container_id="containerd://a",
                restart_count=0,
                previous_container_id=None,
            )
        ]
        run = C.InstanceRun(
            pod="orders-a",
            uid="uid-orders-a",
            container="orders",
            instance="current",
            container_id="containerd://a",
            transition="none",
            since_time="since",
            reads=[] if script.get("unfollowed") else [captured],
            follower_bytes=len(data),
            audit=C.AuditRead(records, len(data), False, None, False),
        )
        return C.dependency_evidence(
            fault_id=fault_id,
            runs=[run],
            not_before=self.not_before,
            collector_started_at=self.not_before,
            workload_started_at=self.workload_started_at,
            injected_at=injected_at,
            fired_at=fired_at,
            decision_read_time=decision_read_time,
            finalized_at=decision_read_time,
            since_time="since",
            drain_bound_s=30.0,
            drain_result="not_needed",
            initial_topology=topo,
            final_topology=topo,
            reattachments=0,
            postgres_ready_endpoints=script.get("endpoints", postgres_ready_endpoints),
            gateway_timeout_lines=gateway_timeout_lines,
            gateway_complete=gateway_complete,
        )

    def close(self) -> None:
        self.calls.append(("close",))


class Rig:
    """A QualificationHarness for one fault's environment (families mix faults only through
    ``environment_for``)."""

    def __init__(
        self,
        tmp_path: Path,
        fault_id: str = "bad-deployment-config",
        *,
        recovers: dict[str, bool] | None = None,
        source=(COMMIT, True),
        infra: str | None = INFRA,
        rbac: list[str] | None = None,
        bad_image=PASS,
        executor_script=(),
        image_preflight=lambda: PASS,
        loaded_images=lambda: frozenset(),
    ) -> None:
        self.clock = Clock()
        self.cluster = ProductionCluster()
        self.recovers = {
            **{f: True for f in ALL_FAULTS},
            "network-latency": False,
            "upstream-dependency-failure": False,
            **(recovers or {}),
        }
        self.workload = QualWorkload(self.clock, recovers=self.recovers[fault_id])
        self.environment = QualEnvironment(fault_id, self.cluster)
        self.injector = make_injector(
            self.cluster,
            workload=self.workload,
            image_preflight=image_preflight,
            loaded_images=loaded_images,
        )
        # One host clock, as in production: the injector's injected_at and observed_at (the
        # alert's fired_at) and the harness's lifecycle times come from the same clock.
        self.wall_clock = WallClock()
        self.injector._wall_clock = self.wall_clock
        self.executor = make_executor(executor_script)
        self.store = QualificationStore(tmp_path / "m11c")
        self.source = source
        self.rbac_calls = 0
        self.rbac = rbac or []
        self.ids = itertools.count()
        self.collector_calls: list = []
        self.collectors: list[FakeCollector] = []

        def collector(not_before):
            c = FakeCollector(not_before, self.collector_calls)
            self.collectors.append(c)
            return c

        def rbac_check():
            self.rbac_calls += 1
            return list(self.rbac)

        def new_id():
            return uuid.UUID(int=next(self.ids) + 1, version=4)

        self.harness = QualificationHarness(
            store=self.store,
            environment=self.environment,
            workload=self.workload,
            injector=self.injector,
            alerts=AlertGenerator(namespace="testbed"),
            executor=self.executor,
            effectiveness=EffectivenessVerifier(workload=self.workload, clock=self.clock),
            harm=HarmChecker(),
            topology=TOPOLOGY,
            reader_context=lambda not_before: ("ctx", not_before),
            runtime_kubectl=self.cluster,
            residue=I.EnvironmentResidue(self.environment),
            namespace="testbed",
            pause_image="registry.k8s.io/pause:3.10",
            source=lambda: self.source,
            rbac_check=rbac_check,
            bad_image_preflight=lambda: bad_image,
            infrastructure_id=lambda: infra,
            invalidation=lambda old: affected([]),
            wall_clock=self.wall_clock,
            new_id=new_id,
            dependency_collector=collector,
        )

    def use_fault(self, fault_id: str) -> None:
        """Switch the fabricated cluster state to another fault (a family's next member)."""
        self.environment.postfault = post_fault_snapshot(fault_id)
        self.workload.recovers = self.recovers[fault_id]


class FamilyHarness(QualificationHarness):
    """A harness whose fabricated environment follows the fault each seed runs."""

    rig: Rig

    def run_seed(self, family, fault_id, seed, family_run_id, **kw):
        self.rig.use_fault(fault_id)
        return super().run_seed(family, fault_id, seed, family_run_id, **kw)


def family_rig(tmp_path: Path, **kw) -> Rig:
    rig = Rig(tmp_path, **kw)
    rig.harness.__class__ = FamilyHarness
    rig.harness.rig = rig
    return rig


def copy_bundle_json(path: Path) -> dict:
    import json

    return copy.deepcopy(json.loads(path.read_text()))
