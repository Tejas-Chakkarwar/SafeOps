"""Milestone 11B-1: run record version 4 (decision 0034), offline, on fabricated records.

Every case is fabricated (tests/m11b1_fixtures.py): no provider, no cluster, no fault spec.
The production writer writes version 4 since M11B-4a (SCHEMA_VERSION); records the real
writer wrote on the production path are in tests/test_m11b4a_production_v4.py.

Version-3 rules that version 4 REPLACES (0034 §2), each with its version-4 counterpart:

| Version-3 rule (where)                                          | Version-4 counterpart          |
|-----------------------------------------------------------------|--------------------------------|
| observation value == 5xx / attempts (_evidence_problems item 3) | ObservationV4 rule 2           |
| held == value > live/historical threshold (item 3)              | ObservationV4 rule 3, V4 const |
| more 5xx than attempts (item 3)                                 | ObservationV4 rule 1           |
| held window: 5xx <= window failed (_version_3_problems)         | succeeded equality (rule 9)    |
| fault_backend/fault_definition_hash present (record_problems)   | fault_backends list form       |
| provenance.fault_backend == fault.backend (record_problems)     | fault_backends == backends     |

test_each_replaced_rule_has_its_version_4_counterpart proves each counterpart fires.
"""

from __future__ import annotations

import copy
import json
import typing
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from safeops.enums import RunStage
from safeops.experiment.schema import (
    CAUSE_STAGE,
    SCHEMA_VERSION,
    SCHEMA_VERSIONS,
    V4_ALERT_NAME,
    V4_MECHANISM_BACKENDS,
    V4_THRESHOLD,
    V4_VERIFICATION_ATTEMPTS,
    V4_VERIFICATION_EXPRESSION,
    V4_VERIFY_MAX_WINDOWS,
    AlertV4,
    FaultV4,
    FaultVariantV4,
    FaultVerificationV4,
    ObservationV4,
    ProvenanceV3,
    ProvenanceV4,
    RecordValidationError,
    RunRecordV3,
    RunRecordV4,
    validate_record_json,
)
from tests.m11b1_fixtures import (
    CATALOG,
    CHAOS,
    FAULT_IDS,
    K8S,
    V4_ALERT,
    V4_EXPR,
    drop_path,
    set_path,
    v4_attribution_unverified,
    v4_completed,
    v4_silent,
    v4_unmeasurable,
)

# One provider attempt that failed (0026 §4.4): the smallest ledger entry there is.
PROVIDER_ERROR = {
    "call_index": 0,
    "outcome": "provider_error",
    "stop_reason": None,
    "refusal_category": None,
    "tokens_in": None,
    "tokens_out": None,
    "cache_read_input_tokens": None,
    "cache_creation_input_tokens": None,
    "latency_ms": 5.0,
}
ALL_VARIANTS = [(f, i) for f in FAULT_IDS for i in range(len(CATALOG[f][3]))]
FORMS = {
    "completed": v4_completed,
    "silent_non_injection": v4_silent,
    "detection_unmeasurable": v4_unmeasurable,
    "attribution_unverified": v4_attribution_unverified,
}


def _check(rec: dict):
    return validate_record_json(json.dumps(rec))


def _rejects(rec: dict, match: str) -> None:
    with pytest.raises(RecordValidationError, match=match):
        _check(rec)


def _obs(rec: dict, i: int = 0) -> dict:
    return rec["fault_verification"]["observations"][i]


def _with_counts(rec: dict, succeeded: int, i: int = 0, held: bool | None = None) -> dict:
    """An observation with consistent counts: no 5xx, value recomputed, held as given."""
    rec = copy.deepcopy(rec)
    o = _obs(rec, i)
    o["succeeded"], o["server_error_responses"] = succeeded, 0
    o["value"] = (o["attempts"] - succeeded) / o["attempts"]
    if held is not None:
        o["held"] = held
    return rec


# --- versions and dispatch ----------------------------------------------------------------------


def test_version_4_is_loadable_and_the_version_written() -> None:
    assert SCHEMA_VERSIONS[4] is RunRecordV4 and set(SCHEMA_VERSIONS) == {1, 2, 3, 4}
    assert issubclass(RunRecordV4, RunRecordV3)  # every inherited rule still runs
    assert SCHEMA_VERSION == 4  # the production writer switched in M11B-4a (0034 §9)
    assert type(_check(v4_completed())) is RunRecordV4


@pytest.mark.parametrize("version", [0, 5, 6, "4", 4.0, True, None, -4])
def test_unknown_versions_stay_rejected(version) -> None:
    _rejects(set_path(v4_completed(), ("schema_version",), version), "unknown schema_version")


def test_a_v4_record_claiming_version_3_is_rejected() -> None:
    _rejects(set_path(v4_completed(), ("schema_version",), 3), "Extra inputs|Field required")


@pytest.mark.parametrize(
    "path",
    [
        ("surprise",),
        ("fault", "surprise"),
        ("fault", "variant", "surprise"),
        ("fault", "backends", 0, "surprise"),
        ("fault_verification", "surprise"),
        ("fault_verification", "symptom", "surprise"),
        ("fault_verification", "observations", 0, "surprise"),
        ("fault_verification", "observations", 0, "failed_attempts"),  # deliberately absent
        ("provenance", "surprise"),
        ("provenance", "fault_backend"),  # version 3's single backend
        ("fault", "backend"),
        ("discard_reason",),
    ],
)
def test_unknown_fields_are_rejected(path) -> None:
    """0034 §10 item 3 (strict, 0017 §7). discard_reason is replaced with a dict to test it."""
    rec = v4_completed()
    if path == ("discard_reason",):
        rec = v4_silent()
        rec["discard_reason"]["surprise"] = 1
    else:
        rec = set_path(rec, path, 1)
    _rejects(rec, "Extra inputs are not permitted")


@pytest.mark.parametrize(
    "path",
    [
        ("fault", "variant_id"),
        ("fault", "backends"),
        ("fault", "variant", "mechanism"),
        ("fault_verification", "observations", 0, "succeeded"),
        ("provenance", "fault_backends"),
    ],
)
def test_every_version_4_field_is_required(path) -> None:
    _rejects(drop_path(v4_completed(), path), "Field required|discriminator")


# --- the variant union (0034 §3.2) ---------------------------------------------------------------


@pytest.mark.parametrize("fault_id, index", ALL_VARIANTS, ids=lambda x: str(x))
@pytest.mark.parametrize("form", sorted(FORMS))
def test_every_mechanism_family_in_every_form(fault_id, index, form) -> None:
    """0034 §10 item 4: one valid record per mechanism family, completed and each discard."""
    rec = _check(FORMS[form](fault_id, index))
    assert rec.fault.variant.mechanism == CATALOG[fault_id][3][index][1]["mechanism"]
    assert rec.fault.variant_id == CATALOG[fault_id][3][index][0]


def test_the_union_has_exactly_the_ten_frozen_shapes() -> None:
    (union, _discriminator) = typing.get_args(FaultVariantV4)
    shapes = typing.get_args(union)
    mechanisms = {typing.get_args(s.model_fields["mechanism"].annotation)[0] for s in shapes}
    assert len(shapes) == 10
    assert mechanisms == set(V4_MECHANISM_BACKENDS)
    assert mechanisms == {v["mechanism"] for _, _, _, vs in CATALOG.values() for _, v in vs}
    for shape in shapes:
        for name, info in shape.model_fields.items():
            assert info.annotation is not typing.Any, f"{shape.__name__}.{name} is Any"
            assert "dict" not in str(info.annotation), f"{shape.__name__}.{name} is a mapping"


def _variant(mech: dict) -> dict:
    """A record whose variant (and backends) are the given mechanism's."""
    m = mech["mechanism"]
    backends = {
        ("kubernetes-api",): [K8S],
        ("chaos-mesh",): [CHAOS],
        ("chaos-mesh", "kubernetes-api"): [CHAOS, K8S],
    }[V4_MECHANISM_BACKENDS[m]]
    rec = set_path(v4_completed(), ("fault", "variant"), mech)
    rec = set_path(rec, ("fault", "backends"), backends)
    return set_path(rec, ("provenance", "fault_backends"), copy.deepcopy(backends))


VALID_EDGES = [
    {"mechanism": "set_container_env", "env": "_", "value": "x"},
    {"mechanism": "set_container_env", "env": "A" * 128, "value": "v" * 1024},
    {"mechanism": "set_container_image", "image": "a"},
    {"mechanism": "set_container_image", "image": "registry.local/team/app-x:v1.2_3"},
    {"mechanism": "set_container_image", "image": "a__b/c--d:" + "t" * 128},
    {"mechanism": "set_readiness_probe", "path": "/", "port": 1},
    {"mechanism": "set_readiness_probe", "path": "/a" + "b" * 126, "port": 65535},
    {"mechanism": "set_readiness_probe", "path": "/x", "port": "a"},
    {"mechanism": "set_readiness_probe", "path": "/x", "port": "a" + "b" * 14},
    {"mechanism": "set_container_memory", "memory_mib": 1},
    {"mechanism": "set_container_memory", "memory_mib": 65536},
    {"mechanism": "set_deployment_replicas", "replicas": 20},
    {"mechanism": "set_service_selector", "app": "a"},
    {"mechanism": "set_service_selector", "app": "a" + "-._" * 20 + "b"},
    {"mechanism": "set_configmap_key_with_postgres_delay", "max_pool_size": 100, "delay_ms": 1},
    {"mechanism": "pod_failure", "duration_s": 3600},
    {"mechanism": "postgres_network_delay", "delay_ms": 10000},
]


@pytest.mark.parametrize("variant", VALID_EDGES, ids=lambda v: json.dumps(v)[:60])
def test_bounds_admit_their_edges(variant) -> None:
    _check(_variant(variant))


INVALID_VARIANTS = {
    "unknown mechanism": {"mechanism": "set_cpu", "millis": 5},
    "no mechanism (a free-form mapping)": {"env": "X", "value": "y"},
    "mechanism not a string": {"mechanism": 1},
    "env: missing key": {"mechanism": "set_container_env", "env": "X"},
    "env: extra key": {"mechanism": "set_container_env", "env": "X", "value": "y", "z": 1},
    "env: lower-case name": {"mechanism": "set_container_env", "env": "x", "value": "y"},
    "env: name too long": {"mechanism": "set_container_env", "env": "A" * 129, "value": "y"},
    "env: empty value": {"mechanism": "set_container_env", "env": "X", "value": ""},
    "env: value too long": {"mechanism": "set_container_env", "env": "X", "value": "v" * 1025},
    "env: value not a string": {"mechanism": "set_container_env", "env": "X", "value": 5},
    "image: digest": {"mechanism": "set_container_image", "image": "app@sha256:" + "a" * 64},
    "image: upper case": {"mechanism": "set_container_image", "image": "App:latest"},
    "image: empty": {"mechanism": "set_container_image", "image": ""},
    "image: too long": {"mechanism": "set_container_image", "image": "a" * 256},
    "image: empty tag": {"mechanism": "set_container_image", "image": "app:"},
    "image: tag too long": {"mechanism": "set_container_image", "image": "a:" + "t" * 129},
    "image: tag leads with a dot": {"mechanism": "set_container_image", "image": "a:.x"},
    "image: whitespace": {"mechanism": "set_container_image", "image": "a :b"},
    "probe: numeric-string port": {
        "mechanism": "set_readiness_probe",
        "path": "/r",
        "port": "8081",
    },
    "probe: port 0": {"mechanism": "set_readiness_probe", "path": "/r", "port": 0},
    "probe: port 65536": {"mechanism": "set_readiness_probe", "path": "/r", "port": 65536},
    "probe: boolean port": {"mechanism": "set_readiness_probe", "path": "/r", "port": True},
    "probe: float port": {"mechanism": "set_readiness_probe", "path": "/r", "port": 80.0},
    "probe: port name too long": {
        "mechanism": "set_readiness_probe",
        "path": "/r",
        "port": "a" * 16,
    },
    "probe: relative path": {"mechanism": "set_readiness_probe", "path": "ready", "port": 80},
    "probe: path too long": {
        "mechanism": "set_readiness_probe",
        "path": "/" + "a" * 128,
        "port": 80,
    },
    "probe: missing port": {"mechanism": "set_readiness_probe", "path": "/r"},
    "memory: 0": {"mechanism": "set_container_memory", "memory_mib": 0},
    "memory: above 65536": {"mechanism": "set_container_memory", "memory_mib": 65537},
    "memory: a quantity string": {"mechanism": "set_container_memory", "memory_mib": "32Mi"},
    "memory: separate request and limit": {
        "mechanism": "set_container_memory",
        "memory_mib": 32,
        "limit_mib": 48,
    },
    "replicas: negative": {"mechanism": "set_deployment_replicas", "replicas": -1},
    "replicas: above the hard range": {"mechanism": "set_deployment_replicas", "replicas": 21},
    "replicas: boolean": {"mechanism": "set_deployment_replicas", "replicas": False},
    "selector: upper case": {"mechanism": "set_service_selector", "app": "Payment"},
    "selector: empty": {"mechanism": "set_service_selector", "app": ""},
    "selector: too long": {"mechanism": "set_service_selector", "app": "a" * 64},
    "selector: a mapping": {"mechanism": "set_service_selector", "app": {"app": "x"}},
    "selector: more labels": {"mechanism": "set_service_selector", "app": "x", "tier": "y"},
    "pool: 0": {
        "mechanism": "set_configmap_key_with_postgres_delay",
        "max_pool_size": 0,
        "delay_ms": 150,
    },
    "pool: 101": {
        "mechanism": "set_configmap_key_with_postgres_delay",
        "max_pool_size": 101,
        "delay_ms": 150,
    },
    "pool: a string": {
        "mechanism": "set_configmap_key_with_postgres_delay",
        "max_pool_size": "1",
        "delay_ms": 150,
    },
    "pool: delay 0": {
        "mechanism": "set_configmap_key_with_postgres_delay",
        "max_pool_size": 1,
        "delay_ms": 0,
    },
    "pool: delay missing": {
        "mechanism": "set_configmap_key_with_postgres_delay",
        "max_pool_size": 1,
    },
    "pod-failure: 0 s": {"mechanism": "pod_failure", "duration_s": 0},
    "pod-failure: above 3600 s": {"mechanism": "pod_failure", "duration_s": 3601},
    "pod-failure: a duration string": {"mechanism": "pod_failure", "duration_s": "120s"},
    "delay: 0 ms": {"mechanism": "postgres_network_delay", "delay_ms": 0},
    "delay: above 10000 ms": {"mechanism": "postgres_network_delay", "delay_ms": 10001},
    "delay: a float": {"mechanism": "postgres_network_delay", "delay_ms": 450.0},
    "delay: jitter": {"mechanism": "postgres_network_delay", "delay_ms": 450, "jitter_ms": 0},
    "postgres replicas: 1": {"mechanism": "set_postgres_replicas", "replicas": 1},
    "postgres replicas: -1": {"mechanism": "set_postgres_replicas", "replicas": -1},
    "postgres replicas: false": {"mechanism": "set_postgres_replicas", "replicas": False},
}


@pytest.mark.parametrize("case", sorted(INVALID_VARIANTS))
def test_variant_shape_negatives(case) -> None:
    """0034 §10 item 5."""
    variant = INVALID_VARIANTS[case]
    if isinstance(variant.get("mechanism"), str) and variant["mechanism"] in V4_MECHANISM_BACKENDS:
        rec = _variant({**variant})
    else:
        rec = set_path(v4_completed(), ("fault", "variant"), variant)
    _rejects(rec, "fault.variant")


@pytest.mark.parametrize("value", [None, [], "set_container_env", 5])
def test_the_variant_is_never_a_scalar_or_list(value) -> None:
    _rejects(set_path(v4_completed(), ("fault", "variant"), value), "fault.variant")


@pytest.mark.parametrize(
    "variant_id",
    ["", "A-b", "-lead", "trail-", "a" * 49, "has space", "under_score", "dot.ted", 7],
)
def test_bad_variant_ids_are_rejected(variant_id) -> None:
    _rejects(set_path(v4_completed(), ("fault", "variant_id"), variant_id), "variant_id")


@pytest.mark.parametrize("variant_id", ["a", "0", "a" * 48, "payment-url-host-typo"])
def test_good_variant_ids_are_accepted(variant_id) -> None:
    _check(set_path(v4_completed(), ("fault", "variant_id"), variant_id))


# --- backends (0034 §3.3) ------------------------------------------------------------------------


def _backends(rec: dict, backends: list, provenance: list | None = None) -> dict:
    rec = set_path(rec, ("fault", "backends"), backends)
    return set_path(
        rec, ("provenance", "fault_backends"), backends if provenance is None else provenance
    )


BACKEND_NEGATIVES = {
    "empty": ("bad-deployment-config", [], "fault.backends"),
    "three": ("db-pool-exhaustion", [CHAOS, K8S, K8S], "fault.backends"),
    "missing chaos-mesh for the compound": ("db-pool-exhaustion", [K8S], "runs on backends"),
    "missing kubernetes-api for the compound": ("db-pool-exhaustion", [CHAOS], "runs on backends"),
    "extra chaos-mesh": ("bad-deployment-config", [CHAOS, K8S], "runs on backends"),
    "chaos-mesh for an API mechanism": ("bad-image-tag", [CHAOS], "runs on backends"),
    "kubernetes-api for pod-failure": ("pod-failure", [K8S], "runs on backends"),
    "kubernetes-api for the network delay": ("network-latency", [K8S], "runs on backends"),
    "chaos-mesh for postgres replicas": ("upstream-dependency-failure", [CHAOS], "runs on"),
    "unsorted": ("db-pool-exhaustion", [K8S, CHAOS], "not sorted by name"),
    "duplicate": ("bad-deployment-config", [K8S, K8S], "name a backend twice"),
    "unknown name": ("bad-deployment-config", [{"name": "kube-api", "version": None}], "not a"),
    "chaos-mesh without its version": (
        "pod-failure",
        [{"name": "chaos-mesh", "version": None}],
        "chart version",
    ),
    "chaos-mesh with an empty version": (
        "pod-failure",
        [{"name": "chaos-mesh", "version": ""}],
        "chart version",
    ),
    "kubernetes-api with a version": (
        "bad-deployment-config",
        [{"name": "kubernetes-api", "version": "1.31"}],
        "version is null",
    ),
    "a backend name, not an object": ("bad-deployment-config", ["kubernetes-api"], "backends"),
}


@pytest.mark.parametrize("case", sorted(BACKEND_NEGATIVES))
def test_backend_negatives(case) -> None:
    """0034 §10 item 5 (the backend rows)."""
    fault_id, backends, match = BACKEND_NEGATIVES[case]
    _rejects(_backends(v4_completed(fault_id), backends), match)


def test_the_compound_fault_records_both_backends_in_order() -> None:
    rec = _check(v4_completed("db-pool-exhaustion"))
    assert [b.name for b in rec.fault.backends] == ["chaos-mesh", "kubernetes-api"]
    assert [b.version for b in rec.fault.backends] == ["2.8.8", None]
    assert rec.provenance.fault_backends == rec.fault.backends


@pytest.mark.parametrize(
    "provenance",
    [
        [{"name": "chaos-mesh", "version": "2.8.7"}, K8S],
        [K8S],
        [CHAOS],
        [K8S, CHAOS],
    ],
)
def test_provenance_backends_must_equal_the_faults(provenance) -> None:
    rec = _backends(v4_completed("db-pool-exhaustion"), [CHAOS, K8S], provenance)
    _rejects(rec, "provenance.fault_backends")


def test_an_injected_fault_needs_its_backend_and_definition_provenance() -> None:
    _rejects(set_path(v4_completed(), ("provenance", "fault_backends"), None), "fault_backends or")
    _rejects(
        set_path(v4_completed(), ("provenance", "fault_definition_hash"), None), "or fault_def"
    )


def test_provenance_v4_is_version_3s_with_only_the_backend_replaced() -> None:
    v3, v4 = ProvenanceV3.model_fields, ProvenanceV4.model_fields
    assert list(v4) == [("fault_backends" if k == "fault_backend" else k) for k in v3]
    for name in set(v3) - {"fault_backend"}:
        assert v3[name].annotation == v4[name].annotation, name
        assert repr(v3[name].metadata) == repr(v4[name].metadata), name


# --- the failed-attempt observation (0034 §4) ----------------------------------------------------


@pytest.mark.parametrize(
    "succeeded, value, held",
    [
        (300, 0.0, False),
        (240, 0.2, False),
        (239, 61 / 300, True),
        (0, 1.0, True),
        (297, 0.01, False),
    ],
)
def test_the_rate_and_the_strict_threshold(succeeded, value, held) -> None:
    """(300 - succeeded) / 300, held exactly when > 0.2 (strict: exactly 0.2 does not hold)."""
    o = ObservationV4(
        window_id="w",
        attempts=300,
        succeeded=succeeded,
        server_error_responses=0,
        value=value,
        held=held,
        observed_at=datetime(2026, 11, 19, 18, tzinfo=UTC),
    )
    assert o.value == pytest.approx((300 - succeeded) / 300, abs=1e-12)
    assert V4_THRESHOLD == 0.2 and o.held is held


@pytest.mark.parametrize(
    "succeeded, held",
    [(240, True), (239, False), (300, True), (0, False)],
)
def test_held_contradicting_the_threshold_is_rejected(succeeded, held) -> None:
    """0034 §10 item 10: held at 0.2, or not held above it."""
    silent = v4_silent()
    rec = _with_counts(silent, succeeded, held=held)
    _rejects(rec, "held .* disagrees with failed_attempt_rate > 0.2")


def test_held_is_checked_against_the_counts_as_well_as_the_stored_value() -> None:
    rec = _with_counts(v4_silent(), 240, held=True)
    _obs(rec)["value"] = 0.2 + 1e-13  # within the value tolerance, yet above 0.2
    _rejects(rec, "held True disagrees")


RATE_NEGATIVES = {
    "value does not recompute": ((("value",), 0.5), "value 0.5 !="),
    "succeeded above attempts": ((("succeeded",), 301), "succeeded 301 > attempts 300"),
    "negative succeeded": ((("succeeded",), -1), "succeeded"),
    "succeeded as a string": ((("succeeded",), "0"), "succeeded"),
    "5xx above the failed attempts": ((("server_error_responses",), 301), "server_error_res"),
    "attempts not 300": ((("attempts",), 299), "attempts 299 is not 300"),
    "attempts 0": ((("attempts",), 0), "attempts"),
    "value above 1": ((("value",), 1.5), "value"),
    "value NaN-free": ((("value",), "NaN"), "value"),
    "null window id": ((("window_id",), None), "window_id"),
}


@pytest.mark.parametrize("case", sorted(RATE_NEGATIVES))
def test_failed_attempt_rate_negatives(case) -> None:
    """0034 §10 item 6."""
    (path, value), match = RATE_NEGATIVES[case]
    _rejects(
        set_path(v4_completed(), ("fault_verification", "observations", 0, *path), value), match
    )


def test_5xx_is_a_subset_of_the_failed_attempts() -> None:
    rec = _with_counts(v4_completed(), 0, held=True)
    _obs(rec)["server_error_responses"] = 300
    _check(rec)  # every failure a 5xx
    rec = _with_counts(v4_silent(), 270, held=False)
    _obs(rec)["server_error_responses"] = 31  # 30 failed, 31 5xx
    _rejects(rec, "server_error_responses 31 > failed 30")


def test_attempts_must_equal_the_steady_state_size() -> None:
    """0034 §10 item 8."""
    rec = set_path(v4_completed(), ("steady_state", "size"), 299)
    rec = set_path(rec, ("steady_state", "scheduled"), 299)
    rec = set_path(rec, ("steady_state", "min_successes"), 296)
    rec = set_path(rec, ("steady_state", "succeeded"), 299)
    _rejects(rec, "attempts 300 != steady_state.size 299")


# --- the common expression and the alert (0034 §4.3, §5) -----------------------------------------

SYMPTOM_NEGATIVES = [
    "failed_attempt_rate > 0.20 over 30s",
    "failed_attempt_rate > 0.3 over 30s",
    "failed_attempt_rate > 0.2 over 60s",
    "failed_attempt_rate > 0.2 over 30 seconds",
    "failed_attempt_rate >= 0.2 over 30s",
    "failed_attempt_rate > 20% over 30s",
    "failed_attempt_rate > 0.2 for 30s",
    "failed_attempt_rate > 0.2 over 30s ",
    " failed_attempt_rate > 0.2 over 30s",
    "http_5xx_rate > 0.2 over 30s",
    "latency_p95_ms > 0.2 over 30s",
    "FAILED_ATTEMPT_RATE > 0.2 over 30s",
    "failed_attempt_rate > 0.2 over 30s (value 0.97)",
]
ALERT_NAME_NEGATIVES = [
    "HighErrorRate",
    "HighLatency",
    "DependencyUnavailable",
    "ImageFailure",
    "ResourceExhaustion",
    "PodUnavailable",
    "WorkloadDegradation ",
    "workloaddegradation",
    "WorkloadDegraded",
]


@pytest.mark.parametrize("expression", SYMPTOM_NEGATIVES)
def test_any_other_expression_is_rejected(expression) -> None:
    """0034 §10 items 7, 8 and 14: threshold, window, spelling, metric, "for", whitespace."""
    rec = set_path(v4_completed(), ("fault_verification", "symptom", "expression"), expression)
    rec = set_path(rec, ("alert", "symptom"), expression)
    _rejects(rec, "is not 'failed_attempt_rate > 0.2 over 30s'")
    # The symptom alone, the alert alone.
    _rejects(set_path(v4_completed(), ("alert", "symptom"), expression), "alert")
    _rejects(
        set_path(v4_completed(), ("fault_verification", "symptom", "expression"), expression),
        "symptom",
    )


@pytest.mark.parametrize("name", ALERT_NAME_NEGATIVES)
def test_any_other_alert_name_is_rejected(name) -> None:
    """0034 §10 item 13."""
    rec = set_path(v4_completed(), ("fault_verification", "symptom", "alert_name"), name)
    rec = set_path(rec, ("alert", "alert_name"), name)
    _rejects(rec, "is not 'WorkloadDegradation'")


@pytest.mark.parametrize("fault_id", FAULT_IDS)
@pytest.mark.parametrize(
    "name, expression",
    [
        ("HighErrorRate", "http_5xx_rate > 0.2 over 30s"),
        ("WorkloadDegradation", "x > 0.2 over 30s"),
    ],
)
def test_no_fault_can_carry_a_fault_specific_alert(fault_id, name, expression) -> None:
    """0034 §10 item 15, across fabricated records for all ten faults."""
    rec = set_path(v4_completed(fault_id), ("fault_verification", "symptom", "alert_name"), name)
    rec = set_path(rec, ("fault_verification", "symptom", "expression"), expression)
    rec = set_path(rec, ("alert", "alert_name"), name)
    rec = set_path(rec, ("alert", "symptom"), expression)
    _rejects(rec, "is not")


def test_every_fault_shares_one_alert_except_its_target() -> None:
    alerts = {f: _check(v4_completed(f)).alert for f in FAULT_IDS}
    shapes = {(a.alert_name, a.namespace, a.symptom, a.fired_at) for a in alerts.values()}
    assert shapes == {
        (V4_ALERT_NAME, "testbed", V4_VERIFICATION_EXPRESSION, alerts["pod-failure"].fired_at)
    }
    assert {f: a.target_service for f, a in alerts.items()} == {f: CATALOG[f][0] for f in FAULT_IDS}
    assert V4_ALERT == V4_ALERT_NAME and V4_EXPR == V4_VERIFICATION_EXPRESSION


@pytest.mark.parametrize(
    "key", ["value", "failed_attempt_rate", "magnitude", "fault_id", "variant_id"]
)
def test_no_measured_magnitude_or_ground_truth_in_the_alert(key) -> None:
    """0034 §10 item 16: the Alert is strict, exactly five fields."""
    _rejects(set_path(v4_completed(), ("alert", key), 0.97), "Extra inputs are not permitted")
    assert list(AlertV4.model_fields) == [
        "alert_name",
        "namespace",
        "target_service",
        "symptom",
        "fired_at",
    ]


def test_the_alert_still_traces_to_the_verified_symptom() -> None:
    """Version 3's rule 4, kept: target and fired_at."""
    _rejects(set_path(v4_completed(), ("alert", "target_service"), "payment"), "differs from")
    _rejects(set_path(v4_completed(), ("alert", "fired_at"), "2026-11-19T18:00:01Z"), "fired_at")


# --- persistence (0034 §4.4 rule 5; decision 0015) ------------------------------------------------


def _windows(rec: dict, held: list[bool], ids: list[str] | None = None) -> dict:
    """Observations with the given held pattern; the window follows the held one."""
    rec = copy.deepcopy(rec)
    ids = ids or [f"w{i + 2}" for i in range(len(held))]
    base = _obs(rec)
    obs = []
    for window_id, h in zip(ids, held, strict=True):
        succeeded = 0 if h else 300
        obs.append(
            {
                **base,
                "window_id": window_id,
                "succeeded": succeeded,
                "server_error_responses": 300 - succeeded,
                "value": (300 - succeeded) / 300,
                "held": h,
            }
        )
    rec["fault_verification"]["observations"] = obs
    if rec["fault_verification_window"] is not None and any(held):
        rec["fault_verification_window"]["window_id"] = ids[held.index(True)]
    return rec


@pytest.mark.parametrize("held", [[True], [False, True], [False, False, True]])
def test_the_first_held_window_within_three_is_present(held) -> None:
    rec = _check(_windows(v4_completed(), held))
    assert rec.fault_verification.present and len(rec.fault_verification.observations) == len(held)


@pytest.mark.parametrize("held", [[False], [False, False], [False, False, False]])
def test_no_held_window_is_silent_non_injection(held) -> None:
    rec = _check(_windows(v4_silent(), held))
    assert not rec.fault_verification.present and rec.discard_reason.cause == "silent_non_injection"


PERSISTENCE_NEGATIVES = {
    "four observations": (v4_completed, [False, False, False, True], None, "at most 3|List should"),
    "held is not last": (v4_completed, [True, False], None, "not the last"),
    "two held": (v4_completed, [False, True, True], None, "2 observations held"),
    "duplicate window ids": (v4_completed, [False, True], ["w2", "w2"], "not distinct"),
    "no observation": (v4_silent, [], None, "at least 1|List should"),
}


@pytest.mark.parametrize("case", sorted(PERSISTENCE_NEGATIVES))
def test_persistence_contradictions(case) -> None:
    """0034 §10 item 9."""
    build, held, ids, match = PERSISTENCE_NEGATIVES[case]
    rec = build()
    if held:
        rec = _windows(rec, held, ids)
    else:
        rec = set_path(rec, ("fault_verification", "observations"), [])
    _rejects(rec, match)
    assert V4_VERIFY_MAX_WINDOWS == 3


def test_present_must_agree_with_held_and_reason_nullity() -> None:
    """0034 §10 items 9 and 11."""
    _rejects(set_path(v4_silent(), ("fault_verification", "present"), True), "present is True")
    _rejects(set_path(v4_completed(), ("fault_verification", "present"), False), "present is False")
    _rejects(set_path(v4_completed(), ("fault_verification", "reason"), "x"), "has no reason")
    _rejects(set_path(v4_silent(), ("fault_verification", "reason"), None), "needs its reason")
    _rejects(set_path(v4_completed(), ("fault_verified",), False), "fault_verified disagrees")


def test_an_alert_needs_a_present_fault() -> None:
    """0034 §10 item 11: an alert with present false."""
    rec = _with_counts(v4_completed(), 300, held=False)
    rec = set_path(rec, ("fault_verification", "present"), False)
    rec = set_path(rec, ("fault_verified",), False)
    rec = set_path(rec, ("fault_verification", "reason"), "absent")
    _rejects(rec, "an alert exists although the symptom was not verified to hold")


# --- the held window (0034 §4.4 rule 9) -----------------------------------------------------------


WINDOW_NEGATIVES = {
    "different window_id": (("window_id",), "w9", "matches 0 observations"),
    "not complete": (("state",), "failed", "complete|carries no success"),
    "succeeded mismatched": (("succeeded",), 1, "succeeded 1 is not the held observation's 0"),
    "size not attempts": (("size",), 299, "size 299"),
}


@pytest.mark.parametrize("case", sorted(WINDOW_NEGATIVES))
def test_window_observation_contradictions(case) -> None:
    """0034 §10 item 12."""
    path, value, match = WINDOW_NEGATIVES[case]
    rec = set_path(v4_completed(), ("fault_verification_window", *path), value)
    if path == ("succeeded",):
        rec = set_path(rec, ("fault_verification_window", "success_rate"), value / 300)
    _rejects(rec, match)


def test_succeeded_equality_replaces_version_3s_5xx_bound() -> None:
    """Version 3 accepted a window whose failed count exceeded the observation's 5xx; version
    4 requires the very same succeeded count."""
    rec = _with_counts(v4_completed(), 10, held=True)  # observation: succeeded 10
    _rejects(rec, "fault_verification_window.succeeded 0 is not the held observation's 10")


# --- discards (0034 §6, §7) -----------------------------------------------------------------------


def test_the_three_verification_outcomes_are_distinct() -> None:
    silent, unmeasurable, unattributed = (
        _check(v4_silent()),
        _check(v4_unmeasurable()),
        _check(v4_attribution_unverified()),
    )
    assert silent.fault_verification.present is False and silent.fault_verification_window is None
    assert (
        unmeasurable.fault_verification is None and unmeasurable.fault_verification_window is None
    )
    assert unattributed.fault_verification.present and unattributed.fault_verification_window
    assert (unattributed.alert, unattributed.trajectory, unattributed.model_calls) == (
        None,
        None,
        [],
    )
    assert unattributed.reset_verified is None and unattributed.discard_reason.phase == "pre_agent"
    assert CAUSE_STAGE["attribution_unverified"] is RunStage.ALERT


DISCARD_NEGATIVES = {
    "unmeasurable carrying observations": (
        v4_unmeasurable,
        lambda r: {
            **r,
            "fault_verification": v4_silent()["fault_verification"],
            "fault_verified": False,
        },
        "discarded at verify_fault_present, yet carries fault_verification",
    ),
    "silent with a held window": (
        v4_silent,
        lambda r: _with_counts(r, 0, held=True),
        "present is False but observations held",
    ),
    "silent with a fault_verification_window": (
        v4_silent,
        lambda r: {**r, "fault_verification_window": v4_completed()["fault_verification_window"]},
        "fault_verification_window without",
    ),
    "attribution_unverified outside stage alert": (
        v4_attribution_unverified,
        lambda r: set_path(r, ("discard_reason", "stage"), "postfault_snapshot"),
        "cause attribution_unverified comes only from stage alert",
    ),
    "attribution_unverified with an alert": (
        v4_attribution_unverified,
        lambda r: {**r, "alert": v4_completed()["alert"]},
        "discarded at alert, yet carries alert",
    ),
    "attribution_unverified with a trajectory": (
        v4_attribution_unverified,
        lambda r: {**r, "trajectory": [], "proposal_status": None},
        "pre-agent discard carries agent",
    ),
    "attribution_unverified with a provider attempt": (
        v4_attribution_unverified,
        lambda r: {**r, "model_calls": [PROVIDER_ERROR]},
        "model_calls is \\[\\]",
    ),
    "attribution_unverified with a reset verdict": (
        v4_attribution_unverified,
        lambda r: {**r, "reset_verified": True},
        "reset_verified is null",
    ),
    "attribution_unverified after a silent non-injection": (
        v4_silent,
        lambda r: set_path(
            set_path(r, ("discard_reason", "cause"), "attribution_unverified"),
            ("discard_reason", "stage"),
            "alert",
        ),
        "attribution_unverified needs a fault verification that held",
    ),
    "attribution_unverified without the post-fault snapshot": (
        v4_attribution_unverified,
        lambda r: {**r, "postfault_snapshot_hash": None, "postfault_settledness": None},
        "postfault_snapshot_hash from earlier stage",
    ),
    "attribution_unverified as a post-agent discard": (
        v4_attribution_unverified,
        lambda r: set_path(r, ("discard_reason", "phase"), "post_agent"),
        "is not in phase post_agent",
    ),
    "attribution_unverified on a completed run": (
        v4_completed,
        lambda r: {**r, "discard_reason": v4_attribution_unverified()["discard_reason"]},
        "discard_reason must be set exactly when discarded",
    ),
}


@pytest.mark.parametrize("case", sorted(DISCARD_NEGATIVES))
def test_discard_row_contradictions(case) -> None:
    """0034 §10 item 19."""
    build, change, match = DISCARD_NEGATIVES[case]
    _rejects(change(build()), match)


def test_attribution_unverified_is_not_a_catch_all() -> None:
    """The cause comes from one stage only: every other stage refuses it."""
    for stage in RunStage:
        if stage == RunStage.ALERT:
            continue
        rec = set_path(v4_attribution_unverified(), ("discard_reason", "stage"), stage.value)
        with pytest.raises(RecordValidationError):
            _check(rec)


# --- each replaced version-3 rule has its version-4 counterpart (0034 §2) -------------------------


def test_each_replaced_rule_has_its_version_4_counterpart() -> None:
    done = v4_completed()
    # value = 5xx / attempts is gone: a V4 value is failed/attempts even when 5xx differ.
    rec = _with_counts(done, 0, held=True)  # 5xx 0, value 1.0: V3 would say value != 5xx/att
    rec = set_path(rec, ("fault_verification_window", "succeeded"), 0)
    _check(rec)
    # ... and its counterpart fires.
    _rejects(set_path(done, ("fault_verification", "observations", 0, "value"), 0.9), "value 0.9")
    # held vs the threshold: now the V4 constant.
    _rejects(_with_counts(v4_silent(), 239, held=False), "disagrees with failed_attempt_rate")
    # the 5xx bound on the observation.
    _rejects(
        set_path(done, ("fault_verification", "observations", 0, "server_error_responses"), 301),
        "server_error_responses 301",
    )
    # the window bound -> equality.
    window = set_path(done, ("fault_verification_window", "succeeded"), 3)
    window = set_path(window, ("fault_verification_window", "success_rate"), 3 / 300)
    _rejects(window, "succeeded 3 is not")
    # the single-backend provenance rules -> list form.
    _rejects(set_path(done, ("provenance", "fault_backends"), None), "fault_backends or")
    _rejects(
        set_path(done, ("provenance", "fault_backends"), [CHAOS]), "differs from fault.backends"
    )


# --- component validators (0034 §9) and the fabricated round trip ---------------------------------


def test_components_validate_standalone() -> None:
    """M11C's qualification bundles are judged by these same rules (0033 §20.1)."""
    rec = v4_completed("network-latency")
    FaultV4.model_validate_json(json.dumps(rec["fault"]))
    FaultVerificationV4.model_validate_json(json.dumps(rec["fault_verification"]))
    AlertV4.model_validate_json(json.dumps(rec["alert"]))
    with pytest.raises(ValidationError, match="runs on backends"):
        FaultV4.model_validate_json(json.dumps({**rec["fault"], "backends": [K8S]}))
    with pytest.raises(ValidationError, match="disagrees"):
        ObservationV4.model_validate_json(
            json.dumps({**rec["fault_verification"]["observations"][0], "held": False})
        )
    with pytest.raises(ValidationError, match="WorkloadDegradation"):
        AlertV4.model_validate_json(json.dumps({**rec["alert"], "alert_name": "HighErrorRate"}))


@pytest.mark.parametrize("name", ALERT_NAME_NEGATIVES)
def test_each_component_refuses_another_alert_name_on_its_own(name) -> None:
    """The symptom and the alert are each held to the constant, standalone (no cross-field
    rule can stand in for the other's)."""
    rec = v4_completed()
    with pytest.raises(ValidationError, match="is not 'WorkloadDegradation'"):
        AlertV4.model_validate_json(json.dumps({**rec["alert"], "alert_name": name}))
    fv = rec["fault_verification"]
    with pytest.raises(ValidationError, match="is not 'WorkloadDegradation'"):
        FaultVerificationV4.model_validate_json(
            json.dumps({**fv, "symptom": {**fv["symptom"], "alert_name": name}})
        )


@pytest.mark.parametrize("expression", SYMPTOM_NEGATIVES)
def test_each_component_refuses_another_expression_on_its_own(expression) -> None:
    rec = v4_completed()
    with pytest.raises(ValidationError, match="is not 'failed_attempt_rate > 0.2 over 30s'"):
        AlertV4.model_validate_json(json.dumps({**rec["alert"], "symptom": expression}))
    fv = rec["fault_verification"]
    with pytest.raises(ValidationError, match="is not 'failed_attempt_rate > 0.2 over 30s'"):
        FaultVerificationV4.model_validate_json(
            json.dumps({**fv, "symptom": {**fv["symptom"], "expression": expression}})
        )


@pytest.mark.parametrize("fault_id", FAULT_IDS)
@pytest.mark.parametrize("form", sorted(FORMS))
def test_fabricated_v4_records_round_trip_through_version_dispatch(fault_id, form) -> None:
    """Construct, serialize, reload through dispatch, revalidate, compare. Test fixtures only:
    nothing here is connected to `safeops run`."""
    original = FORMS[form](fault_id)
    model = _check(original)
    text = model.model_dump_json()
    reloaded = validate_record_json(text)
    assert type(reloaded) is RunRecordV4 and reloaded == model
    assert json.loads(reloaded.model_dump_json()) == json.loads(text)
    # The dump carries exactly the input's keys: nothing added, nothing dropped.
    assert set(json.loads(text)) == set(original)
    assert set(json.loads(text)["fault"]) == set(original["fault"])


def test_the_attempts_constant_is_the_frozen_denominator() -> None:
    assert V4_VERIFICATION_ATTEMPTS == 300 and V4_VERIFICATION_EXPRESSION == V4_EXPR


@pytest.mark.parametrize(
    "held, ids, match",
    [
        ([True, False], ["w1", "w2"], "the held observation is not the last one measured"),
        ([False, True, True], ["w1", "w2", "w3"], "2 observations held"),
        ([False, True], ["w1", "w1"], "not distinct"),
    ],
)
def test_the_persistence_rules_hold_on_the_component_alone(held, ids, match) -> None:
    """0034 §9: FaultVerificationV4 enforces decision 0015's persistence by itself, without
    the record's window rules, so a standalone M11C bundle component is judged the same."""
    rec = _windows(v4_completed(), held, ids)
    with pytest.raises(ValidationError, match=match):
        FaultVerificationV4.model_validate_json(json.dumps(rec["fault_verification"]))
