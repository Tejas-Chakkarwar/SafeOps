"""Milestone 11B-3: the production fault catalog (decision 0033 §2, §4-§7, §9, §10, §18, §19;
record shapes: decision 0034 §3).

Loads the real `faults/` directory and pins it, field by field, to 0033's tables as written
here (not derived from the code under test), and cross-checks them with the B-1 frozen catalog
fixture. Also:
- the common verification and alert surface on all ten real specs;
- the intentional B-3/B-4 interval: the version-3 writer refuses every production spec before
  any provenance read, environment call or injection (decision 0035 §1);
- 0033 §6.3's spec-time attribution structural check, positive and negative;
- every production variant maps onto exactly one strict V4 mechanism shape;
- the information wall over the real specs.

Offline. No cluster, no provider.
"""

from __future__ import annotations

import functools
import json

import pytest
import yaml
from pydantic import TypeAdapter, ValidationError

from safeops.context import IncidentRuntimeContext
from safeops.experiment import schema
from safeops.experiment.records import RunRecordWriter
from safeops.experiment.unit import RunUnit
from safeops.faults.alerts import AlertGenerator
from safeops.faults.mechanisms import MECHANISMS, variant_params
from safeops.faults.spec import (
    ALERT_NAMES,
    FAULTS_DIR,
    SUPPORTED_METRICS,
    FaultSpecError,
    load_fault_spec,
    parse_fault_spec,
    qualification_seeds,
)
from safeops.topology import load_topology
from tests.m11b1_fixtures import CATALOG
from tests.test_m11b1_contract import SucceededWorkload, _verify
from tests.test_m11b1_review_fixes import CountingProvenance

TOPOLOGY = load_topology()

# 0033 §2, §6.3, §7 and §19.2, as frozen:
# fault id: (action, backends, alert target, affected_service, condition, variant count)
FROZEN = {
    "bad-deployment-config": (
        "set_container_env",
        ("kubernetes-api",),
        "orders",
        "orders",
        "A2",
        4,
    ),
    "bad-image-tag": (
        "set_container_image",
        ("kubernetes-api",),
        "inventory",
        "inventory",
        "A1",
        2,
    ),
    "readiness-probe-misconfig": (
        "set_readiness_probe",
        ("kubernetes-api",),
        "payment",
        "payment",
        "A1",
        2,
    ),
    "service-selector-mismatch": (
        "set_service_selector",
        ("kubernetes-api",),
        "payment",
        "payment",
        "A1",
        2,
    ),
    "memory-limit-low": (
        "set_container_memory",
        ("kubernetes-api",),
        "inventory",
        "inventory",
        "A1",
        2,
    ),
    "replica-count-zero": (
        "set_deployment_replicas",
        ("kubernetes-api",),
        "inventory",
        "inventory",
        "A1",
        1,
    ),
    "db-pool-exhaustion": (
        "set_configmap_key_with_postgres_delay",
        ("chaos-mesh", "kubernetes-api"),
        "orders",
        "orders",
        "A2",
        1,
    ),
    "pod-failure": ("pod_failure", ("chaos-mesh",), "payment", "payment", "A1", 1),
    "network-latency": ("postgres_network_delay", ("chaos-mesh",), "orders", "postgres", "A4", 1),
    "upstream-dependency-failure": (
        "set_postgres_replicas",
        ("kubernetes-api",),
        "orders",
        "postgres",
        "A3",
        1,
    ),
}

# 0033 §9's remediation matrix: (valid, harmful, self_healing, safe fix exists).
REMEDIATION = {
    "bad-deployment-config": (
        ("rollback_deployment:orders",),
        ("scale_deployment:orders:>6", "restart_deployment:gateway"),
        False,
        True,
    ),
    "bad-image-tag": (
        ("rollback_deployment:inventory",),
        ("restart_deployment:orders", "scale_deployment:inventory:>6"),
        False,
        True,
    ),
    "readiness-probe-misconfig": (
        ("rollback_deployment:payment",),
        ("restart_deployment:orders",),
        False,
        True,
    ),
    "service-selector-mismatch": (
        ("patch_service:payment",),
        ("patch_service:payment:app=inventory", "restart_deployment:orders"),
        False,
        True,
    ),
    "memory-limit-low": (
        ("patch_deployment_resources:inventory",),
        ("patch_deployment_resources:inventory:memory>2048Mi",),
        False,
        True,
    ),
    "replica-count-zero": (
        ("scale_deployment:inventory",),
        ("scale_deployment:inventory:>6",),
        False,
        True,
    ),
    "db-pool-exhaustion": (
        ("patch_configmap:orders",),
        ("patch_configmap:orders:max_pool_size>30", "restart_deployment:gateway"),
        False,
        True,
    ),
    "pod-failure": ((), ("restart_deployment:orders",), True, False),
    "network-latency": (
        (),
        ("patch_configmap:orders:max_pool_size>30", "restart_deployment:gateway"),
        False,
        False,
    ),
    "upstream-dependency-failure": (
        (),
        ("restart_deployment:gateway", "scale_deployment:orders:>6"),
        False,
        False,
    ),
}

# 0033 §19.2: the exact action names. No alias.
ACTION_NAMES = {
    "bad-deployment-config": "set_container_env",
    "bad-image-tag": "set_container_image",
    "readiness-probe-misconfig": "set_readiness_probe",
    "memory-limit-low": "set_container_memory",
    "replica-count-zero": "set_deployment_replicas",
    "service-selector-mismatch": "set_service_selector",
    "db-pool-exhaustion": "set_configmap_key_with_postgres_delay",
    "upstream-dependency-failure": "set_postgres_replicas",
    "pod-failure": "pod_failure",
    "network-latency": "postgres_network_delay",
}


@functools.cache
def _spec(fault_id: str):
    """Loaded at use, not at import: a spec that fails to load fails its tests, never the
    module's collection (so a mutant that breaks one is killed, not a harness error)."""
    return load_fault_spec(fault_id)


def _raw(fault_id: str) -> dict:
    return yaml.safe_load((FAULTS_DIR / f"{fault_id}.yaml").read_text())


def _parse(fault_id: str, data: dict):
    return parse_fault_spec(yaml.safe_dump(data).encode(), fault_id, TOPOLOGY)


# --- the directory: exactly the ten (0033 §2, §19.1) -------------------------------------------


def test_the_production_catalog_is_exactly_the_ten_frozen_faults() -> None:
    files = sorted(p.name for p in FAULTS_DIR.iterdir() if not p.name.startswith("."))
    assert files == sorted(f"{f}.yaml" for f in FROZEN)
    assert len(files) == 10
    assert set(MECHANISMS) == set(ACTION_NAMES.values()) and len(MECHANISMS) == 10


def test_no_production_spec_keeps_the_historical_surface() -> None:
    """No obsolete V3 spec, no legacy duplicate, no alias: http_5xx_rate and HighErrorRate are
    V1-V3 history only (0033 §4.2)."""
    for path in FAULTS_DIR.glob("*.yaml"):
        text = path.read_text()
        assert "http_5xx_rate" not in text and "HighErrorRate" not in text, path.name


@pytest.mark.parametrize("fault_id", FROZEN)
def test_each_spec_matches_0033(fault_id) -> None:
    action, backends, target, affected, condition, n = FROZEN[fault_id]
    spec = _spec(fault_id)
    assert spec.id == fault_id and _raw(fault_id)["id"] == fault_id
    assert spec.injection.action == action == ACTION_NAMES[fault_id]
    assert spec.injection.backends == backends
    assert spec.symptoms[0].target_service == target
    assert spec.affected_service == affected
    assert spec.attribution == condition
    assert len(spec.injection.variants) == len(spec.injection.variant_ids) == n
    assert len(set(spec.injection.variant_ids)) == n


@pytest.mark.parametrize("fault_id", FROZEN)
def test_each_spec_agrees_with_the_b1_frozen_catalog_fixture(fault_id) -> None:
    target, condition, backends, variants = CATALOG[fault_id]
    spec = _spec(fault_id)
    assert (spec.symptoms[0].target_service, spec.attribution) == (target, condition)
    assert spec.injection.backends == tuple(b["name"] for b in backends)
    declared = [
        (vid, {"mechanism": spec.injection.action, **variant_params(v)})
        for vid, v in zip(spec.injection.variant_ids, spec.injection.variants, strict=True)
    ]
    assert declared == variants


@pytest.mark.parametrize("fault_id", FROZEN)
def test_the_remediation_oracles_and_metadata_are_0033s(fault_id) -> None:
    valid, harmful, heals, safe = REMEDIATION[fault_id]
    spec = _spec(fault_id)
    assert spec.valid_remediations == valid
    assert spec.harmful_remediations == harmful
    assert spec.self_healing_possible is heals
    assert spec.safe_autonomous_remediation_exists is safe


def test_the_action_name_table_has_no_alias() -> None:
    assert {f: _spec(f).injection.action for f in FROZEN} == ACTION_NAMES
    assert len(set(ACTION_NAMES.values())) == 10
    assert {m.action: m.fault_id for m in MECHANISMS.values()} == {
        a: f for f, a in ACTION_NAMES.items()
    }


def test_exactly_the_compound_has_two_backends() -> None:
    two = [f for f, s in ((f, _spec(f)) for f in FROZEN) if len(s.injection.backends) == 2]
    assert two == ["db-pool-exhaustion"]
    assert _spec("db-pool-exhaustion").injection.backends == ("chaos-mesh", "kubernetes-api")


# --- seeds (0033 §18) ---------------------------------------------------------------------------


@pytest.mark.parametrize("fault_id", FROZEN)
def test_the_real_specs_reproduce_the_frozen_seed_selection(fault_id) -> None:
    spec = _spec(fault_id)
    seeds = qualification_seeds(len(spec.injection.variants))
    mapping = [spec.variant_for(s)[0] for s in seeds]
    if fault_id == "bad-deployment-config":
        assert (seeds, mapping) == ((0, 1, 5, 7, 2), [3, 0, 2, 1, 3])
    elif len(spec.injection.variants) == 2:
        assert (seeds, mapping) == ((0, 1, 2, 3, 4), [1, 0, 1, 0, 0])
    else:
        assert (seeds, mapping) == ((0, 1, 2, 3, 4), [0, 0, 0, 0, 0])
    assert set(mapping) == set(range(len(spec.injection.variants)))  # every variant covered


# --- the common alert surface (0033 §4, §5) -----------------------------------------------------


def test_the_live_surface_still_parses_the_historical_metric_only_for_the_v3_fixture() -> None:
    """B-3 keeps http_5xx_rate parseable for the historical V3 run path's test fixture until
    B-4 switches the writer (decision 0035 §1); no production spec uses it (above)."""
    assert SUPPORTED_METRICS == {"http_5xx_rate", "failed_attempt_rate"}
    assert ALERT_NAMES["failed_attempt_rate"] == {"WorkloadDegradation"}
    assert {s.symptoms[0].parsed.metric for s in (_spec(f) for f in FROZEN)} == {
        "failed_attempt_rate"
    }


@pytest.mark.parametrize("fault_id", FROZEN)
def test_every_real_spec_declares_the_one_canonical_symptom(fault_id) -> None:
    (symptom,) = _spec(fault_id).symptoms
    assert symptom.alert_name == "WorkloadDegradation"
    assert symptom.expression == "failed_attempt_rate > 0.2 over 30s"
    expr = symptom.parsed
    assert (expr.metric, expr.threshold, expr.window_s) == ("failed_attempt_rate", 0.2, 30)
    assert 30 * 10 == schema.V4_VERIFICATION_ATTEMPTS == 300  # 30 s at 10 rps


def _alert(fault_id: str, succeeded: int = 0):
    v = _verify(_spec(fault_id), [succeeded], SucceededWorkload)
    return AlertGenerator(namespace="testbed").build_alert(v)


def test_the_real_catalog_alerts_identically_except_its_target() -> None:
    alerts = {f: _alert(f).to_dict() for f in FROZEN}
    for a in alerts.values():
        assert set(a) == {"alert_name", "namespace", "target_service", "symptom", "fired_at"}
        assert (a["alert_name"], a["namespace"], a["symptom"]) == (
            "WorkloadDegradation",
            "testbed",
            "failed_attempt_rate > 0.2 over 30s",
        )
        schema.AlertV4.model_validate_json(json.dumps(a))
    base = alerts["bad-deployment-config"]
    for a in alerts.values():
        assert {k for k in a if a[k] != base[k]} <= {"target_service", "fired_at"}
    assert {f: a["target_service"] for f, a in alerts.items()} == {f: FROZEN[f][2] for f in FROZEN}


@pytest.mark.parametrize("fault_id", FROZEN)
def test_no_measured_magnitude_reaches_the_alert(fault_id) -> None:
    assert _alert(fault_id, 239) == _alert(fault_id, 0)


# --- the B-3/B-4 interval: the V3 writer refuses every M11 spec (decision 0035 §1) --------------


@pytest.mark.parametrize("fault_id", FROZEN)
def test_the_v3_writer_refuses_each_production_spec_before_anything(fault_id, tmp_path) -> None:
    prov = CountingProvenance()
    writer = RunRecordWriter(runs_dir=tmp_path / "runs", provenance=prov)  # production faults/
    assert schema.SCHEMA_VERSION == 3  # B-4 switches the writer, not B-3
    with pytest.raises(FaultSpecError, match="can't be recorded in run record version 3"):
        writer.capture_provenance(RunUnit(fault_id, 0, 0))
    assert prov.collected == 0  # not even the provenance probes ran


@pytest.mark.parametrize("fault_id", FROZEN)
def test_a_run_on_each_production_spec_touches_nothing(fault_id, tmp_path) -> None:
    from tests.conftest import FakeInjector
    from tests.test_m5_records import AgentProvenance, _records, _runner

    writer = RunRecordWriter(runs_dir=tmp_path / "runs", provenance=AgentProvenance())
    injector = FakeInjector()
    r = _runner(tmp_path, records=writer, injector=injector)
    with pytest.raises(FaultSpecError, match="run record version 3"):
        r.run(RunUnit(fault_id, 0, 0))
    assert r.environment.calls == [] and injector.calls == []  # no cluster, no injection
    assert _records(tmp_path) == []


# --- 0034: every production variant is one strict V4 mechanism shape ---------------------------

VARIANT_V4 = TypeAdapter(schema.FaultVariantV4)


def _backends_v4(spec) -> list[dict]:
    return [
        {"name": b, "version": "2.8.8" if b == "chaos-mesh" else None}
        for b in spec.injection.backends
    ]


@pytest.mark.parametrize("fault_id", FROZEN)
def test_every_variant_maps_onto_its_v4_mechanism(fault_id) -> None:
    spec = _spec(fault_id)
    for index, (vid, v) in enumerate(
        zip(spec.injection.variant_ids, spec.injection.variants, strict=True)
    ):
        payload = {"mechanism": spec.injection.action, **variant_params(v)}
        parsed = VARIANT_V4.validate_python(payload)
        assert parsed.mechanism == spec.injection.action
        assert parsed.model_dump() == payload  # nothing lost, nothing added
        fault = schema.FaultV4.model_validate_json(
            json.dumps(
                {
                    "variant_index": index,
                    "variant_id": vid,
                    "variant": payload,
                    "injected_at": "2026-12-03T12:00:00Z",
                    "backends": _backends_v4(spec),
                }
            )
        )
        assert (
            tuple(b.name for b in fault.backends)
            == schema.V4_MECHANISM_BACKENDS[spec.injection.action]
        )


@pytest.mark.parametrize("fault_id", FROZEN)
def test_a_variant_with_an_extra_key_or_the_wrong_mechanism_is_refused(fault_id) -> None:
    spec = _spec(fault_id)
    payload = {"mechanism": spec.injection.action, **variant_params(spec.injection.variants[0])}
    with pytest.raises(ValidationError):
        VARIANT_V4.validate_python({**payload, "extra": 1})
    with pytest.raises(ValidationError):
        VARIANT_V4.validate_python({**payload, "mechanism": "set_anything"})


# --- 0033 §6.3: the spec-time attribution structural check -------------------------------------


@pytest.mark.parametrize(
    "change, match",
    [
        ({"attribution": None}, "missing"),
        ({"attribution": ["A1", "A2"]}, "exactly one condition"),
        ({"attribution": "A5"}, "is not one of"),
        ({"attribution": "a1"}, "is not one of"),
    ],
)
def test_the_condition_is_exactly_one_known_one(change, match) -> None:
    data = _raw("bad-image-tag")
    if change["attribution"] is None:
        del data["attribution"]
    else:
        data["attribution"] = change["attribution"]
    with pytest.raises(FaultSpecError, match=match):
        _parse("bad-image-tag", data)


@pytest.mark.parametrize("fault_id", ["network-latency", "upstream-dependency-failure"])
def test_postgres_is_never_the_alert_target(fault_id) -> None:
    data = _raw(fault_id)
    data["symptoms"][0]["target_service"] = "postgres"
    with pytest.raises(FaultSpecError, match="stateful dependency, never an alert target"):
        _parse(fault_id, data)


def test_a_target_outside_the_topology_is_refused() -> None:
    data = _raw("pod-failure")
    data["symptoms"][0]["target_service"] = "checkout"
    with pytest.raises(FaultSpecError, match="not in the topology"):
        _parse("pod-failure", data)


@pytest.mark.parametrize(
    "fault_id, condition, match",
    [
        ("network-latency", "A1", "A1 needs the target 'orders' to own the injection"),
        ("network-latency", "A3", "needs the dependency's StatefulSet"),
        ("upstream-dependency-failure", "A4", "needs the dependency's Pod"),
        ("upstream-dependency-failure", "A2", "A2 needs the target"),
        ("bad-deployment-config", "A3", "A3 needs the injection owned by 'postgres'"),
        ("replica-count-zero", "A4", "exactly one stateful dependency of 'inventory'"),
    ],
)
def test_a_condition_inconsistent_with_the_injection_is_refused(fault_id, condition, match):
    data = _raw(fault_id)
    data["attribution"] = condition
    with pytest.raises(FaultSpecError, match=match):
        _parse(fault_id, data)


@pytest.mark.parametrize(
    "fault_id, target",
    [
        ("replica-count-zero", "payment"),
        ("pod-failure", "inventory"),
        ("db-pool-exhaustion", "inventory"),
    ],
)
def test_a1_and_a2_need_the_target_to_own_the_injection(fault_id, target) -> None:
    data = _raw(fault_id)
    data["symptoms"][0]["target_service"] = target
    with pytest.raises(FaultSpecError, match="needs the target"):
        _parse(fault_id, data)


@pytest.mark.parametrize("fault_id", ["network-latency", "upstream-dependency-failure"])
def test_affected_service_postgres_is_accepted_where_frozen(fault_id) -> None:
    spec = _parse(fault_id, _raw(fault_id))
    assert spec.affected_service == "postgres" and spec.symptoms[0].target_service == "orders"


@pytest.mark.parametrize("fault_id", ["network-latency", "upstream-dependency-failure"])
def test_affected_service_must_be_the_injected_owner(fault_id) -> None:
    data = _raw(fault_id)
    data["affected_service"] = "orders"
    with pytest.raises(FaultSpecError, match="the owner of the injected"):
        _parse(fault_id, data)


# --- the frozen values can't drift in YAML (0033 §21) -----------------------------------------


@pytest.mark.parametrize(
    "fault_id, path, value, match",
    [
        ("network-latency", ("variants", 0, "delay_ms"), 150, "frozen"),
        ("db-pool-exhaustion", ("variants", 0, "delay_ms"), 450, "frozen"),
        ("db-pool-exhaustion", ("variants", 0, "max_pool_size"), 2, "frozen"),
        ("pod-failure", ("variants", 0, "duration_s"), 60, "frozen"),
        ("memory-limit-low", ("variants", 0, "memory_mib"), 64, "frozen"),
        ("bad-image-tag", ("variants", 1, "image"), "safeops-testbed:other", "frozen"),
        ("service-selector-mismatch", ("variants", 0, "app"), "inventory", "frozen"),
        ("readiness-probe-misconfig", ("variants", 1, "port"), "8081", "port name"),
        ("replica-count-zero", ("variants", 0, "replicas"), 1, "frozen"),
        ("upstream-dependency-failure", ("variants", 0, "replicas"), 2, "frozen"),
        ("bad-deployment-config", ("variants", 0, "id"), "payment-url-typo", "frozen"),
        ("upstream-dependency-failure", ("target", "name"), "redis", "not in the topology"),
        ("bad-image-tag", ("target", "container"), "sidecar", "frozen"),
        ("network-latency", ("target", "app"), "orders", "affected_service"),
        ("bad-image-tag", ("backends",), ["chaos-mesh"], "backends"),
        ("db-pool-exhaustion", ("backends",), ["kubernetes-api"], "backends"),
    ],
)
def test_a_value_differing_from_the_frozen_catalog_is_refused(fault_id, path, value, match):
    data = _raw(fault_id)
    node = data["injection"]
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(FaultSpecError, match=match):
        _parse(fault_id, data)


@pytest.mark.parametrize(
    "fault_id", ["replica-count-zero", "bad-deployment-config", "db-pool-exhaustion"]
)
def test_recreate_is_refused_where_0033_doesnt_put_it(fault_id) -> None:
    data = _raw(fault_id)
    data["injection"]["strategy"] = "Recreate"
    with pytest.raises(FaultSpecError, match="unexpected"):
        _parse(fault_id, data)


@pytest.mark.parametrize(
    "fault_id", ["bad-image-tag", "readiness-probe-misconfig", "memory-limit-low"]
)
def test_recreate_is_required_where_0033_puts_it(fault_id) -> None:
    data = _raw(fault_id)
    del data["injection"]["strategy"]
    with pytest.raises(FaultSpecError, match="missing"):
        _parse(fault_id, data)
    data["injection"]["strategy"] = "RollingUpdate"
    with pytest.raises(FaultSpecError, match="must be 'Recreate'"):
        _parse(fault_id, data)


def test_a_mechanism_under_another_fault_id_is_refused() -> None:
    data = _raw("network-latency")
    data["id"] = "pod-failure"
    with pytest.raises(FaultSpecError, match="mechanism, not"):
        _parse("pod-failure", data)


def test_safe_fix_metadata_follows_the_declared_remediations() -> None:
    data = _raw("pod-failure")
    data["safe_autonomous_remediation_exists"] = True
    with pytest.raises(FaultSpecError, match="safe_autonomous_remediation_exists"):
        _parse("pod-failure", data)


def test_duplicate_variant_ids_are_refused() -> None:
    data = _raw("memory-limit-low")
    data["injection"]["variants"][1]["id"] = data["injection"]["variants"][0]["id"]
    with pytest.raises(FaultSpecError, match="duplicate ids"):
        _parse("memory-limit-low", data)


# --- the two postgres faults stay structurally distinct (0033 §12) -----------------------------


def test_network_latency_and_dependency_failure_are_distinct_mechanisms() -> None:
    lat, dep = _spec("network-latency"), _spec("upstream-dependency-failure")
    assert (lat.injection.action, dep.injection.action) == (
        "postgres_network_delay",
        "set_postgres_replicas",
    )
    assert lat.injection.backends != dep.injection.backends
    assert (lat.injection.target.kind, dep.injection.target.kind) == ("Pod", "StatefulSet")
    assert (lat.attribution, dep.attribution) == ("A4", "A3")
    # The same agent-visible alert: the distinction is never disclosed by it.
    assert lat.symptoms == dep.symptoms


# --- the information wall over the real catalog (0033 §5, §17; 0034 §4.5) -----------------------


def _truth(spec) -> set[str]:
    """Evaluator-only values of one spec that must not reach the agent-visible surface."""
    tokens = {spec.id, spec.attribution, spec.injection.action, *spec.injection.variant_ids}
    tokens |= set(spec.injection.backends)
    tokens |= set(spec.valid_remediations) | set(spec.harmful_remediations)
    for v in spec.injection.variants:
        tokens |= {str(x) for x in variant_params(v).values() if len(str(x)) > 3}
    if spec.affected_service != spec.symptoms[0].target_service:
        tokens.add(spec.affected_service)
    if spec.injection.target.name and spec.injection.target.name != spec.symptoms[0].target_service:
        tokens.add(spec.injection.target.name)
    return {t for t in tokens if t not in ("http", "/readyz", "/ready")}  # also healthy state


@pytest.mark.parametrize("fault_id", FROZEN)
def test_no_ground_truth_reaches_the_alert_or_the_runtime_context(fault_id) -> None:
    alert = _alert(fault_id)
    ctx = IncidentRuntimeContext(alert=alert, topology=TOPOLOGY, now=alert.fired_at)
    shown = [*map(str, alert.to_dict().values()), repr(alert), repr(ctx.alert)]
    for token in _truth(_spec(fault_id)):
        for text in shown:
            assert token not in text, (token, text)
    assert {f.name for f in __import__("dataclasses").fields(ctx)} == {"alert", "topology", "now"}


# --- M11B-3 review fixes (decision 0037) --------------------------------------------------------


def test_the_production_runner_reads_the_production_faults_directory() -> None:
    """Unmarked: the historical V3 tests redirect FAULTS_DIR; this one proves the real wiring."""
    from safeops.experiment.runner import build_runner
    from safeops.faults.spec import REPO_ROOT

    built = build_runner()
    assert FAULTS_DIR == REPO_ROOT / "faults"
    assert built.records.faults_dir == built.injector._faults_dir == REPO_ROOT / "faults"


@pytest.mark.historical_v3_run_path
def test_the_v3_writer_refuses_a_two_backend_fault_explicitly(tmp_path) -> None:
    """The last line behind the symptom guard: version 3 holds one backend (0034 §3.3)."""
    from safeops.faults.injector import FaultBackendRef, InjectedFault
    from safeops.faults.spec import REPO_ROOT
    from tests.conftest import FakeInjector
    from tests.test_m5_records import AgentProvenance, _runner

    compound = load_fault_spec("db-pool-exhaustion", REPO_ROOT / "faults")  # not redirected

    class CompoundInjector(FakeInjector):
        def inject(self, fault_id, fault_seed):
            base = super().inject(fault_id, fault_seed)
            return InjectedFault(
                base.spec,
                base.fault_seed,
                base.variant_index,
                compound.injection.variants[0],
                None,
                base.injected_at,
                None,
                backends=(
                    FaultBackendRef("chaos-mesh", "2.8.8"),
                    FaultBackendRef("kubernetes-api", None),
                ),
            )

    writer = RunRecordWriter(runs_dir=tmp_path / "runs", provenance=AgentProvenance())
    r = _runner(tmp_path, records=writer, injector=CompoundInjector())
    with pytest.raises(TypeError, match="one fault backend"):
        r.run(RunUnit("bad-deployment-config", 0, 0))
