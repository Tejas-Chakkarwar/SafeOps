"""Milestone 11B-1: the shared M11 verification and alert contract, the seed rule, and the
inter-pass compatibility of the live fault-spec surface (decisions 0033 §4, §5, §18; 0034 §8).

Offline. Since M11B-3 the specs here are the ten real production specs (faults/), with only
their symptom overridden where a test needs another one; before M11B-3 they were fabricated.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest

import safeops.faults.spec as spec_module
from safeops.environment.workload import WindowMeasurement
from safeops.experiment import schema
from safeops.experiment.schema import RecordValidationError, validate_record_json
from safeops.faults.alerts import AlertGenerator
from safeops.faults.injector import (
    VERIFY_MAX_WINDOWS,
    FaultBackendRef,
    FaultInjector,
    InjectedFault,
)
from safeops.faults.spec import (
    ALERT_NAMES,
    M11_ALERT_NAME,
    M11_METRIC,
    M11_VERIFICATION_EXPRESSION,
    QUALIFICATION_SEED_COUNT,
    SUPPORTED_METRICS,
    FaultSpecError,
    failed_attempt_rate,
    load_fault_spec,
    metric_value,
    parse_expression,
    parse_fault_spec,
    qualification_seeds,
    variant_index,
)
from safeops.topology import load_topology
from tests.m11b1_fixtures import CATALOG, FAULT_IDS, FROZEN_SEEDS, golden_v3, set_path
from tests.test_m4_faults import SETTINGS

TOPOLOGY = load_topology()
T0 = datetime(2026, 11, 19, 18, 0, 0, tzinfo=UTC)
K8S_API = FaultBackendRef("kubernetes-api", None)


# --- the metric (0033 §4.1) -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "succeeded, expected", [(300, 0.0), (240, 0.2), (239, 61 / 300), (0, 1.0), (297, 0.01)]
)
def test_failed_attempt_rate(succeeded, expected) -> None:
    assert failed_attempt_rate(300, succeeded) == expected
    assert metric_value(M11_METRIC, 300, succeeded, 0) == expected


@pytest.mark.parametrize(
    "scheduled, succeeded, match",
    [
        (300, -1, "outside"),
        (300, 301, "outside"),
        (0, 0, "at least one scheduled"),
        (-300, 0, "at least one scheduled"),
        (300, True, "integer"),
        (300.0, 0, "integer"),
        (300, None, "integer"),
    ],
)
def test_failed_attempt_rate_refuses_impossible_counts(scheduled, succeeded, match) -> None:
    with pytest.raises(FaultSpecError, match=match):
        failed_attempt_rate(scheduled, succeeded)


def test_the_threshold_is_strict() -> None:
    expr = parse_expression(M11_VERIFICATION_EXPRESSION)
    assert (expr.metric, expr.threshold, expr.window_s) == (M11_METRIC, 0.2, 30)
    assert not failed_attempt_rate(300, 240) > expr.threshold  # exactly 0.2: does not hold
    assert failed_attempt_rate(300, 239) > expr.threshold  # 61 of 300: holds


def test_the_historical_metric_is_computed_exactly_as_before() -> None:
    """The current production bad-deployment-config path is unchanged between passes."""
    assert metric_value("http_5xx_rate", 300, 0, 210) == 210 / 300
    assert metric_value("http_5xx_rate", 300, 290, 3) == 3 / 300  # 5xx only, not timeouts
    with pytest.raises(FaultSpecError, match="not one the harness can measure"):
        metric_value("latency_p95_ms", 300, 0, 0)


# --- the live surface between passes (0033 §4.2; M11B-1 coexistence) ----------------------------


def test_the_live_mapping_holds_the_current_production_entry_and_the_m11_entry() -> None:
    assert SUPPORTED_METRICS == {"http_5xx_rate", "failed_attempt_rate"}
    assert ALERT_NAMES == {
        "http_5xx_rate": frozenset({"HighErrorRate"}),
        "failed_attempt_rate": frozenset({"WorkloadDegradation"}),
    }
    assert (M11_METRIC, M11_ALERT_NAME) == ("failed_attempt_rate", "WorkloadDegradation")


def test_the_production_bdc_spec_is_m11_and_the_historical_copy_is_v3() -> None:
    """M11B-3 migrated the production spec; the historical version-3 run path's tests use a
    fixture copy that differs only in its symptom (tests/fixtures/faults_v3)."""
    from tests.conftest import HISTORICAL_V3_FAULTS_DIR

    spec = load_fault_spec("bad-deployment-config")
    (symptom,) = spec.symptoms
    assert (symptom.alert_name, symptom.target_service, symptom.expression) == (
        "WorkloadDegradation",
        "orders",
        "failed_attempt_rate > 0.2 over 30s",
    )
    old = load_fault_spec("bad-deployment-config", HISTORICAL_V3_FAULTS_DIR)
    (symptom,) = old.symptoms
    assert (symptom.alert_name, symptom.target_service, symptom.expression) == (
        "HighErrorRate",
        "orders",
        "http_5xx_rate > 0.2 over 30s",
    )
    assert old.injection == spec.injection and len(spec.injection.variants) == 4
    assert spec.injection.backend == "kubernetes-api"


def test_the_historical_bdc_alert_is_still_built_with_its_historical_name() -> None:
    from tests.conftest import HISTORICAL_V3_FAULTS_DIR

    spec = load_fault_spec("bad-deployment-config", HISTORICAL_V3_FAULTS_DIR)
    verification = _verify(spec, [0])  # every attempt a fast 5xx
    alert = AlertGenerator(namespace="testbed").build_alert(verification)
    assert (alert.alert_name, alert.symptom) == ("HighErrorRate", "http_5xx_rate > 0.2 over 30s")
    assert verification.held_observation.value == 1.0


# --- the M11 symptom in a fault spec (0033 §4.2) --------------------------------------------------


def _m11_spec_yaml(
    fault_id: str,
    *,
    alert: str = "WorkloadDegradation",
    expression: str = M11_VERIFICATION_EXPRESSION,
) -> str:
    """The real production spec of ``fault_id``, with its symptom's alert name and
    expression replaced (by default with the canonical ones it already has)."""
    import yaml

    data = yaml.safe_load((spec_module.FAULTS_DIR / f"{fault_id}.yaml").read_text())
    data["symptoms"][0]["alert_name"] = alert
    data["symptoms"][0]["expression"] = expression
    return yaml.safe_dump(data, sort_keys=False)


def _m11_spec(fault_id: str, **kw):
    return parse_fault_spec(_m11_spec_yaml(fault_id, **kw).encode(), fault_id, TOPOLOGY)


@pytest.mark.parametrize("fault_id", FAULT_IDS)
def test_an_m11_symptom_with_the_canonical_expression_loads(fault_id) -> None:
    (symptom,) = _m11_spec(fault_id).symptoms
    assert (symptom.alert_name, symptom.expression) == (M11_ALERT_NAME, M11_VERIFICATION_EXPRESSION)


@pytest.mark.parametrize(
    "expression",
    [
        "failed_attempt_rate > 0.20 over 30s",  # the owner's spelling, not the canonical one
        "failed_attempt_rate > 0.3 over 30s",  # another threshold
        "failed_attempt_rate > 0.1 over 30s",
        "failed_attempt_rate > 0.2 over 60s",  # another window
        "failed_attempt_rate > 0.2 over 10s",
    ],
)
def test_a_fault_specific_m11_expression_is_refused(expression) -> None:
    with pytest.raises(FaultSpecError, match="is not the catalog-wide"):
        _m11_spec("network-latency", expression=expression)


@pytest.mark.parametrize(
    "expression",
    [
        "failed_attempt_rate >= 0.2 over 30s",
        "failed_attempt_rate > 0.2 for 30s",
        "failed_attempt_rate > 20% over 30s",
        "latency_p95_ms > 0.2 over 30s",
    ],
)
def test_other_operators_and_metrics_are_refused(expression) -> None:
    with pytest.raises(FaultSpecError):
        _m11_spec("network-latency", expression=expression)


@pytest.mark.parametrize(
    "alert",
    ["HighErrorRate", "HighLatency", "DependencyUnavailable", "ImageFailure", "PodUnavailable"],
)
def test_no_m11_alert_alias(alert) -> None:
    with pytest.raises(FaultSpecError, match="is not an alert name for failed_attempt_rate"):
        _m11_spec("pod-failure", alert=alert)


def test_the_m11_name_is_not_an_alias_for_the_historical_metric() -> None:
    with pytest.raises(FaultSpecError, match="is not an alert name for http_5xx_rate"):
        _m11_spec("bad-deployment-config", expression="http_5xx_rate > 0.2 over 30s")


# --- verification and persistence on the M11 metric (0033 §4.4; decision 0015) ------------------


class SucceededWorkload:
    """Detection windows with scripted SUCCEEDED counts. A failure here is a timeout or a
    refused connection, not a 5xx: the M11 metric counts every failed attempt."""

    def __init__(self, succeeded: list[int], clock: list[float]) -> None:
        self.settings = SETTINGS
        self.script = list(succeeded)
        self.clock = clock
        self.sizes: list[int] = []

    def measure_window(self, attempts: int) -> WindowMeasurement:
        self.sizes.append(attempts)
        self.clock[0] += 30.0
        ok = self.script.pop(0)
        summary = {
            "size": attempts,
            "scheduled": attempts,
            "succeeded": ok,
            "failed": attempts - ok,
            "server_error_responses": 0,
        }
        return WindowMeasurement(f"w{len(self.sizes)}", "complete", attempts, attempts, summary)


def _verify(spec, script: list[int], workload_cls=None):
    """Run the real verify_fault_present. For the historical spec the script is succeeded
    counts too: every failure a 5xx."""
    clock = [0.0]
    if workload_cls is None:
        from tests.test_m4_faults import FakeDetectionWorkload

        wl = FakeDetectionWorkload([300 - s for s in script], clock)
    else:
        wl = workload_cls(script, clock)
    times = iter(T0 + timedelta(seconds=30 * i) for i in range(1, 10))
    inj = FaultInjector(
        workload=wl, topology=TOPOLOGY, clock=lambda: clock[0], wall_clock=lambda: next(times)
    )
    fault = InjectedFault(spec, 0, 0, spec.injection.variants[0], "x", T0, K8S_API)
    return inj.verify_fault_present(fault)


def _m11_verify(script: list[int], fault_id: str = "network-latency"):
    return _verify(_m11_spec(fault_id), script, SucceededWorkload)


def test_m11_verification_measures_failed_attempts_not_5xx() -> None:
    v = _m11_verify([0])  # every attempt timed out, no 5xx at all
    (o,) = v.observations
    assert v.present and (o.attempts, o.succeeded, o.server_error_responses) == (300, 0, 0)
    assert o.value == 1.0 and o.held


@pytest.mark.parametrize(
    "script, present, windows",
    [
        ([239], True, 1),  # first window holds
        ([240, 0], True, 2),  # exactly 0.2 does not hold; the next does
        ([300, 280, 239], True, 3),  # a later window within the three
        ([240, 240, 240], False, 3),  # never above 0.2: silent non-injection
        ([300, 300, 300, 0], False, 3),  # no fourth window, whatever it would show
    ],
)
def test_m11_persistence(script, present, windows) -> None:
    v = _m11_verify(script)
    assert v.present is present and len(v.observations) == windows
    assert [o.held for o in v.observations] == [False] * (windows - 1) + [present]
    assert all(o.succeeded == s for o, s in zip(v.observations, script, strict=False))
    assert VERIFY_MAX_WINDOWS == schema.V4_VERIFY_MAX_WINDOWS == 3
    if present:
        assert v.held_window is not None and v.reason is None
    else:
        assert v.held_window is None and "never held" in v.reason


def test_m11_verification_uses_the_frozen_denominator() -> None:
    v = _m11_verify([0])
    assert v.observations[0].attempts == schema.V4_VERIFICATION_ATTEMPTS == 300


def test_the_spec_and_the_record_agree_on_every_constant() -> None:
    assert M11_ALERT_NAME == schema.V4_ALERT_NAME
    assert M11_VERIFICATION_EXPRESSION == schema.V4_VERIFICATION_EXPRESSION
    assert {M11_METRIC} == schema.V4_METRICS
    assert parse_expression(M11_VERIFICATION_EXPRESSION).threshold == schema.V4_THRESHOLD


# --- the common alert across the catalog (0033 §5; 0034 §4.5) ------------------------------------


def _m11_alert(fault_id: str, **kw):
    v = _verify(_m11_spec(fault_id, **kw), [0], SucceededWorkload)
    return AlertGenerator(namespace="testbed").build_alert(v)


def test_every_m11_fault_alerts_identically_except_its_target() -> None:
    alerts = {f: _m11_alert(f) for f in FAULT_IDS}
    common = {
        (a.alert_name, a.namespace, a.symptom, parse_expression(a.symptom)) for a in alerts.values()
    }
    assert common == {
        (
            "WorkloadDegradation",
            "testbed",
            "failed_attempt_rate > 0.2 over 30s",
            parse_expression("failed_attempt_rate > 0.2 over 30s"),
        )
    }
    assert {f: a.target_service for f, a in alerts.items()} == {f: CATALOG[f][0] for f in FAULT_IDS}
    for a in alerts.values():
        schema.AlertV4.model_validate_json(json.dumps(a.to_dict()))
        assert set(a.to_dict()) == {
            "alert_name",
            "namespace",
            "target_service",
            "symptom",
            "fired_at",
        }


def test_the_alert_carries_no_measured_magnitude() -> None:
    """Two runs measured at very different magnitudes alert identically."""
    low = AlertGenerator(namespace="testbed").build_alert(
        _verify(_m11_spec("db-pool-exhaustion"), [239], SucceededWorkload)
    )
    high = AlertGenerator(namespace="testbed").build_alert(
        _verify(_m11_spec("db-pool-exhaustion"), [0], SucceededWorkload)
    )
    assert low == high
    for text in [*map(str, high.to_dict().values()), repr(high)]:
        for measured in ("0.203", "1.0", "61", "300", "239"):
            assert measured not in text


def test_the_differential_only_target_and_fired_at_vary() -> None:
    """0033 §19 item 8: over every pair of fabricated M11 faults, nothing but the target and
    the firing time can differ."""
    base = _m11_alert("bad-deployment-config")
    for f in FAULT_IDS:
        other = _m11_alert(f)
        diff = {k for k, v in other.to_dict().items() if base.to_dict()[k] != v}
        assert diff <= {"target_service", "fired_at"}


# --- versions 1-3 never read the live surface (0034 §8, §10 item 18) -----------------------------


@pytest.fixture
def m11_only_live_surface(monkeypatch):
    """The live fault-spec surface as M11B-3 will leave it: the historical metric gone."""
    monkeypatch.setattr(spec_module, "SUPPORTED_METRICS", frozenset({M11_METRIC}))
    monkeypatch.setattr(spec_module, "ALERT_NAMES", {M11_METRIC: frozenset({M11_ALERT_NAME})})
    with pytest.raises(FaultSpecError):
        parse_expression("http_5xx_rate > 0.2 over 30s")  # the live parser really changed


@pytest.mark.parametrize("version", [1, 2, 3])
def test_the_historical_held_check_survives_the_m11_live_surface(m11_only_live_surface, version):
    """0034 §8's test. At 494e432 this would fail: the live parser refused http_5xx_rate, the
    threshold became None, and the held check was silently skipped."""
    path = f"tests/fixtures/records_v{version}/completed.json"
    rec = json.loads(open(path).read())
    contradicted = set_path(rec, ("fault_verification", "observations", 0, "held"), False)
    with pytest.raises(RecordValidationError, match="held disagrees with value > 0.2"):
        validate_record_json(json.dumps(contradicted))
    validate_record_json(json.dumps(rec))


@pytest.mark.parametrize("version", [1, 2, 3])
def test_the_m11_metric_never_gains_a_historical_held_check(version) -> None:
    """With failed_attempt_rate in the LIVE set (now), a version 1-3 record using it still
    gets exactly its 494e432 treatment: no held check (test_m11b1_historical pins the rest)."""
    assert M11_METRIC in SUPPORTED_METRICS
    rec = (
        golden_v3("completed")
        if version == 3
        else json.loads(open(f"tests/fixtures/records_v{version}/completed.json").read())
    )
    expr = "failed_attempt_rate > 0.2 over 30s"
    rec = set_path(rec, ("fault_verification", "symptom", "expression"), expr)
    rec = set_path(rec, ("alert", "symptom"), expr)
    rec = set_path(rec, ("fault_verification", "observations", 0, "server_error_responses"), 30)
    rec = set_path(rec, ("fault_verification", "observations", 0, "value"), 0.1)
    validate_record_json(json.dumps(rec))  # held True at 0.1: not judged, as at 494e432
    assert schema._threshold(expr) is None
    assert schema._threshold("http_5xx_rate > 0.2 over 30s") == 0.2


def test_the_frozen_grammar_reads_exactly_what_the_milestone_4_parser_read() -> None:
    for text in [
        "http_5xx_rate > 0.2 over 30s",
        "http_5xx_rate > 0.5 over 10s",
        "http_5xx_rate > 0.99 over 300s",
    ]:
        assert schema.frozen_expression(text, schema.HISTORICAL_METRICS) == (
            "http_5xx_rate",
            float(text.split()[2]),
            int(text.split()[4][:-1]),
        )
    for text in [
        "http_5xx_rate > 0.2 over 301s",
        "http_5xx_rate > 1.0 over 30s",
        "http_5xx_rate > 0.0 over 30s",
        "http_5xx_rate >= 0.2 over 30s",
        "http_5xx_rate > 0.2 for 30s",
        "http_5xx_rate > 0.2 over 0s",
        "failed_attempt_rate > 0.2 over 30s",
        " http_5xx_rate > 0.2 over 30s",
        "",
        None,
    ]:
        assert schema.frozen_expression(text, schema.HISTORICAL_METRICS) is None, text
    assert schema.frozen_expression(M11_VERIFICATION_EXPRESSION, schema.V4_METRICS) == (
        "failed_attempt_rate",
        0.2,
        30,
    )


def test_the_schema_module_never_imports_the_live_fault_spec_module() -> None:
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(schema))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
    }
    assert not any(m.startswith("safeops.faults") for m in imported), imported


# --- seeds (0033 §18) ----------------------------------------------------------------------------


@pytest.mark.parametrize("n", sorted(FROZEN_SEEDS))
def test_the_frozen_seed_examples_reproduce(n) -> None:
    seeds, variants = FROZEN_SEEDS[n]
    assert qualification_seeds(n) == seeds
    assert tuple(variant_index(s, n) for s in seeds) == variants


def test_bad_deployment_config_reproduces_0_1_5_7_2() -> None:
    spec = load_fault_spec("bad-deployment-config")
    seeds = qualification_seeds(len(spec.injection.variants))
    assert seeds == (0, 1, 5, 7, 2)
    assert [spec.variant_for(s)[0] for s in seeds] == [3, 0, 2, 1, 3]


@pytest.mark.parametrize("fault_id", FAULT_IDS)
def test_every_catalog_entry_gets_its_frozen_seeds(fault_id) -> None:
    n = len(CATALOG[fault_id][3])
    seeds = qualification_seeds(n)
    assert len(seeds) == QUALIFICATION_SEED_COUNT == 5 and len(set(seeds)) == 5
    assert {variant_index(s, n) for s in seeds} == set(range(n))  # every variant covered
    assert seeds == FROZEN_SEEDS[n][0]


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5])
def test_coverage_first_then_fill(n) -> None:
    seeds = qualification_seeds(n)
    covering = seeds[:n]
    # Pass 1: each covering seed is the FIRST seed that exposes its variant.
    for s in covering:
        v = variant_index(s, n)
        assert all(variant_index(earlier, n) != v for earlier in range(s))
    assert sorted(variant_index(s, n) for s in covering) == list(range(n))
    # Pass 2: the rest are the smallest unused seeds.
    unused = [s for s in range(100) if s not in covering]
    assert list(seeds[n:]) == unused[: 5 - n]
    assert len(seeds) == 5


def test_five_variants_use_every_seed_for_coverage() -> None:
    seeds = qualification_seeds(5)
    assert sorted(variant_index(s, 5) for s in seeds) == [0, 1, 2, 3, 4]


@pytest.mark.parametrize("n", [6, 7, 10])
def test_more_variants_than_seeds_is_refused_for_owner_review(n) -> None:
    with pytest.raises(FaultSpecError, match="needs an owner decision"):
        qualification_seeds(n)


@pytest.mark.parametrize("n", [0, -1, True, 2.0, None])
def test_an_impossible_variant_count_is_refused(n) -> None:
    with pytest.raises(FaultSpecError):
        qualification_seeds(n)


def test_seeds_depend_only_on_the_variant_count() -> None:
    import random

    random.seed(12345)  # process-global state must not matter
    first = [qualification_seeds(n) for n in range(1, 6)]
    random.seed(999)
    random.random()
    assert [qualification_seeds(n) for n in range(1, 6)] == first


def test_variant_for_and_variant_index_are_one_mapping() -> None:
    spec = load_fault_spec("bad-deployment-config")
    for seed in range(50):
        assert spec.variant_for(seed)[0] == variant_index(seed, 4)
    with pytest.raises(FaultSpecError):
        variant_index(-1, 4)
    with pytest.raises(FaultSpecError):
        variant_index(True, 4)


def test_injected_fault_succeeded_is_evidence_only() -> None:
    """The new SymptomObservation count stays evaluator-side: the alert ignores it."""
    v = _m11_verify([10])
    held = v.held_observation
    other = dataclasses.replace(v, observations=(dataclasses.replace(held, succeeded=99),))
    gen = AlertGenerator(namespace="testbed")
    assert gen.build_alert(v) == gen.build_alert(other)


# --- the rules version 4 replaces stay active for versions 1-3 (0034 §2) --------------------------


@pytest.mark.parametrize("version", [1, 2, 3])
def test_the_single_backend_rules_still_bind_versions_1_to_3(version) -> None:
    rec = json.loads(open(f"tests/fixtures/records_v{version}/completed.json").read())
    other = {"name": "chaos-mesh", "version": "2.8.8"}
    with pytest.raises(RecordValidationError, match="provenance.fault_backend differs"):
        validate_record_json(json.dumps(set_path(rec, ("provenance", "fault_backend"), other)))
    with pytest.raises(RecordValidationError, match="fault_backend or fault_definition_hash"):
        validate_record_json(json.dumps(set_path(rec, ("provenance", "fault_backend"), None)))


def test_the_version_3_window_5xx_bound_still_binds_version_3() -> None:
    rec = set_path(golden_v3("completed"), ("fault_verification_window", "succeeded"), 10)
    rec = set_path(rec, ("fault_verification_window", "success_rate"), 10 / 300)
    with pytest.raises(RecordValidationError, match="counts more 5xx than the window's failed"):
        validate_record_json(json.dumps(rec))


@pytest.mark.parametrize("version", [1, 2, 3])
def test_the_version_1_to_3_observation_value_rule_still_binds(version) -> None:
    rec = json.loads(open(f"tests/fixtures/records_v{version}/completed.json").read())
    # failed/attempts would be version 4's value; versions 1-3 keep 5xx/attempts.
    rec = set_path(rec, ("fault_verification", "observations", 0, "server_error_responses"), 270)
    with pytest.raises(RecordValidationError, match="value != server_error_responses / attempts"):
        validate_record_json(json.dumps(rec))
