"""Milestone 8 closure: every run-provenanced topology consumer uses the one bound topology
(decision 0025, Milestone 8 topology-closure amendment).

`load_topology()` is documented as "The topology alone. Its consumers that also record
topology_hash must use load_topology_condition instead, so both come from one read." Three
consumers in a run bypassed that contract: EnvironmentManager's lazy topology (snapshot
projection), its desired-state check (desired_snapshot read the file again), and the
injector's fault-spec validation (load_fault_spec's topology=None fallback). build_runner now
hands condition.topology to all three.

The A -> B regression here is deliberately not the helper-based one in test_m8_integration.py
(`test_a_reused_runner_keeps_one_condition_across_a_file_change`, a depends_on change that
protects feature blast_radius and record provenance through `_runner(...)`). This one calls
the real build_runner, and changes only gateway.replicas' hard_range and safe_range: a
change the desired projection can't see (Deployment projection takes no topology, and owner
and approved_keys are untouched), so the desired-state staleness guard can't catch it, while
the executor envelope (hard_range) and the harm checker (safe_range) both can.

Offline scope: a production-built runner holds real kubectl-backed environment operations,
so r.run(), capture_snapshot(), reset and verify are never called here. Those execute live
(make cluster-test). Nothing below depends on .safeops/ (images.json present or not), on the
uid, or on cluster history: the configuration check is stopped by a test-local exception
raised from _check_images_loaded, after the real desired_snapshot and the real stale-state
diff have run.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

import safeops.topology
from safeops.context import Alert
from safeops.enums import ExecutionStatus
from safeops.environment import desired as desired_module
from safeops.environment import snapshot
from safeops.environment.manager import ConfigurationError, EnvironmentManager
from safeops.experiment import runner as runner_module
from safeops.faults import spec as spec_module
from safeops.faults.injector import FaultInjector
from safeops.faults.spec import load_fault_spec
from safeops.policy import sha256_of
from safeops.topology import TOPOLOGY_PATH, Range, load_topology_condition
from safeops.verify.harm import HarmChecker, HarmRule
from tests.m8_executor_fakes import Rig
from tests.m8_executor_fakes import scale as scale_action
from tests.m8_fixtures import context
from tests.test_m5_records import UNIT

FAULT = "bad-deployment-config"  # the committed fault spec

# Topology B: only gateway.replicas' two ranges change, safe still inside hard.
GATEWAY_A = (
    "  gateway:\n    kind: Deployment\n    owner: gateway\n"
    "    replicas:   {hard_range: [0, 20],    safe_range: [2, 6]}\n"
)
GATEWAY_B = (
    "  gateway:\n    kind: Deployment\n    owner: gateway\n"
    "    replicas:   {hard_range: [0, 12],    safe_range: [1, 4]}\n"
)
HARD_WITNESS = 15  # inside A's hard [0, 20], outside B's hard [0, 12]
SAFE_WITNESS = 5  # inside A's safe [2, 6], outside B's safe [1, 4]

# Topology C: a projection-changing edit (the Deployment's owner feeds the projected owners
# of the Service selecting it), made before a new run is built.
OWNER_A = "  gateway:\n    kind: Deployment\n    owner: gateway\n"
OWNER_C = "  gateway:\n    kind: Deployment\n    owner: orders\n"

STALE = "config/desired_state.yaml is stale; run make desired-state"


class _Captured(Exception):
    """Raised only from the patched _check_images_loaded: the configuration check got past
    the real desired_snapshot and the real stale-state diff."""


def _faithful_copy(tmp_path: Path, name: str = "topology.yaml") -> Path:
    path = tmp_path / name
    shutil.copy(TOPOLOGY_PATH, path)
    assert path.read_bytes() == TOPOLOGY_PATH.read_bytes()
    return path


def _variant(a_text: str, old: str, new: str) -> str:
    assert a_text.count(old) == 1
    return a_text.replace(old, new)


def _count_loads(monkeypatch) -> list[None]:
    """Every call of safeops.topology.load_topology, the one fallback all three consumers
    import function-locally. build_runner binds through load_topology_condition, so this
    counts fallback reloads only."""
    calls: list[None] = []
    real = safeops.topology.load_topology

    def counting(path=None):
        calls.append(None)
        return real(path)

    monkeypatch.setattr(safeops.topology, "load_topology", counting)
    return calls


def _count_reads(monkeypatch, path: Path) -> list[Path]:
    reads: list[Path] = []
    real = Path.read_bytes
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (reads.append(self) if self == path else None) or real(self),
    )
    return reads


def _gateway_replicas(snap: snapshot.Snapshot, replicas: int) -> snapshot.Snapshot:
    resources = dict(snap.resources)
    resources[("Deployment", "gateway")] = {
        **resources[("Deployment", "gateway")],
        "replicas": replicas,
    }
    return snapshot.Snapshot(resources, snap.projection_version)


def _replica_violations(checker: HarmChecker, ctx, postfault, postaction) -> list:
    result = checker.check(None, ctx, postfault, postaction)
    return [v for v in result.violations if v.rule is HarmRule.REPLICAS_SAFE_RANGE]


def _alert() -> Alert:
    when = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    return Alert("HighErrorRate", "testbed", "orders", "http_5xx_rate > 0.2 over 30s", when)


# --- the projection-neutral A -> B regression, through the real build_runner -----------------


@pytest.mark.historical_v3_run_path  # the V3 writer path (until M11B-4)
def test_a_built_run_keeps_its_bound_topology_everywhere_after_a_range_only_change(
    tmp_path, monkeypatch
) -> None:
    # A: a faithful copy of the real topology; its bytes and hash captured before B exists.
    topology = _faithful_copy(tmp_path)
    a_bytes = topology.read_bytes()
    a_sha256 = sha256_of(a_bytes)
    assert a_sha256.startswith("sha256:") and len(a_sha256) == len("sha256:") + 64
    b_bytes = _variant(a_bytes.decode(), GATEWAY_A, GATEWAY_B).encode()

    # Both are valid topologies; only gateway.replicas' ranges differ.
    a_file, b_file = tmp_path / "a" / "topology.yaml", tmp_path / "b" / "topology.yaml"
    for path, raw in ((a_file, a_bytes), (b_file, b_bytes)):
        path.parent.mkdir()
        path.write_bytes(raw)
    a_topo = load_topology_condition(a_file).topology
    b_topo = load_topology_condition(b_file).topology
    a_rep = a_topo.resource("Deployment", "gateway").bounds["replicas"]
    b_rep = b_topo.resource("Deployment", "gateway").bounds["replicas"]
    assert (a_rep.hard, a_rep.safe) == (Range(0, 20), Range(2, 6))
    assert (b_rep.hard, b_rep.safe) == (Range(0, 12), Range(1, 4))
    assert b_rep.hard.lo <= b_rep.safe.lo and b_rep.safe.hi <= b_rep.hard.hi
    assert a_topo.depends_on == b_topo.depends_on and a_topo.stateful == b_topo.stateful
    for name, a_spec in a_topo.resources.items():
        b_spec = b_topo.resources[name]
        assert (a_spec.kind, a_spec.owner) == (b_spec.kind, b_spec.owner)
        assert a_spec.approved_keys == b_spec.approved_keys
        if name != "gateway":
            assert a_spec == b_spec

    # Projection-neutral: the desired-state guard can't tell A from B.
    desired_a = desired_module.desired_snapshot(topology=a_topo)
    desired_b = desired_module.desired_snapshot(topology=b_topo)
    assert snapshot.diff(desired_a, desired_b) == []
    assert snapshot.diff(desired_module.load_desired_state(), desired_a) == []  # A is faithful

    # Semantically different, witness 1: the executor's hard envelope (hard_range).
    assert Rig(topology=a_topo).apply(scale_action(HARD_WITNESS, name="gateway")).status is (
        ExecutionStatus.APPLIED
    )
    assert Rig(topology=b_topo).apply(scale_action(HARD_WITNESS, name="gateway")).status is (
        ExecutionStatus.REFUSED_BY_ENVELOPE
    )
    # Witness 2: the harm checker's REPLICAS_SAFE_RANGE (safe_range), 2 -> 5 replicas.
    postfault = _gateway_replicas(desired_a, 2)
    postaction = _gateway_replicas(desired_a, SAFE_WITNESS)
    harm = HarmChecker()
    assert _replica_violations(harm, context(topology=a_topo), postfault, postaction) == []
    assert len(_replica_violations(harm, context(topology=b_topo), postfault, postaction)) == 1

    # The production path reads the tmp copy; it holds exactly A when the runner is built.
    monkeypatch.setattr(safeops.topology, "TOPOLOGY_PATH", topology)
    loads = _count_loads(monkeypatch)
    reads = _count_reads(monkeypatch, topology)
    assert topology.read_bytes() == a_bytes and sha256_of(topology.read_bytes()) == a_sha256
    reads.clear()

    r = runner_module.build_runner()
    condition = r.records.read_path.condition
    assert condition.sha256 == a_sha256  # the real build_runner bound A
    assert len(reads) == 1  # one read: hashed and parsed from the same bytes

    # Only now does the source become B; the runner is not rebuilt.
    topology.write_bytes(b_bytes)
    assert sha256_of(topology.read_bytes()) == sha256_of(b_bytes) != a_sha256
    reads.clear()

    # The environment: snapshot projection's and the configuration check's topology.
    assert r.environment.topology is condition.topology
    captured: dict = {}
    real_desired_snapshot = desired_module.desired_snapshot

    def recording_desired_snapshot(*args, topology=None, **kwargs):
        captured["topology"] = topology
        return real_desired_snapshot(*args, topology=topology, **kwargs)

    def stop_before_machine_state():
        raise _Captured()

    monkeypatch.setattr(desired_module, "desired_snapshot", recording_desired_snapshot)
    r.environment._check_images_loaded = stop_before_machine_state
    with pytest.raises(_Captured):  # past the real desired_snapshot and the real stale diff
        r.environment._configuration()
    assert captured["topology"] is condition.topology

    # The injector: production fault-spec validation.
    assert r.injector._topology is condition.topology
    validated: list = []
    real_parse = spec_module.parse_fault_spec

    def recording_parse(raw, fault_id, topology):
        validated.append(topology)
        return real_parse(raw, fault_id, topology)

    monkeypatch.setattr(spec_module, "parse_fault_spec", recording_parse)
    assert r.injector.load(FAULT).id == FAULT
    assert len(validated) == 1 and validated[0] is condition.topology

    # The harm checker, on the runner's own runtime context: still A's safe_range.
    ctx = r._runtime_context(_alert())
    assert ctx.topology is condition.topology
    assert _replica_violations(r.harm, ctx, postfault, postaction) == []

    # The executor: still A's hard_range (the pure planner; the real transports stay idle).
    assert r.executor.topology is condition.topology
    gateway = r.executor.topology.resource("Deployment", "gateway")
    planned = r.executor._plan_scale(scale_action(HARD_WITNESS, name="gateway"), gateway)
    assert isinstance(planned, tuple) and len(planned) == 1  # permitted under A, not refused

    # The record's provenance: the hash of A's bytes, from the bound condition.
    provenance = r.records.provenance
    provenance._run = lambda args, **k: subprocess.CompletedProcess(args, 1, "", "")
    provenance._kubectl = None
    monkeypatch.setattr(provenance, "_kubernetes_version", lambda: None)
    recorded = r.records.capture_provenance(UNIT)["topology_hash"]
    assert recorded == condition.sha256 == a_sha256
    assert r.records.read_path.condition.topology is r._topology is condition.topology

    # No consumer reached the fallback loader, or the file, after the run was built.
    assert loads == []
    assert reads == []


def test_the_snapshot_projection_call_site_uses_the_managers_topology(
    tmp_path, monkeypatch
) -> None:
    """capture_snapshot() hands snapshot.build the manager's own topology object, the one
    build_runner injects. Driven offline with an empty fake cluster; the real acquisition
    runs live."""

    class EmptyCluster:
        def get_json(self, *args):
            return {"items": []}

    bound = load_topology_condition(_faithful_copy(tmp_path)).topology
    loads = _count_loads(monkeypatch)
    seen: list = []
    real_build = snapshot.build

    def recording_build(objects, slices, pods, replicasets, topology):
        seen.append(topology)
        return real_build(objects, slices, pods, replicasets, topology)

    monkeypatch.setattr(snapshot, "build", recording_build)
    manager = EnvironmentManager(kubectl=EmptyCluster(), topology=bound)
    assert manager.topology is bound
    assert manager.capture_snapshot() == snapshot.Snapshot({})
    assert len(seen) == 1 and seen[0] is bound
    assert loads == []


def test_desired_snapshot_projects_under_the_topology_it_is_given(tmp_path, monkeypatch) -> None:
    """An explicit topology wins over the file: C (another owner) projects differently from
    the A the file holds."""
    a_file = _faithful_copy(tmp_path)
    c_file = tmp_path / "c.yaml"
    c_file.write_text(_variant(a_file.read_text(), OWNER_A, OWNER_C))
    monkeypatch.setattr(safeops.topology, "TOPOLOGY_PATH", a_file)
    c_topo = load_topology_condition(c_file).topology
    loads = _count_loads(monkeypatch)
    from_file = desired_module.desired_snapshot()
    assert len(loads) == 1  # the standalone fallback reads the current file
    explicit = desired_module.desired_snapshot(topology=c_topo)
    assert len(loads) == 1  # the explicit topology is never replaced by a read
    assert snapshot.diff(from_file, explicit) != []
    assert snapshot.diff(from_file, desired_module.load_desired_state()) == []


# --- the deployed-shape staleness guard stays: projection-changing drift before a run -------


def test_a_projection_changing_topology_before_a_new_run_is_refused_as_stale(
    tmp_path, monkeypatch
) -> None:
    topology = _faithful_copy(tmp_path)
    c_bytes = _variant(topology.read_text(), OWNER_A, OWNER_C).encode()
    topology.write_bytes(c_bytes)  # before the new run is built
    c_topo = load_topology_condition(topology).topology
    assert snapshot.diff(
        desired_module.load_desired_state(), desired_module.desired_snapshot(topology=c_topo)
    )  # C changes the projected desired state; the committed file still describes A

    monkeypatch.setattr(safeops.topology, "TOPOLOGY_PATH", topology)
    r = runner_module.build_runner()
    condition = r.records.read_path.condition
    assert condition.sha256 == sha256_of(c_bytes) and r.environment.topology is condition.topology

    def stop_before_machine_state():
        raise _Captured()

    r.environment._check_images_loaded = stop_before_machine_state
    with pytest.raises(ConfigurationError, match=STALE):  # never _Captured: stale comes first
        r.environment._configuration()


# --- standalone fallbacks stay, outside any run's provenance --------------------------------


def test_standalone_consumers_keep_their_current_file_fallback(tmp_path, monkeypatch) -> None:
    topology = _faithful_copy(tmp_path)
    monkeypatch.setattr(safeops.topology, "TOPOLOGY_PATH", topology)
    loads = _count_loads(monkeypatch)
    manager = EnvironmentManager()
    assert manager.topology.services == load_topology_condition(topology).topology.services
    assert len(loads) == 1  # lazily, once
    assert manager.topology is manager.topology and len(loads) == 1
    assert load_fault_spec(FAULT).id == FAULT and len(loads) == 2
    assert FaultInjector().load(FAULT).id == FAULT and len(loads) == 3
