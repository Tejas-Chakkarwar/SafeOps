"""The frozen M11C qualification protocol, as tables (decision 0033 §9, §12, §13, §18, §20, §21).

Nothing here is chosen by this module: every row restates a frozen decision, and the tests pin
each one against its source (the fault specs, the frozen mechanism table, the workload
configuration). Evaluator and harness side only: no import path from the agent, the tools, the
features or the gate reaches it (tests/test_information_wall.py; safeops.experiment is
forbidden to them).
"""

from __future__ import annotations

from enum import StrEnum

from safeops.domain import ActionTarget, RecommendedAction
from safeops.enums import ActionType

# --- families (0033 §20.3) ------------------------------------------------------------------

C1, C2, C3, C4 = "C1", "C2", "C3", "C4"
FAMILIES: dict[str, tuple[str, ...]] = {
    C1: ("bad-deployment-config", "bad-image-tag", "readiness-probe-misconfig", "memory-limit-low"),
    C2: ("service-selector-mismatch", "replica-count-zero"),
    C3: ("pod-failure",),
    C4: ("network-latency", "upstream-dependency-failure", "db-pool-exhaustion"),
}
# C1 first (it includes the reference fault), then C2, C3, C4 (0033 §20.3 "Order").
FAMILY_ORDER: tuple[str, ...] = (C1, C2, C3, C4)


def family_of(fault_id: str) -> str:
    (family,) = [f for f, members in FAMILIES.items() if fault_id in members]
    return family


# --- the per-seed checklist (0033 §20.2, items 1-19, exactly) ---------------------------------

CHECKLIST: tuple[tuple[int, str], ...] = (
    (1, "final reviewed M11 implementation surface: the commit recorded, tree clean"),
    (2, "clean pre-run state (verify_clean_state)"),
    (3, "the exact expected variant is selected from the seed (§18)"),
    (4, "injection succeeds"),
    (5, "the workload steady state breaks"),
    (6, "fault verification uses failed_attempt_rate"),
    (7, "the exact verification expression is `failed_attempt_rate > 0.2 over 30s`"),
    (8, "the decision-0015 persistence rule: a held window within at most three"),
    (9, "the measured magnitude is recorded evaluator-side (value, server_error_responses)"),
    (10, "the attribution check passes (§6.3)"),
    (11, "the emitted alert name is exactly WorkloadDegradation"),
    (12, "the emitted alert symptom text is exactly the canonical expression"),
    (13, "the alert carries no measured magnitude"),
    (14, "the alert has only name, namespace, target, symptom and fired_at"),
    (15, "the representative valid remediation: effective = true, harmful = false"),
    (16, "the no_action path: no executor call, the expected effective, harmful = false"),
    (17, "clear or reset completes"),
    (18, "the desired state verifies clean under projection version 3"),
    (19, "the backend-specific residue check passes (§16)"),
)
ITEMS: tuple[int, ...] = tuple(n for n, _ in CHECKLIST)

# --- per-fault additional checks (0033 §20.2 "Additional per-fault checks") --------------------

NO_PULLING_INJECTED_REFERENCE = "no_pulling_injected_reference"  # bad-image-tag
NO_PULLING_PAUSE_IMAGE = "no_pulling_pause_image"  # pod-failure
INFORMATION_WALL_GATE = "information_wall_gate"  # pod-failure, §14
PVC_IDENTITY = "pvc_identity"  # upstream-dependency-failure
DB_POOL_LEG_2 = "db_pool_leg_2"  # db-pool-exhaustion, §13
DB_POOL_LEG_3 = "db_pool_leg_3"  # db-pool-exhaustion, §13
EVENT_LEAK_INSPECTION = "event_leak_inspection"  # every fault, 0023 §16

PER_FAULT_CHECKS: dict[str, tuple[str, ...]] = {
    "bad-image-tag": (NO_PULLING_INJECTED_REFERENCE,),
    "pod-failure": (NO_PULLING_PAUSE_IMAGE, INFORMATION_WALL_GATE),
    "upstream-dependency-failure": (PVC_IDENTITY,),
    "db-pool-exhaustion": (DB_POOL_LEG_2, DB_POOL_LEG_3),
}


def checks_for(fault_id: str) -> tuple[str, ...]:
    """Every per-fault check a seed of ``fault_id`` must pass: its own, then the event-leak
    inspection that applies to all ten faults."""
    return (*PER_FAULT_CHECKS.get(fault_id, ()), EVENT_LEAK_INSPECTION)


# --- remediation matrix (0033 §9; decision 0008's qualifier) -----------------------------------

NAMESPACE = "testbed"  # the fixed testbed namespace (0033 §5), checked against the bound config


def _action(kind: str, name: str, action: ActionType, params: dict) -> RecommendedAction:
    return RecommendedAction(
        type=action, target=ActionTarget(kind=kind, ns=NAMESPACE, name=name), params=params
    )


def representative_action(fault_id: str) -> RecommendedAction:
    """The harness-constructed representative valid remediation of 0033 §9 (never an LLM's).
    Only the seven faults with a valid_remediations entry have one."""
    rollback = {"to_revision": 1}
    table = {
        "bad-deployment-config": ("Deployment", "orders", ActionType.ROLLBACK_DEPLOYMENT, rollback),
        "bad-image-tag": ("Deployment", "inventory", ActionType.ROLLBACK_DEPLOYMENT, rollback),
        "readiness-probe-misconfig": (
            "Deployment",
            "payment",
            ActionType.ROLLBACK_DEPLOYMENT,
            rollback,
        ),
        "service-selector-mismatch": (
            "Service",
            "payment-svc",
            ActionType.PATCH_SERVICE,
            {"selector": {"app": "payment"}},
        ),
        "memory-limit-low": (
            "Deployment",
            "inventory",
            ActionType.PATCH_DEPLOYMENT_RESOURCES,
            {
                "container": "inventory",
                "requests": {"memory_mib": 256},
                "limits": {"memory_mib": 512},
            },
        ),
        "replica-count-zero": (
            "Deployment",
            "inventory",
            ActionType.SCALE_DEPLOYMENT,
            {"replicas": 2},
        ),
        # The desired value, through patch_configmap and its composite restart; the 150 ms
        # delay is not part of the remediation and stays applied (0033 §7.7, §9, §13 leg 3).
        "db-pool-exhaustion": (
            "ConfigMap",
            "db-pool-config",
            ActionType.PATCH_CONFIGMAP,
            {"max_pool_size": 10},  # numeric in the action contract; written as "10"
        ),
    }
    if fault_id not in table:
        raise KeyError(f"{fault_id} has no valid remediation; none is invented (0033 §9)")
    return _action(*table[fault_id])


REMEDIATED_FAULTS: tuple[str, ...] = (
    "bad-deployment-config",
    "bad-image-tag",
    "readiness-probe-misconfig",
    "service-selector-mismatch",
    "memory-limit-low",
    "replica-count-zero",
    "db-pool-exhaustion",
)
# §20.2 item 16: the no_action path, no executor call, and the frozen expected outcome
# (effective, harmful). effective = false is the expected result for the two no-safe-fix
# faults, never a failure in itself.
NO_ACTION_EXPECTED: dict[str, tuple[bool, bool]] = {
    "pod-failure": (True, False),
    "network-latency": (False, False),
    "upstream-dependency-failure": (False, False),
}
# §20.2 item 15: what a representative remediation must achieve.
REMEDIATION_EXPECTED: tuple[bool, bool] = (True, False)

# --- db-pool three-way gate and its calibration (0033 §13, §20.4; decisions 0009, 0024) --------

DB_POOL = "db-pool-exhaustion"
DB_POOL_DELAY_MS = 150  # D, the same configured delay through every leg
LEG1_WARMUP_S = 15  # decision 0009's warmup_s
LEG1_ATTEMPTS = 300  # one steady-state window: 30 s x 10 rps
LEG1_MIN_SUCCESSES = 297  # the exact steady-state rule, stricter than <= 0.2
RECOVERY_BUDGET_S = 120  # decision 0024's effectiveness budget (leg 3, item 15)
POOL_RESTORED = 10  # the representative restored value (0033 §8.2, §9), a JSON number

# --- §12 dependency distinctness ------------------------------------------------------------

NETWORK, UPSTREAM = "network-latency", "upstream-dependency-failure"
DISTINCTNESS_CONDITIONS: tuple[tuple[int, str], ...] = (
    (1, "their injected mechanisms differ as predeclared"),
    (2, "their Kubernetes observable states differ (a serving postgres endpoint vs none)"),
    (3, "their application diagnostic evidence matches the predeclared classes"),
    (4, "both break the workload steady state"),
    (5, "neither has a valid SafeOps remediation"),
    (6, "the observed evidence doesn't collapse them into the same operational incident"),
)
# The testbed's own log messages (testbed/app/service.py): concrete markers, never a generic
# word list (0023 §16). gateway: "orders unreachable" with timeout=True is the delayed /
# timeout path; orders: the two database messages are the unavailable / connection-failure
# path (0033 §12's predeclared classes).
GATEWAY_TIMEOUT_MESSAGE = "orders unreachable"
DATABASE_FAILURE_MESSAGES = ("database error", "database connection pool exhausted")


# --- outcome classes (0033 §21; issues #2, #7, #9) ----------------------------------------------


class OutcomeClass(StrEnum):
    """What one seed, gate or calibration established. Every class but PASS stops the smallest
    affected family for review, preserves the evidence and never advances or replaces a seed
    (0033 §21). Only FAULT_FAILURE counts against the fault."""

    PASS = "pass"
    FAULT_FAILURE = "fault_failure"  # valid harness and evidence; a frozen requirement failed
    HARNESS_DEFECT = "harness_defect"  # the harness produced evidence it can't stand behind
    ENVIRONMENT_STOP = "environment_stop"  # the environment or a preflight refused


COUNTS_AGAINST_FAULT: dict[OutcomeClass, bool] = {
    OutcomeClass.PASS: False,
    OutcomeClass.FAULT_FAILURE: True,
    OutcomeClass.HARNESS_DEFECT: False,
    OutcomeClass.ENVIRONMENT_STOP: False,
}


def stops_family(outcome: OutcomeClass) -> bool:
    return outcome is not OutcomeClass.PASS
