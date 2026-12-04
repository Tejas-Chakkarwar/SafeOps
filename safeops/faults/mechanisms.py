"""The frozen Milestone 11 injection mechanisms (decision 0033 §2, §7, §10, §11, §15.3, §18,
§19.2, §A2; record shapes: decision 0034 §3).

One table, :data:`MECHANISMS`, states for each of the ten adopted actions everything 0033
freezes about it: the fault it serves, the backends that run it, the exact target, the
fault-local rollout override, the declared alert target and attribution condition, the
evaluator's ``affected_service`` and the variants with their ids and values. The fault-spec
loader refuses a spec that differs from it, and every backend checks its input against it
again before any Kubernetes or Chaos Mesh contact (application-level containment: RBAC can't
restrict a name or a value). Nothing here is read from YAML, and no field takes a free-form
patch, command or shell fragment.

Changing a value here is a change to the frozen catalog: it needs a dated amendment to 0033
and a requalification (0033 §21), never a silent edit.

Evaluator ground truth, behind the information wall (decision 0004): no agent, extractor or
gate module may import it. Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, fields

# The fixed testbed namespace (0033 §5, §15.3; config/cluster.yaml's `namespace`). Every
# mechanism writes only here.
FROZEN_NAMESPACE = "testbed"

KUBERNETES_API = "kubernetes-api"
CHAOS_MESH = "chaos-mesh"
RECREATE = "Recreate"

# Frozen pre-states a mechanism requires before it writes (0033 §7.6, §7.7, §7.10). A current
# value that differs is refused: it is either a no-op or a testbed that isn't in its desired
# state.
INVENTORY_REPLICAS_HEALTHY = 2  # replica-count-zero: 2 -> 0 (0033 §7.6)
POSTGRES_REPLICAS_HEALTHY = 1  # upstream-dependency-failure: 1 -> 0 (0033 §7.10, §15.3)
DB_POOL_HEALTHY = "10"  # db-pool-exhaustion: "10" -> "1", compared as strings (0033 §7.7)

# Chaos object names (0033 §14): a fixed prefix plus the first 12 hex characters of
# sha256(run_id). The prefix is an M11B-3 implementation detail (0033 names none): neutral, one
# constant for every Chaos kind and fault, naming no fault, variant, mechanism, backend,
# service or target.
CHAOS_NAME_PREFIX = "safeops-run-"
CHAOS_NAME_HASH_CHARS = 12


def chaos_object_name(run_id: str) -> str:
    """The neutral name of the run's Chaos object: derived from the run id alone, so it
    carries no fault or variant identity (0033 §14, §17)."""
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("a Chaos object name is derived from a non-empty run id")
    digest = hashlib.sha256(run_id.encode()).hexdigest()
    return CHAOS_NAME_PREFIX + digest[:CHAOS_NAME_HASH_CHARS]


# --- variants: one shape per mechanism, field names as decision 0034 §3.2 names them --------


@dataclass(frozen=True)
class Variant:
    """set_container_env (bad-deployment-config): one plain env value (decision 0015)."""

    env: str
    value: str


@dataclass(frozen=True)
class ImageVariant:
    """set_container_image (bad-image-tag): the container image reference (0033 §11)."""

    image: str


@dataclass(frozen=True)
class ProbeVariant:
    """set_readiness_probe: readinessProbe.httpGet's path and port (0033 §7.3). The port is
    a number or a named port, never a numeric string."""

    path: str
    port: int | str


@dataclass(frozen=True)
class MemoryVariant:
    """set_container_memory: requests.memory and limits.memory, together (decision 0011)."""

    memory_mib: int


@dataclass(frozen=True)
class ReplicasVariant:
    """set_deployment_replicas (replica-count-zero)."""

    replicas: int


@dataclass(frozen=True)
class SelectorVariant:
    """set_service_selector: the selector is exactly {app: <app>} (0033 §7.4)."""

    app: str


@dataclass(frozen=True)
class PoolDelayVariant:
    """set_configmap_key_with_postgres_delay (db-pool-exhaustion, 0033 §7.7)."""

    max_pool_size: int
    delay_ms: int


@dataclass(frozen=True)
class PodFailureVariant:
    """pod_failure: PodChaos pod-failure for a fixed duration (0033 §7.8)."""

    duration_s: int


@dataclass(frozen=True)
class NetworkDelayVariant:
    """postgres_network_delay (network-latency): NetworkChaos delay, no duration (0033 §7.9)."""

    delay_ms: int


@dataclass(frozen=True)
class PostgresReplicasVariant:
    """set_postgres_replicas (upstream-dependency-failure): exactly 0 (0033 §15.3)."""

    replicas: int


VariantT = (
    Variant
    | ImageVariant
    | ProbeVariant
    | MemoryVariant
    | ReplicasVariant
    | SelectorVariant
    | PoolDelayVariant
    | PodFailureVariant
    | NetworkDelayVariant
    | PostgresReplicasVariant
)


def variant_params(variant) -> dict:
    """The variant's parameters by name, as decision 0034 §3.2 records them (without the
    ``mechanism`` discriminator, which is the action)."""
    return {f.name: getattr(variant, f.name) for f in fields(variant)}


def mechanism_of(variant) -> str:
    """The action whose frozen variant shape ``variant`` has, by its exact type: the record's
    ``mechanism`` discriminator (0034 §3.2), taken from what was injected. Each of the ten
    actions has its own shape, so the type names exactly one."""
    matches = [a for a, m in MECHANISMS.items() if type(variant) is m.variant_type]
    if len(matches) != 1:
        raise ValueError(f"{variant!r} is not the variant shape of exactly one mechanism")
    return matches[0]


# --- targets ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """What a mechanism writes, as the spec declares it. ``container`` for Deployment
    template mechanisms; ``field`` for the two replica mechanisms; ``key`` and ``restart`` for
    the ConfigMap; ``app`` for the pods a Chaos object selects (by ``app=<app>``)."""

    kind: str
    name: str | None = None
    container: str | None = None
    field: str | None = None
    key: str | None = None
    restart: str | None = None
    app: str | None = None

    def declared(self) -> dict:
        return {f.name: getattr(self, f.name) for f in fields(self) if getattr(self, f.name)}


@dataclass(frozen=True)
class Mechanism:
    """Everything 0033 freezes about one action."""

    action: str
    fault_id: str
    backends: tuple[str, ...]  # sorted by name (0034 §3.1)
    target: Target
    strategy: str | None  # the fault-local rollout override (0033 §10); None = untouched
    target_service: str  # the alert target, predeclared (0033 §6)
    attribution: str  # exactly one of A1-A4 (0033 §6.3)
    affected_service: str  # evaluator only (0033 §7)
    variant_type: type
    variants: tuple[tuple[str, object], ...]  # (variant_id, variant), in index order (§18)


def _m(action, fault_id, backends, target, strategy, alert, cond, affected, vtype, variants):
    return Mechanism(
        action,
        fault_id,
        tuple(sorted(backends)),
        target,
        strategy,
        alert,
        cond,
        affected,
        vtype,
        tuple(variants),
    )


_K8S, _CHAOS = (KUBERNETES_API,), (CHAOS_MESH,)

MECHANISMS: dict[str, Mechanism] = {
    m.action: m
    for m in (
        _m(
            "set_container_env",
            "bad-deployment-config",
            _K8S,
            Target("Deployment", "orders", container="orders"),
            None,
            "orders",
            "A2",
            "orders",
            Variant,
            [
                ("payment-url-host-typo", Variant("PAYMENT_URL", "http://payments-svc:8080")),
                ("payment-url-wrong-service", Variant("PAYMENT_URL", "http://inventory-svc:8080")),
                ("inventory-url-host-typo", Variant("INVENTORY_URL", "http://inventroy-svc:8080")),
                (
                    "inventory-url-wrong-path",
                    Variant("INVENTORY_URL", "http://inventory-svc:8080/v2"),
                ),
            ],
        ),
        _m(
            "set_container_image",
            "bad-image-tag",
            _K8S,
            Target("Deployment", "inventory", container="inventory"),
            RECREATE,
            "inventory",
            "A1",
            "inventory",
            ImageVariant,
            [
                ("unloaded-floating-tag", ImageVariant("safeops-testbed:latest")),
                ("unloaded-pinned-tag", ImageVariant("safeops-testbed:7c41d09e3a58")),
            ],
        ),
        _m(
            "set_readiness_probe",
            "readiness-probe-misconfig",
            _K8S,
            Target("Deployment", "payment", container="payment"),
            RECREATE,
            "payment",
            "A1",
            "payment",
            ProbeVariant,
            [
                ("probe-wrong-path", ProbeVariant("/ready", "http")),
                ("probe-wrong-port", ProbeVariant("/readyz", 8081)),
            ],
        ),
        _m(
            "set_service_selector",
            "service-selector-mismatch",
            _K8S,
            Target("Service", "payment-svc"),
            None,
            "payment",
            "A1",
            "payment",
            SelectorVariant,
            [
                ("selector-transposed", SelectorVariant("paymnet")),
                ("selector-plural", SelectorVariant("payments")),
            ],
        ),
        _m(
            "set_container_memory",
            "memory-limit-low",
            _K8S,
            Target("Deployment", "inventory", container="inventory"),
            RECREATE,
            "inventory",
            "A1",
            "inventory",
            MemoryVariant,
            [("memory-32mi", MemoryVariant(32)), ("memory-48mi", MemoryVariant(48))],
        ),
        _m(
            "set_deployment_replicas",
            "replica-count-zero",
            _K8S,
            Target("Deployment", "inventory", field="spec.replicas"),
            None,
            "inventory",
            "A1",
            "inventory",
            ReplicasVariant,
            [("replicas-zero", ReplicasVariant(0))],
        ),
        _m(
            "set_configmap_key_with_postgres_delay",
            "db-pool-exhaustion",
            _K8S + _CHAOS,
            Target(
                "ConfigMap", "db-pool-config", key="max_pool_size", restart="orders", app="postgres"
            ),
            None,
            "orders",
            "A2",
            "orders",
            PoolDelayVariant,
            [("pool-one-postgres-delay-150ms", PoolDelayVariant(1, 150))],
        ),
        _m(
            "pod_failure",
            "pod-failure",
            _CHAOS,
            Target("Pod", app="payment"),
            None,
            "payment",
            "A1",
            "payment",
            PodFailureVariant,
            [("all-pods-120s", PodFailureVariant(120))],
        ),
        _m(
            "postgres_network_delay",
            "network-latency",
            _CHAOS,
            Target("Pod", app="postgres"),
            None,
            "orders",
            "A4",
            "postgres",
            NetworkDelayVariant,
            [("postgres-delay-450ms", NetworkDelayVariant(450))],
        ),
        _m(
            "set_postgres_replicas",
            "upstream-dependency-failure",
            _K8S,
            Target("StatefulSet", "postgres", field="spec.replicas"),
            None,
            "orders",
            "A3",
            "postgres",
            PostgresReplicasVariant,
            [("postgres-replicas-zero", PostgresReplicasVariant(0))],
        ),
    )
}

# The three faults whose injection also sets Recreate, in the same write (0033 §10 rule 1).
RECREATE_ACTIONS = frozenset(a for a, m in MECHANISMS.items() if m.strategy == RECREATE)
