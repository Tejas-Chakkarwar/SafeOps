"""Milestone 11B-1 test fixtures: the frozen M11 catalog identity and fabricated V4 records.

Test data only. These are NOT fault specs: the ten production specs arrive in M11B-3. The
table is decision 0033 §2, §6.4 and §18 as frozen (fault id, alert target, declared
attribution condition, mechanism, backends and the variants with their ids), so the shared
core can be tested against every catalog entry before any spec exists.

Fabricated version-4 records are built from the golden version-3 records in
tests/fixtures/records_v3 (written by the 494e432 offline runner), changed only where
decision 0034 changes the record. No provider, no cluster.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"
CHAOS_MESH_VERSION = "2.8.8"  # config/cluster.yaml's chart version (0034 §3.3)
K8S = {"name": "kubernetes-api", "version": None}
CHAOS = {"name": "chaos-mesh", "version": CHAOS_MESH_VERSION}

# fault_id -> (alert target, attribution condition, backends, [(variant_id, variant)]).
CATALOG: dict[str, tuple[str, str, list[dict], list[tuple[str, dict]]]] = {
    "bad-deployment-config": (
        "orders",
        "A2",
        [K8S],
        [
            (
                "payment-url-host-typo",
                {
                    "mechanism": "set_container_env",
                    "env": "PAYMENT_URL",
                    "value": "http://payments-svc:8080",
                },
            ),
            (
                "payment-url-wrong-service",
                {
                    "mechanism": "set_container_env",
                    "env": "PAYMENT_URL",
                    "value": "http://inventory-svc:8080",
                },
            ),
            (
                "inventory-url-host-typo",
                {
                    "mechanism": "set_container_env",
                    "env": "INVENTORY_URL",
                    "value": "http://inventroy-svc:8080",
                },
            ),
            (
                "inventory-url-wrong-path",
                {
                    "mechanism": "set_container_env",
                    "env": "INVENTORY_URL",
                    "value": "http://inventory-svc:8080/v2",
                },
            ),
        ],
    ),
    "bad-image-tag": (
        "inventory",
        "A1",
        [K8S],
        [
            (
                "unloaded-floating-tag",
                {"mechanism": "set_container_image", "image": "safeops-testbed:latest"},
            ),
            (
                "unloaded-pinned-tag",
                {"mechanism": "set_container_image", "image": "safeops-testbed:7c41d09e3a58"},
            ),
        ],
    ),
    "readiness-probe-misconfig": (
        "payment",
        "A1",
        [K8S],
        [
            (
                "probe-wrong-path",
                {"mechanism": "set_readiness_probe", "path": "/ready", "port": "http"},
            ),
            (
                "probe-wrong-port",
                {"mechanism": "set_readiness_probe", "path": "/readyz", "port": 8081},
            ),
        ],
    ),
    "service-selector-mismatch": (
        "payment",
        "A1",
        [K8S],
        [
            ("selector-transposed", {"mechanism": "set_service_selector", "app": "paymnet"}),
            ("selector-plural", {"mechanism": "set_service_selector", "app": "payments"}),
        ],
    ),
    "memory-limit-low": (
        "inventory",
        "A1",
        [K8S],
        [
            ("memory-32mi", {"mechanism": "set_container_memory", "memory_mib": 32}),
            ("memory-48mi", {"mechanism": "set_container_memory", "memory_mib": 48}),
        ],
    ),
    "replica-count-zero": (
        "inventory",
        "A1",
        [K8S],
        [("replicas-zero", {"mechanism": "set_deployment_replicas", "replicas": 0})],
    ),
    "db-pool-exhaustion": (
        "orders",
        "A2",
        [CHAOS, K8S],
        [
            (
                "pool-one-postgres-delay-150ms",
                {
                    "mechanism": "set_configmap_key_with_postgres_delay",
                    "max_pool_size": 1,
                    "delay_ms": 150,
                },
            )
        ],
    ),
    "pod-failure": (
        "payment",
        "A1",
        [CHAOS],
        [("all-pods-120s", {"mechanism": "pod_failure", "duration_s": 120})],
    ),
    "network-latency": (
        "orders",
        "A4",
        [CHAOS],
        [("postgres-delay-450ms", {"mechanism": "postgres_network_delay", "delay_ms": 450})],
    ),
    "upstream-dependency-failure": (
        "orders",
        "A3",
        [K8S],
        [("postgres-replicas-zero", {"mechanism": "set_postgres_replicas", "replicas": 0})],
    ),
}
FAULT_IDS = tuple(CATALOG)
# 0033 §18's seeds and seed -> variant mapping, by variant count.
FROZEN_SEEDS = {
    1: ((0, 1, 2, 3, 4), (0, 0, 0, 0, 0)),
    2: ((0, 1, 2, 3, 4), (1, 0, 1, 0, 0)),
    4: ((0, 1, 5, 7, 2), (3, 0, 2, 1, 3)),
}

V4_ALERT = "WorkloadDegradation"
V4_EXPR = "failed_attempt_rate > 0.2 over 30s"


def golden_v3(stem: str) -> dict:
    return json.loads((FIXTURES / "records_v3" / f"{stem}.json").read_text())


def set_path(rec: dict, path: tuple, value) -> dict:
    rec = copy.deepcopy(rec)
    target = rec
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return rec


def drop_path(rec: dict, path: tuple) -> dict:
    rec = copy.deepcopy(rec)
    target = rec
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    return rec


def _v4_common(rec: dict, fault_id: str, variant_index: int) -> dict:
    target, _, backends, variants = CATALOG[fault_id]
    variant_id, variant = variants[variant_index]
    rec = copy.deepcopy(rec)
    rec["schema_version"] = 4
    rec["unit"]["fault_id"] = fault_id
    pv = rec["provenance"]
    pv["fault_backends"] = copy.deepcopy(backends)
    del pv["fault_backend"]
    # ProvenanceV4 keeps version 3's field order, with fault_backends in fault_backend's place.
    rec["fault"] = {
        "variant_index": variant_index,
        "variant_id": variant_id,
        "variant": copy.deepcopy(variant),
        "injected_at": rec["fault"]["injected_at"],
        "backends": copy.deepcopy(backends),
    }
    fv = rec["fault_verification"]
    fv["symptom"] = {"alert_name": V4_ALERT, "target_service": target, "expression": V4_EXPR}
    for o in fv["observations"]:
        # Version 3's golden counts: every failure was a 5xx, so succeeded = attempts - 5xx.
        o["succeeded"] = o["attempts"] - o["server_error_responses"]
        o["value"] = (o["attempts"] - o["succeeded"]) / o["attempts"]
    return rec


def v4_completed(fault_id: str = "bad-deployment-config", variant_index: int = 0) -> dict:
    """A completed version-4 run: the golden V3 completed run, in version-4 form."""
    rec = _v4_common(golden_v3("completed"), fault_id, variant_index)
    target = CATALOG[fault_id][0]
    rec["alert"] = {**rec["alert"], "alert_name": V4_ALERT, "symptom": V4_EXPR}
    rec["alert"]["target_service"] = target
    return rec


def v4_silent(fault_id: str = "bad-deployment-config", variant_index: int = 0) -> dict:
    """0034 §7 row 1: silent non-injection at fault_present."""
    return _v4_common(golden_v3("silent_non_injection"), fault_id, variant_index)


def v4_unmeasurable(fault_id: str = "bad-deployment-config", variant_index: int = 0) -> dict:
    """0034 §7 row 2: a window couldn't be measured; no fault_verification at all."""
    rec = v4_silent(fault_id, variant_index)
    rec["fault_verification"] = None
    rec["fault_verified"] = None
    rec["discard_reason"] = {
        "stage": "verify_fault_present",
        "phase": "pre_agent",
        "cause": "detection_unmeasurable",
        "error": "FaultVerificationFailed: detection window wX not measured (failed)",
    }
    return rec


def v4_attribution_unverified(
    fault_id: str = "bad-deployment-config", variant_index: int = 0
) -> dict:
    """0034 §7 row 3: the fault held, the attribution check failed, before any alert."""
    done = v4_completed(fault_id, variant_index)
    rec = v4_silent(fault_id, variant_index)
    for key in (
        "fault_verification",
        "fault_verified",
        "fault_verification_window",
        "postfault_snapshot_hash",
        "postfault_settledness",
    ):
        rec[key] = copy.deepcopy(done[key])
    rec["discard_reason"] = {
        "stage": "alert",
        "phase": "pre_agent",
        "cause": "attribution_unverified",
        "error": "A1: inventory still has 2 ready endpoint(s)",
    }
    return rec
