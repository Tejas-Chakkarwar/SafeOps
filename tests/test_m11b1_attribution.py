"""Milestone 11B-1: the predeclared-target attribution verifier (decision 0033 §6.3).

Fabricated canonical snapshots over the real frozen topology. The verifier checks a claim the
fault spec declares (target + one of A1-A4) together with the path condition P. It never
discovers or chooses a target, so nothing here tests discovery.

The spec-time structural check (declared condition consistent with the injection) needs the
real M11 fault specs and is M11B-3; the runner placement (stage alert, before build_alert)
and the attribution_unverified discard it produces are M11B-3/M11B-4.
"""

from __future__ import annotations

import copy
import dataclasses

import pytest

from safeops.context import Alert, IncidentRuntimeContext
from safeops.domain import MAX_DISCARD_ERROR
from safeops.environment.snapshot import Snapshot
from safeops.faults.alerts import AlertGenerator
from safeops.faults.attribution import (
    ATTRIBUTION_UNVERIFIED,
    CONDITIONS,
    VERIFIED,
    AttributionOutcome,
    InjectionEvidence,
    verify_attribution,
)
from safeops.topology import load_topology
from tests.m11b1_fixtures import CATALOG, FAULT_IDS

TOPOLOGY = load_topology()
NO_DELAY = InjectionEvidence()
DELAY_ON_POSTGRES = InjectionEvidence(frozenset({"postgres"}))


def _service(ready: int) -> dict:
    return {
        "selector": {},
        "ports": [],
        "type": "ClusterIP",
        "headless": False,
        "ready_endpoint_count": ready,
        "endpoint_owner_services": [],
    }


def healthy() -> Snapshot:
    """Every topology object, healthy: two ready endpoints per app Service, one for postgres."""
    res: dict = {}
    for name, spec in TOPOLOGY.resources.items():
        if spec.kind == "Deployment":
            res[(spec.kind, name)] = {"replicas": 2, "containers": [{"name": name, "env": []}]}
        elif spec.kind == "Service":
            res[(spec.kind, name)] = _service(1 if spec.owner == "postgres" else 2)
        elif spec.kind == "ConfigMap":
            res[(spec.kind, name)] = {"sha256": "x", "missing_approved_keys": [], "numeric": {}}
        elif spec.kind == "StatefulSet":
            res[(spec.kind, name)] = {"replicas": 1}
        else:
            res[(spec.kind, name)] = {"bound": True}
    return Snapshot(res)


def changed(base: Snapshot, **edits) -> Snapshot:
    """``Kind__name={field: value}`` edits on a copy (dashes in names as underscores)."""
    res = copy.deepcopy(base.resources)
    for key, fields in edits.items():
        kind, name = key.split("__")
        name = name.replace("_", "-")
        if fields is None:
            res.pop((kind, name))
        else:
            res[(kind, name)] = {**res[(kind, name)], **fields}
    return Snapshot(res)


def check(target, condition, post, pre=None, injection=NO_DELAY) -> AttributionOutcome:
    return verify_attribution(target, condition, pre or healthy(), post, TOPOLOGY, injection)


PRE = healthy()
# The post-fault state each frozen fault is expected to settle in (0033 §6.4), fabricated.
SCENARIOS = {
    "bad-deployment-config": changed(
        PRE, Deployment__orders={"containers": [{"name": "orders", "env": ["INVENTORY_URL=x"]}]}
    ),
    "bad-image-tag": changed(
        PRE,
        Deployment__inventory={"containers": [{"name": "inventory", "image": "x"}]},
        Service__inventory_svc={"ready_endpoint_count": 0},
    ),
    "readiness-probe-misconfig": changed(
        PRE,
        Deployment__payment={"containers": [{"name": "payment", "probe": "/ready"}]},
        Service__payment_svc={"ready_endpoint_count": 0},
    ),
    "service-selector-mismatch": changed(
        PRE, Service__payment_svc={"selector": {"app": "paymnet"}, "ready_endpoint_count": 0}
    ),
    "memory-limit-low": changed(
        PRE,
        Deployment__inventory={"containers": [{"name": "inventory", "mem": 32}]},
        Service__inventory_svc={"ready_endpoint_count": 0},
    ),
    "replica-count-zero": changed(
        PRE,
        Deployment__inventory={"replicas": 0},
        Service__inventory_svc={"ready_endpoint_count": 0},
    ),
    "db-pool-exhaustion": changed(PRE, ConfigMap__db_pool_config={"numeric": {"max_pool_size": 1}}),
    "pod-failure": changed(PRE, Service__payment_svc={"ready_endpoint_count": 0}),
    "network-latency": PRE,
    "upstream-dependency-failure": changed(
        PRE,
        StatefulSet__postgres={"replicas": 0},
        Service__postgres_svc={"ready_endpoint_count": 0},
    ),
}
INJECTION = {f: (DELAY_ON_POSTGRES if f == "network-latency" else NO_DELAY) for f in FAULT_IDS}


@pytest.mark.parametrize("fault_id", FAULT_IDS)
def test_each_frozen_fault_verifies_its_declared_claim(fault_id) -> None:
    target, condition, _, _ = CATALOG[fault_id]
    out = check(target, condition, SCENARIOS[fault_id], injection=INJECTION[fault_id])
    assert out.status == VERIFIED and out.verified, out.detail
    assert out.condition == condition


# The one place two conditions hold on a frozen scenario. A2 constrains only changed
# MANAGEABLE resources (0033 §6.3), and postgres is not manageable, so a postgres scale-down
# also satisfies A2 for orders. The verified claim, "orders is the alert target", is equally
# true either way (§6.1: postgres is never a target), so this is not a mis-attribution. The
# verifier checks the one declared condition; it is not a classifier between conditions.
ALSO_HOLDS = {("upstream-dependency-failure", "A2")}


@pytest.mark.parametrize("fault_id", FAULT_IDS)
@pytest.mark.parametrize("other", CONDITIONS)
def test_a_wrongly_declared_condition_is_not_verified(fault_id, other) -> None:
    """Only the declared condition is checked. On the frozen scenarios every other condition
    fails, except the one overlap above."""
    target, condition, _, _ = CATALOG[fault_id]
    if other == condition:
        return
    out = check(target, other, SCENARIOS[fault_id], injection=INJECTION[fault_id])
    expected = VERIFIED if (fault_id, other) in ALSO_HOLDS else ATTRIBUTION_UNVERIFIED
    assert out.status == expected, (fault_id, other, out.detail)


def test_the_outcome_is_never_a_target() -> None:
    assert {f.name for f in dataclasses.fields(AttributionOutcome)} == {
        "status",
        "condition",
        "detail",
    }


# --- A1 ------------------------------------------------------------------------------------------


def test_a1_passes_when_the_targets_endpoints_are_lost() -> None:
    assert check("inventory", "A1", SCENARIOS["replica-count-zero"]).verified


def test_a1_fails_while_the_target_still_serves() -> None:
    out = check("inventory", "A1", PRE)
    assert out.status == ATTRIBUTION_UNVERIFIED and "A1: inventory still has 2" in out.detail


# --- A2 ------------------------------------------------------------------------------------------


def test_a2_passes_for_a_target_owned_change() -> None:
    assert check("orders", "A2", SCENARIOS["db-pool-exhaustion"]).verified


def test_a2_fails_when_nothing_changed() -> None:
    assert "don't differ" in check("orders", "A2", PRE).detail


def test_a2_fails_when_another_services_resource_changed() -> None:
    post = changed(SCENARIOS["bad-deployment-config"], Deployment__payment={"replicas": 3})
    out = check("orders", "A2", post)
    assert (
        not out.verified
        and "Deployment/payment" in out.detail
        and "not owned by orders" in out.detail
    )


def test_a2_fails_when_the_target_has_no_endpoint() -> None:
    post = changed(
        SCENARIOS["bad-deployment-config"], Service__orders_svc={"ready_endpoint_count": 0}
    )
    assert "A2: orders has no ready endpoint" in check("orders", "A2", post).detail


def test_a2_ignores_changes_to_non_manageable_resources() -> None:
    """Only changed MANAGEABLE resources must be the target's (0033 §6.3, A2)."""
    post = changed(
        SCENARIOS["bad-deployment-config"], PersistentVolumeClaim__data_postgres_0={"bound": False}
    )
    assert check("orders", "A2", post).verified


def test_a2_fails_closed_on_an_unmapped_change() -> None:
    post = Snapshot({**SCENARIOS["bad-deployment-config"].resources, ("ConfigMap", "rogue"): {}})
    assert "not in the ownership map" in check("orders", "A2", post).detail


# --- A3 ------------------------------------------------------------------------------------------


def test_a3_passes_when_the_stateful_dependency_is_gone() -> None:
    assert check("orders", "A3", SCENARIOS["upstream-dependency-failure"]).verified


def test_a3_fails_while_the_dependency_serves() -> None:
    assert "A3: postgres still has 1" in check("orders", "A3", PRE).detail


def test_a3_fails_when_the_target_itself_is_down() -> None:
    post = changed(
        SCENARIOS["upstream-dependency-failure"], Service__orders_svc={"ready_endpoint_count": 0}
    )
    assert "A3: orders has no ready endpoint" in check("orders", "A3", post).detail


def test_a3_and_a4_need_a_stateful_dependency() -> None:
    for condition in ("A3", "A4"):
        out = check("payment", condition, PRE, injection=DELAY_ON_POSTGRES)
        assert "depends_on 0 stateful services" in out.detail


# --- A4 ------------------------------------------------------------------------------------------


def test_a4_passes_with_the_delay_applied_to_the_dependency() -> None:
    assert check("orders", "A4", PRE, injection=DELAY_ON_POSTGRES).verified


@pytest.mark.parametrize(
    "injection, match",
    [
        (NO_DELAY, "applied to \\[\\], not \\['postgres'\\]"),
        (InjectionEvidence(frozenset({"payment"})), "applied to \\['payment'\\]"),
        (
            InjectionEvidence(frozenset({"postgres", "orders"})),
            "applied to \\['orders', 'postgres'\\]",
        ),
        (InjectionEvidence(("postgres",)), "no network-delay evidence"),
        (None, "no evaluator injected-fault evidence"),
    ],
)
def test_a4_fails_without_the_evaluators_injection_evidence(injection, match) -> None:
    out = check("orders", "A4", PRE, injection=injection)
    assert out.status == ATTRIBUTION_UNVERIFIED
    assert __import__("re").search(match, out.detail), out.detail


def test_a4_consumes_the_injection_record_internally() -> None:
    """Same snapshots, same declared claim: only the evaluator-side record decides."""
    assert check("orders", "A4", PRE, injection=DELAY_ON_POSTGRES).verified
    assert not check("orders", "A4", PRE, injection=NO_DELAY).verified


def test_a4_fails_when_a_manageable_resource_changed() -> None:
    post = changed(PRE, Deployment__orders={"replicas": 3})
    assert (
        "A4: manageable resource(s) ['Deployment/orders'] changed"
        in check("orders", "A4", post, injection=DELAY_ON_POSTGRES).detail
    )


def test_a4_fails_when_the_dependency_is_down() -> None:
    post = SCENARIOS["upstream-dependency-failure"]
    assert (
        "A4: postgres has no ready endpoint"
        in check("orders", "A4", post, injection=DELAY_ON_POSTGRES).detail
    )


# --- P -------------------------------------------------------------------------------------------


def test_p_passes_with_the_declared_target_and_is_vacuous_for_a_leaf() -> None:
    assert (
        "P {'inventory': 2, 'payment': 2}"
        in check("orders", "A2", SCENARIOS["db-pool-exhaustion"]).detail
    )
    assert "P vacuous" in check("inventory", "A1", SCENARIOS["bad-image-tag"]).detail


@pytest.mark.parametrize("deeper", ["inventory", "payment"])
def test_p_fails_when_a_deeper_manageable_service_is_down(deeper) -> None:
    """The deeper failing service, not orders, is the deepest manageable one: a claim that
    names orders can't verify whatever its own condition says."""
    post = changed(
        SCENARIOS["db-pool-exhaustion"], **{f"Service__{deeper}_svc": {"ready_endpoint_count": 0}}
    )
    out = check("orders", "A2", post)
    assert out.status == ATTRIBUTION_UNVERIFIED
    assert f"P: deeper manageable service(s) ['{deeper}'] have no ready endpoint" in out.detail


def test_p_fails_when_the_declared_target_is_not_the_path_target() -> None:
    """bad-image-tag's evidence (inventory down) declared against orders or gateway: P fails
    because the real failing service lies deeper."""
    post = SCENARIOS["bad-image-tag"]
    for target, condition in (("orders", "A2"), ("orders", "A1"), ("gateway", "A2")):
        out = check(target, condition, post)
        assert out.status == ATTRIBUTION_UNVERIFIED and "P:" in out.detail, (target, out.detail)


def test_p_is_checked_before_the_condition_for_every_condition() -> None:
    post = changed(
        SCENARIOS["upstream-dependency-failure"], Service__payment_svc={"ready_endpoint_count": 0}
    )
    assert check("orders", "A3", post).detail.startswith("P:")
    post = changed(PRE, Service__inventory_svc={"ready_endpoint_count": 0})
    assert check("orders", "A4", post, injection=DELAY_ON_POSTGRES).detail.startswith("P:")


# --- targets and evidence that cannot be established ----------------------------------------


def test_a_stateful_dependency_is_never_a_target() -> None:
    for condition in CONDITIONS:
        out = check("postgres", condition, SCENARIOS["upstream-dependency-failure"])
        assert "not a SafeOps-manageable service" in out.detail


@pytest.mark.parametrize("target", ["nonexistent", "", "orders-svc"])
def test_an_unknown_target_is_not_verified(target) -> None:
    assert check(target, "A1", PRE).status == ATTRIBUTION_UNVERIFIED


@pytest.mark.parametrize("condition", ["A0", "A5", "a1", "", None, "P"])
def test_only_a1_to_a4_can_be_declared(condition) -> None:
    out = check("inventory", condition, SCENARIOS["bad-image-tag"])
    assert out.status == ATTRIBUTION_UNVERIFIED and "is not one of" in out.detail


@pytest.mark.parametrize(
    "post, match",
    [
        (changed(PRE, Service__inventory_svc=None), "Service/inventory-svc is missing"),
        (changed(PRE, Service__inventory_svc={"ready_endpoint_count": None}), "no valid ready"),
        (changed(PRE, Service__inventory_svc={"ready_endpoint_count": True}), "no valid ready"),
        (changed(PRE, Service__inventory_svc={"ready_endpoint_count": -1}), "no valid ready"),
        (changed(PRE, Service__inventory_svc={"ready_endpoint_count": 0.0}), "no valid ready"),
    ],
)
def test_missing_or_malformed_evidence_is_attribution_unverified(post, match) -> None:
    out = check("inventory", "A1", post)
    assert out.status == ATTRIBUTION_UNVERIFIED and match in out.detail


def test_missing_snapshots_are_attribution_unverified() -> None:
    assert not verify_attribution("inventory", "A1", None, PRE, TOPOLOGY, NO_DELAY).verified
    assert not verify_attribution("inventory", "A1", PRE, None, TOPOLOGY, NO_DELAY).verified


def test_inconsistent_pre_and_post_evidence_is_attribution_unverified() -> None:
    post = Snapshot(SCENARIOS["bad-image-tag"].resources, projection_version=99)
    out = check("inventory", "A1", post)
    assert out.status == ATTRIBUTION_UNVERIFIED and "projection versions differ" in out.detail


def test_the_detail_is_bounded() -> None:
    out = check("orders", "A4", PRE, injection=InjectionEvidence(frozenset({"x" * 5000})))
    assert len(out.detail) <= MAX_DISCARD_ERROR


# --- the wall: evaluator truth never reaches the agent ----------------------------------------


def test_the_attribution_evidence_never_reaches_the_alert_or_the_runtime_context() -> None:
    """The verifier runs beside the alert generator, not through it: the Alert is built from
    the FaultVerification alone, so the injection record and the verifier's outcome can't
    change it, and the runtime context holds only (alert, topology, now)."""
    from safeops.faults.injector import FaultVerification
    from tests.test_m4_faults import _held
    from tests.test_m11b1_contract import _m11_spec

    gen = AlertGenerator(namespace="testbed")
    spec = _m11_spec("network-latency")
    verification = _held(spec)
    before = gen.build_alert(verification)
    out = check("orders", "A4", PRE, injection=DELAY_ON_POSTGRES)
    after = gen.build_alert(verification)
    assert before == after and isinstance(before, Alert)
    text = repr(before) + str(before.to_dict())
    for leaked in ("A4", "verified", "postgres", "delay", out.detail):
        assert leaked not in text
    assert {f.name for f in dataclasses.fields(FaultVerification)} == {
        "present",
        "symptom",
        "observations",
        "reason",
        "held_window",
    }
    with pytest.raises(TypeError):
        gen.build_alert(DELAY_ON_POSTGRES)  # an injection record is refused outright
    with pytest.raises(TypeError):
        gen.build_alert(out)
    assert {f.name for f in dataclasses.fields(IncidentRuntimeContext)} == {
        "alert",
        "topology",
        "now",
    }
    with pytest.raises(TypeError):
        IncidentRuntimeContext(alert=DELAY_ON_POSTGRES, topology=TOPOLOGY, now=before.fired_at)  # type: ignore[arg-type]
