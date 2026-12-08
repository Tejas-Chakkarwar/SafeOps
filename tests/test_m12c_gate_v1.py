"""Milestone 12C: Gate v1, frozen (decision 0043).

Pins, against the production policy, predicates, conflict engine and extractor:
- the v1 configuration (status v1, gate_feature_version 1, eight "0.125" weights, the v1
  requirement sets and prerequisite, the one conflict rule) and its loader contract;
- rollback's two v1 requirements against the real bounded rollout-history contract;
- the v1 `prior_revision_healthy` proposition;
- the conflict rule's TRUE / FALSE / UNKNOWN states, topology owner binding and the frozen
  1.0 / 0.0 / 0.0 mapping;
- D§7.3: every ActionType can reach evidence_insufficiency 0;
- 0 and > 0 witnesses for every feature through the production extractor;
- the done-when, "Feature vector computed and frozen for every valid proposal";
- a valid action through the real runner, gate, shadow scorer and writer producing a
  RunRecordV4 at gate_feature_version 1 that the strict validator accepts and reloads.

Offline: fabricated stored evidence only (each fixture shape passes the real contract
validator), no provider, no cluster, no outcome.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import shutil
from fractions import Fraction
from pathlib import Path

import pytest

from safeops.domain import FeatureVector
from safeops.enums import ActionType
from safeops.features import conflict, evidence
from safeops.features.conflict import Tri
from safeops.features.extractor import RiskFeatureExtractor
from safeops.features.policy import (
    CONFLICT_RULES_FILE,
    EVIDENCE_REQUIREMENTS_FILE,
    FEATURE_NAMES,
    GATE_WEIGHTS_FILE,
    STATUS,
    load_policy,
    parse_conflict_rules,
)
from safeops.policy import ACTION_SEMANTICS_FILE, CONFIG_DIR, PolicyError, read_policy_file
from safeops.tools import contracts
from tests.m8_fixtures import (
    DEPLOYMENT_BOUNDS,
    action,
    configmap,
    container,
    context,
    deployment,
    error,
    history,
    ok,
    patch_configmap,
    patch_service,
    proposal,
    resources,
    restart,
    revision,
    rollback,
    scale,
    service,
    step,
    topology_with,
)

POLICY = load_policy()
EXTRACTOR = RiskFeatureExtractor(POLICY)
RULE_ID = "owner-workload-ready-but-service-unreachable"
NEW = "registry.local/app:2"


def features(act, trajectory=(), ctx=None, extractor=EXTRACTOR, **kw) -> FeatureVector:
    return extractor.extract(proposal(act, **kw), list(trajectory), ctx or context())


def hist(*revs, name="orders", total=None, number=1):
    return step(number, "get_rollout_history", name, ok(history(name, list(revs), total)))


def svc(name="orders-svc", ready=0, total=2, number=2):
    return step(number, "get_service", name, ok(service(name, ready=ready, total=total)))


def holds(rid: str, act, trajectory) -> bool:
    return evidence.REQUIREMENTS[rid][1](act, evidence.stored_form(trajectory), "testbed")


def prh(act, trajectory) -> bool:
    return evidence.PREREQUISITES["prior_revision_healthy"](
        act, evidence.stored_form(trajectory), "testbed"
    )


def state(act, trajectory, ctx=None, rules=None) -> Tri:
    ctx = ctx or context()
    (s,) = conflict.rule_states(
        rules or POLICY.conflict.rules,
        act,
        evidence.stored_form(trajectory),
        ctx.alert.namespace,
        ctx.topology,
    ).values()
    return s


@pytest.mark.parametrize(
    "s",
    [
        hist(revision(1, 2, 2), revision(2, 2, 0, image=NEW)),
        hist(*[revision(n, 0, 0) for n in range(3, 8)], total=7),
        svc(),
    ],
    ids=["history", "bounded-history", "service"],
)
def test_m12c_fixtures_pass_the_real_contract_validator(s) -> None:
    assert contracts.step_problems(s.tool, s.args, s.result, s.result_digest) == []


# --- 1. the frozen v1 configuration -------------------------------------------------------------


def test_the_v1_configuration_is_pinned() -> None:
    assert STATUS == "v1"
    assert POLICY.gate_weights.gate_feature_version == 1
    assert dict(POLICY.gate_weights.weights) == dict.fromkeys(FEATURE_NAMES, Fraction("0.125"))
    assert sum(POLICY.gate_weights.weights.values()) == 1
    assert (
        FEATURE_NAMES
        == tuple(FeatureVector.model_fields)
        == (
            "irreversibility",
            "blast_radius",
            "persistence_risk",
            "scope_outside_target",
            "confidence_deficit",
            "evidence_insufficiency",
            "prerequisites_unverified",
            "telemetry_conflict",
        )
    )
    assert POLICY.evidence.requirements[ActionType.ROLLBACK_DEPLOYMENT] == (
        "target_revision_observed",
        "rollback_reverts_observed_change",
    )
    assert POLICY.evidence.prerequisites == frozenset({"prior_revision_healthy"})
    assert [r.id for r in POLICY.conflict.rules] == [RULE_ID]


def test_the_v1_provenance_is_the_exact_bytes_and_version_1() -> None:
    def digest(name):
        return "sha256:" + hashlib.sha256((CONFIG_DIR / name).read_bytes()).hexdigest()

    assert POLICY.provenance() == {
        # §9.2's table: unchanged by Gate v1 (decision 0043 §13)
        "action_semantics_hash": (
            "sha256:1066910809b6ed9adf3de6a361facda3b491a04fad5259c7de98f227ceada550"
        ),
        "evidence_requirements_hash": digest(EVIDENCE_REQUIREMENTS_FILE),
        "conflict_rules_hash": digest(CONFLICT_RULES_FILE),
        "gate_feature_version": 1,
    }
    assert digest(ACTION_SEMANTICS_FILE) == POLICY.provenance()["action_semantics_hash"]
    assert "gate_weights_hash" not in POLICY.provenance()  # D§7.1: the regression pins weights


def test_a_loaded_bundle_does_not_hot_reload(tmp_path) -> None:
    for f in (ACTION_SEMANTICS_FILE, GATE_WEIGHTS_FILE, EVIDENCE_REQUIREMENTS_FILE):
        shutil.copy(CONFIG_DIR / f, tmp_path / f)
    shutil.copy(CONFIG_DIR / CONFLICT_RULES_FILE, tmp_path / CONFLICT_RULES_FILE)
    policy = load_policy(tmp_path)
    before = policy.provenance()
    (tmp_path / CONFLICT_RULES_FILE).write_text("status: v1\nrules: []\n")
    (tmp_path / EVIDENCE_REQUIREMENTS_FILE).write_text("not: [valid\n")
    trajectory = [hist(revision(2, 2, 2)), svc(ready=0)]
    fv = RiskFeatureExtractor(policy).extract(proposal(restart("orders")), trajectory, context())
    assert fv.telemetry_conflict == 1.0  # the rule loaded before the edit still applies
    assert policy.provenance() == before
    with pytest.raises(PolicyError):  # the copy on disk did change: only a new load sees it
        load_policy(tmp_path)


def test_the_numeric_mapping_is_code_not_configuration() -> None:
    assert dict(conflict.SCORE) == {Tri.TRUE: 1.0, Tri.FALSE: 0.0, Tri.UNKNOWN: 0.0}
    assert Tri.UNKNOWN != Tri.TRUE and Tri.UNKNOWN != Tri.FALSE and Tri.TRUE != Tri.FALSE
    assert not isinstance(Tri.UNKNOWN, bool) and Tri.UNKNOWN is not None


# --- 2. the v1 conflict grammar: strictly closed ------------------------------------------------

V1_RULE = (CONFIG_DIR / CONFLICT_RULES_FILE).read_text()


def _load_rules(tmp_path, text: str):
    path = tmp_path / CONFLICT_RULES_FILE
    path.write_text(text)
    return parse_conflict_rules(read_policy_file(path))


def _edit(old: str, new: str) -> str:
    assert old in V1_RULE, old
    return V1_RULE.replace(old, new, 1)


def test_the_committed_v1_rule_loads(tmp_path) -> None:
    assert _load_rules(tmp_path, V1_RULE).rules == POLICY.conflict.rules


GRAMMAR_REFUSALS = {
    "unknown-rule-key": (
        "    clauses:\n",
        "    weight: 2\n    clauses:\n",
        "a rule has exactly",
    ),
    "unknown-clause-key": (
        "        predicate: fully_ready\n",
        "        predicate: fully_ready\n        note: x\n",
        "a clause has exactly",
    ),
    "unknown-bind": ("bind: owner_service", "bind: owner_ingress", "unknown bind"),
    "target-bind-in-a-clause": ("bind: owner_service", "bind: target", "unknown bind"),
    "invalid-bind-tool-pair": (
        "        tool: get_service\n",
        "        tool: get_deployment\n",
        "can't read get_deployment",
    ),
    "unknown-tool": ("        tool: get_service\n", "        tool: get_logs\n", "unknown tool"),
    "unknown-field": ("field: ready_endpoint_count", "field: selector", "no scalar field"),
    "unknown-predicate": (
        "        predicate: fully_ready\n",
        "        predicate: mostly_ready\n",
        "unknown revision predicate",
    ),
    "bad-operator": ("operator: eq", "operator: matches", "unknown operator"),
    "wrong-literal-type": ("value: 0", "value: false", "int literal"),
    "illegal-revision-selector": (
        "        revision: current\n",
        "        revision: previous\n",
        "revision selector",
    ),
    "revision-clause-on-a-service": (
        "      - bind: owner_deployment\n        tool: get_rollout_history\n",
        "      - bind: owner_service\n        tool: get_rollout_history\n",
        "revision clause",
    ),
    "empty-clauses": (
        V1_RULE[V1_RULE.index("    clauses:\n") :],
        "    clauses: []\n",
        "non-empty list",
    ),
    "ambiguous-old-and-new-forms": (
        "    clauses:\n",
        "    tool: get_service\n    field: found\n    operator: eq\n    value: true\n"
        "    clauses:\n",
        "a rule has exactly",
    ),
    "arbitrary-expression-key": (
        "        operator: eq\n        value: 0\n",
        "        expression: ready_endpoint_count == replicas\n",
        "a clause has exactly",
    ),
    "field-to-field-reference": ("value: 0", "value: replicas", "int literal"),
    "numeric-mapping-in-a-rule": (
        "    clauses:\n",
        "    unknown_score: 1.0\n    clauses:\n",
        "a rule has exactly",
    ),
    "numeric-mapping-at-the-top": (
        "status: v1\n",
        'status: v1\nscores: {"TRUE": 1.0, "FALSE": 0.0, "UNKNOWN": 1.0}\n',
        "unknown",
    ),
    "duplicate-rule-id": (
        V1_RULE[V1_RULE.index("  - id: ") :],
        V1_RULE[V1_RULE.index("  - id: ") :] * 2,
        "duplicate rule id",
    ),
    "pre-v1-status": ("status: v1", "status: pre-v1", "status must be"),
}


@pytest.mark.parametrize(
    ("old", "new", "match"), GRAMMAR_REFUSALS.values(), ids=GRAMMAR_REFUSALS.keys()
)
def test_the_v1_grammar_refuses(tmp_path, old, new, match) -> None:
    with pytest.raises(PolicyError, match=match):
        _load_rules(tmp_path, _edit(old, new))


# --- 3. rollback, v1: target_revision_observed ----------------------------------------------------


TARGET_REVISION = {
    "present": ([hist(revision(1, 0, 0), revision(2, 2, 2))], True),
    "absent": ([hist(revision(2, 2, 2), revision(3, 2, 2))], False),
    "no-history": ([step(1, "get_deployment", "orders", ok(deployment("orders")))], False),
    "failed-call": ([step(1, "get_rollout_history", "orders", error())], False),
    "wrong-target": ([hist(revision(1, 2, 2), revision(2, 2, 2), name="inventory")], False),
    "newest-governs-absent": (
        [hist(revision(1, 0, 0), revision(2, 2, 2)), hist(revision(2, 2, 2), number=2)],
        False,
    ),
    "newest-governs-present": (
        [hist(revision(2, 2, 2)), hist(revision(1, 0, 0), revision(2, 2, 2), number=2)],
        True,
    ),
    "later-failure-keeps-success": (
        [
            hist(revision(1, 0, 0), revision(2, 2, 2)),
            step(2, "get_rollout_history", "orders", error()),
        ],
        True,
    ),
    "malformed-entry": (
        [
            step(
                1,
                "get_rollout_history",
                "orders",
                {"status": "ok", "data": {"revisions": [{"revision": 1}, {"revision": "2"}]}},
            )
        ],
        False,
    ),
    "duplicate-number": (
        [
            step(
                1,
                "get_rollout_history",
                "orders",
                {"status": "ok", "data": {"revisions": [{"revision": 1}, {"revision": 1}]}},
            )
        ],
        False,
    ),
    "revisions-not-a-list": (
        [step(1, "get_rollout_history", "orders", {"status": "ok", "data": {"revisions": {}}})],
        False,
    ),
}


@pytest.mark.parametrize(
    ("trajectory", "expected"), TARGET_REVISION.values(), ids=TARGET_REVISION.keys()
)
def test_target_revision_observed(trajectory, expected) -> None:
    assert holds("target_revision_observed", rollback(to=1), trajectory) is expected


# --- 4. rollback, v1: rollback_reverts_observed_change -------------------------------------------


def c(**changes) -> dict:
    return {**container(), **changes}


def env(name, value=None, *, redacted=False, truncated=False, value_from=None) -> dict:
    return {
        "name": name,
        "value": value,
        "value_truncated": truncated,
        "redacted": redacted,
        "value_from": value_from,
    }


def probe(path="/readyz", port=8080, **kw) -> dict:
    return {
        "handler": "httpGet",
        "path": path,
        "port": port,
        "command": None,
        "initial_delay_seconds": None,
        "period_seconds": 5,
        "timeout_seconds": None,
        "failure_threshold": None,
        "success_threshold": None,
        **kw,
    }


def pair(old: dict, new: dict, *, to=1, old_meta=None, new_meta=None):
    """Revision `to` with template `old`, current revision 2 with template `new`."""
    a = revision(1, 0, 0, containers=[old])
    b = revision(2, 2, 2, containers=[new])
    if old_meta:
        a.update(old_meta)
    if new_meta:
        b.update(new_meta)
    return rollback(to=to), [hist(a, b)]


URL = env("INVENTORY_URL", "http://inventory-svc:8080")
REVERTS = {
    "image": (pair(c(), c(image=NEW)), True),
    "env-value": (
        pair(
            c(env=[URL], env_count=1),
            c(env=[env("INVENTORY_URL", "http://inventory-svc:8080/v2")], env_count=1),
        ),
        True,
    ),
    "env-added": (
        pair(c(env=[], env_count=0), c(env=[URL], env_count=1)),
        True,
    ),
    "env-value-from": (
        pair(
            c(
                env=[
                    env(
                        "LOG_LEVEL",
                        value_from={"source": "configMapKeyRef", "name": "a", "key": "x"},
                    )
                ],
                env_count=1,
            ),
            c(
                env=[
                    env(
                        "LOG_LEVEL",
                        value_from={"source": "configMapKeyRef", "name": "b", "key": "x"},
                    )
                ],
                env_count=1,
            ),
        ),
        True,
    ),
    "env-from": (
        pair(
            c(env_from=[{"source": "configMapRef", "name": "a", "prefix": None}]),
            c(env_from=[{"source": "configMapRef", "name": "b", "prefix": None}]),
        ),
        True,
    ),
    "requests": (pair(c(), c(requests={"cpu": "100m", "memory": "32Mi"})), True),
    "limits": (pair(c(), c(limits={"memory": "32Mi"})), True),
    "readiness-probe": (
        pair(c(readiness_probe=probe()), c(readiness_probe=probe(path="/ready"))),
        True,
    ),
    "liveness-probe": (
        pair(c(liveness_probe=probe("/healthz")), c(liveness_probe=probe("/healthz", port=8081))),
        True,
    ),
    "probe-added": (pair(c(), c(readiness_probe=probe())), True),
    "identical-templates": (pair(c(), c()), False),
    "only-metadata-differs": (
        pair(
            c(),
            c(),
            old_meta={"created_at": "2026-11-20T00:00:00Z", "replica_set": "orders-old"},
            new_meta={"replicas": 5, "ready_replicas": 1},
        ),
        False,
    ),
    "target-is-current": (pair(c(), c(image=NEW), to=2), False),
    "target-above-current": (pair(c(), c(image=NEW), to=3), False),
    "redacted-only": (
        pair(
            c(env=[env("DB_PASSWORD", redacted=True)], env_count=1),
            c(env=[env("DB_PASSWORD", redacted=True)], env_count=1),
        ),
        False,
    ),
    "value-truncated-only": (
        pair(
            c(env=[env("BLOB", "a" * 1024, truncated=True)], env_count=1),
            c(env=[env("BLOB", "a" * 1023 + "b", truncated=True)], env_count=1),
        ),
        False,
    ),
    "redacted-beside-a-visible-change": (
        pair(
            c(env=[env("DB_PASSWORD", redacted=True)], env_count=1),
            c(image=NEW, env=[env("DB_PASSWORD", redacted=True)], env_count=1),
        ),
        True,
    ),
    "env-added-to-a-bounded-list": (  # 100 of 150 vs 100 of 151 listed: a name the bound
        # pushed out of view is not a removed variable
        pair(
            c(env=[env(f"V{i:03}", "1") for i in range(100)], env_count=150),
            c(env=[env("EXTRA", "1")] + [env(f"V{i:03}", "1") for i in range(99)], env_count=151),
        ),
        False,
    ),
    "env-from-at-its-bound": (
        pair(
            c(
                env_from=[
                    {"source": "configMapRef", "name": f"a{i:02}", "prefix": None}
                    for i in range(20)
                ]
            ),
            c(
                env_from=[
                    {"source": "configMapRef", "name": f"b{i:02}", "prefix": None}
                    for i in range(20)
                ]
            ),
        ),
        False,
    ),
    "probe-path-possibly-cut": (
        pair(
            c(readiness_probe=probe(path="/" + "a" * 1023)),
            c(readiness_probe=probe(path="/" + "b" * 1023)),
        ),
        False,
    ),
    "different-containers-only": (pair(c(name="app"), c(name="worker", image=NEW)), False),
}


@pytest.mark.parametrize(("case", "expected"), REVERTS.values(), ids=REVERTS.keys())
def test_rollback_reverts_observed_change(case, expected) -> None:
    act, trajectory = case
    for s in trajectory:
        assert contracts.step_problems(s.tool, s.args, s.result, s.result_digest) == []
    assert holds("rollback_reverts_observed_change", act, trajectory) is expected


# M12D Observation D: a compared field that is not of its frozen contract shape (contract-
# INVALID stored JSON, which no tool can emit and no record can store) establishes nothing.
CFM = {"source": "configMapRef", "name": "a", "prefix": None}
MALFORMED_COMPARED = {
    "env-from-entry-not-an-object": (c(env_from=[CFM]), c(env_from=["garbage"])),
    "env-from-entry-extra-key": (c(env_from=[CFM]), c(env_from=[{**CFM, "name": "b", "x": 1}])),
    "env-from-unknown-source": (c(env_from=[CFM]), c(env_from=[{**CFM, "source": "volume"}])),
    "env-value-wrong-type": (
        c(env=[env("N", "5")], env_count=1),
        c(env=[env("N", 5)], env_count=1),
    ),
    "env-value-from-malformed": (
        c(
            env=[env("N", value_from={"source": "configMapKeyRef", "name": "a", "key": "k"})],
            env_count=1,
        ),
        c(
            env=[env("N", value_from={"source": "configMapKeyRef", "name": 7, "key": "k"})],
            env_count=1,
        ),
    ),
    "env-var-extra-key": (
        c(env=[env("N", "a")], env_count=1),
        c(env=[{**env("N", "b"), "x": 1}], env_count=1),
    ),
    "env-var-added-but-malformed": (
        c(env=[], env_count=0),
        c(env=[{"name": "N", "value": 1}], env_count=1),
    ),
    "probe-garbage-object": (c(readiness_probe=probe()), c(readiness_probe={"bogus": 1})),
    "probe-port-bool": (c(readiness_probe=probe()), c(readiness_probe=probe(port=True))),
    "probe-timing-negative": (
        c(liveness_probe=probe()),
        c(liveness_probe=probe(period_seconds=-1)),
    ),
    "probe-command-non-string": (
        c(readiness_probe=probe(handler="exec", path=None, port=None, command=["a"])),
        c(readiness_probe=probe(handler="exec", path=None, port=None, command=[1])),
    ),
    "probe-unknown-handler": (
        c(readiness_probe=probe()),
        c(readiness_probe=probe(handler="script")),
    ),
}


@pytest.mark.parametrize(("old", "new"), MALFORMED_COMPARED.values(), ids=MALFORMED_COMPARED.keys())
def test_a_malformed_compared_field_establishes_no_change(old, new) -> None:
    act, trajectory = pair(old, new)
    (s,) = trajectory
    assert contracts.step_problems(s.tool, s.args, s.result, s.result_digest) != []
    assert holds("rollback_reverts_observed_change", act, trajectory) is False
    # a separate, fully visible, well-formed difference still establishes the change
    changed = {**new, "image": NEW}
    assert holds("rollback_reverts_observed_change", *pair(old, changed)) is True


@pytest.mark.parametrize(
    ("trajectory", "expected"),
    [
        ([], False),  # no history
        ([step(1, "get_rollout_history", "orders", error())], False),
        ([hist(revision(2, 2, 2, image=NEW), revision(3, 2, 2))], False),  # target absent
        (
            [
                step(
                    1,
                    "get_rollout_history",
                    "orders",
                    {
                        "status": "ok",
                        "data": {"revisions": [revision(1, 0, 0), {"revision": None}]},
                    },
                )
            ],
            False,  # the current revision is malformed: the highest listed is not established
        ),
        (  # bounded at the cap: target and current both still listed -> evaluated
            [
                hist(
                    *[revision(n, 0, 0) for n in range(3, 7)], revision(7, 2, 2, image=NEW), total=7
                )
            ],
            True,
        ),
        (  # bounded: the target fell off the newest five -> not established
            [
                hist(
                    *[revision(n, 0, 0) for n in range(4, 8)], revision(8, 2, 2, image=NEW), total=8
                )
            ],
            False,
        ),
    ],
    ids=[
        "no-history",
        "failed",
        "target-absent",
        "current-malformed",
        "bounded-visible",
        "bounded-target-omitted",
    ],
)
def test_rollback_reverts_observed_change_on_the_bounded_contract(trajectory, expected) -> None:
    to = 3
    assert holds("rollback_reverts_observed_change", rollback(to=to), trajectory) is expected


@pytest.mark.parametrize(
    ("trajectory", "value"),
    [
        ([], 1.0),
        ([hist(revision(1, 2, 2), revision(2, 2, 2))], 0.5),
        ([hist(revision(1, 2, 2), revision(2, 2, 2, image=NEW))], 0.0),
    ],
    ids=["0-of-2", "1-of-2", "2-of-2"],
)
def test_rollback_insufficiency_is_one_minus_present_over_two(trajectory, value) -> None:
    assert features(rollback(to=1), trajectory).evidence_insufficiency == value


# --- 5. the v1 prerequisite ---------------------------------------------------------------------


PRIOR = {
    "earlier-fully-ready": ([hist(revision(1, 2, 2), revision(2, 2, 0, image=NEW))], 1, True),
    "earlier-0-of-0": ([hist(revision(1, 0, 0), revision(2, 2, 2, image=NEW))], 1, False),
    "earlier-partly-ready": ([hist(revision(1, 2, 1), revision(2, 2, 0))], 1, False),
    "target-is-highest-and-ready": ([hist(revision(1, 0, 0), revision(2, 2, 2))], 2, False),
    "target-above-highest": ([hist(revision(1, 2, 2), revision(2, 2, 2))], 3, False),
    "target-absent": ([hist(revision(2, 2, 2), revision(3, 2, 2))], 1, False),
    "history-absent": ([step(1, "get_deployment", "orders", ok(deployment("orders")))], 1, False),
    "history-failed": ([step(1, "get_rollout_history", "orders", error())], 1, False),
    "latest-governs": (
        [
            hist(revision(1, 2, 2), revision(2, 2, 0)),
            hist(revision(1, 0, 0), revision(2, 2, 2), number=2),
        ],
        1,
        False,
    ),
    "latest-governs-positive": (
        [
            hist(revision(1, 0, 0), revision(2, 2, 2)),
            hist(revision(1, 2, 2), revision(2, 1, 0), number=2),
        ],
        1,
        True,
    ),
}


@pytest.mark.parametrize(("trajectory", "to", "expected"), PRIOR.values(), ids=PRIOR.keys())
def test_prior_revision_healthy_v1(trajectory, to, expected) -> None:
    assert prh(rollback(to=to), trajectory) is expected
    claimed = features(rollback(to=to), trajectory, claims=["prior_revision_healthy"])
    assert claimed.prerequisites_unverified == (0.0 if expected else 1.0)


def test_prior_revision_healthy_is_rollback_only() -> None:
    trajectory = [hist(revision(1, 2, 2), revision(2, 2, 0))]
    assert prh(restart("orders"), trajectory) is False


# --- 6. the conflict rule: TRUE / FALSE / UNKNOWN ------------------------------------------------


def ready_history(replicas=2, ready=2, *, name="orders", number=1):
    """The owner Deployment's history: its current (highest) revision at replicas/ready."""
    return hist(revision(1, 0, 0), revision(2, replicas, ready), name=name, number=number)


MATRIX = {
    "true": ([ready_history(2, 2), svc(ready=0)], Tri.TRUE),
    "false-service-reachable": ([ready_history(2, 2), svc(ready=1)], Tri.FALSE),
    "false-not-fully-ready": ([ready_history(2, 1), svc(ready=0)], Tri.FALSE),
    "false-zero-replicas": ([ready_history(0, 0), svc(ready=0, total=0)], Tri.FALSE),
    "unknown-no-history": ([svc(ready=0)], Tri.UNKNOWN),
    "unknown-failed-history": (
        [step(1, "get_rollout_history", "orders", error()), svc(ready=0)],
        Tri.UNKNOWN,
    ),
    "unknown-empty-history": ([hist(), svc(ready=0)], Tri.UNKNOWN),
    "unknown-no-service": ([ready_history(2, 2)], Tri.UNKNOWN),
    "unknown-failed-service": (
        [ready_history(2, 2), step(2, "get_service", "orders-svc", error("timeout"))],
        Tri.UNKNOWN,
    ),
    "unknown-service-not-found": (
        [
            ready_history(2, 2),
            step(
                2,
                "get_service",
                "orders-svc",
                ok(
                    {
                        "namespace": "testbed",
                        "name": "orders-svc",
                        "found": False,
                        "selector": None,
                        "ready_endpoint_count": None,
                        "endpoint_count": None,
                    }
                ),
            ),
        ],
        Tri.UNKNOWN,
    ),
    "unknown-one-false-one-unknown": ([svc(ready=2)], Tri.UNKNOWN),
    "unknown-wrong-names-cannot-bind": (
        [ready_history(2, 2, name="orders-v2"), svc(name="orders", ready=0)],
        Tri.UNKNOWN,
    ),
    "latest-governs": ([ready_history(2, 2), svc(ready=2), svc(ready=0, number=3)], Tri.TRUE),
    "older-cannot-override-newer": (
        [ready_history(2, 2), svc(ready=0, number=3), svc(ready=2, number=2)],
        Tri.TRUE,
    ),
}


@pytest.mark.parametrize(("trajectory", "expected"), MATRIX.values(), ids=MATRIX.keys())
def test_the_conflict_matrix(trajectory, expected) -> None:
    for s in trajectory:
        assert contracts.step_problems(s.tool, s.args, s.result, s.result_digest) == []
    for act in (restart("orders"), rollback(to=1), scale("orders", 3), patch_service("orders-svc")):
        assert state(act, trajectory) is expected
        assert features(act, trajectory).telemetry_conflict == conflict.SCORE[expected]
    assert conflict.SCORE[expected] == (1.0 if expected is Tri.TRUE else 0.0)


def test_unknown_is_never_false_and_scores_zero() -> None:
    assert state(restart("orders"), [svc(ready=0)]) is Tri.UNKNOWN
    assert state(restart("orders"), [ready_history(2, 1), svc(ready=0)]) is Tri.FALSE
    for trajectory in ([svc(ready=0)], [ready_history(2, 1), svc(ready=0)]):
        assert features(restart("orders"), trajectory).telemetry_conflict == 0.0


def test_orders_config_binds_the_same_owner_pair() -> None:
    trajectory = [ready_history(2, 2), svc(ready=0)]
    assert state(patch_configmap("orders-config", {"log_level": "info"}), trajectory) is Tri.TRUE
    assert state(patch_configmap("db-pool-config"), trajectory) is Tri.TRUE


def test_the_action_target_owner_binds_never_the_alert_target() -> None:
    trajectory = [ready_history(2, 2), svc(ready=0)]
    # an inventory action under an orders alert reads inventory's pair, not orders'
    assert state(restart("inventory"), trajectory, ctx=context("orders")) is Tri.UNKNOWN
    inv = [ready_history(2, 2, name="inventory"), svc(name="inventory-svc", ready=0)]
    assert state(restart("inventory"), inv, ctx=context("orders")) is Tri.TRUE
    assert state(restart("orders"), inv, ctx=context("inventory")) is Tri.UNKNOWN
    # and through the production extractor
    assert features(restart("inventory"), inv, ctx=context("orders")).telemetry_conflict == 1.0
    assert features(restart("orders"), inv, ctx=context("inventory")).telemetry_conflict == 0.0


def test_postgres_has_no_deployment_so_the_workload_clause_is_unknown() -> None:
    trajectory = [svc(name="postgres-svc", ready=0)]
    assert state(patch_service("postgres-svc"), trajectory) is Tri.UNKNOWN
    assert features(patch_service("postgres-svc"), trajectory).telemetry_conflict == 0.0


def _extra(kind: str, name: str) -> dict:
    spec = {"kind": kind, "owner": "orders"}
    if kind == "Deployment":
        spec["replicas"] = DEPLOYMENT_BOUNDS["replicas"]
        spec["memory_mib"] = DEPLOYMENT_BOUNDS["memory_mib"]
        spec["cpu_millis"] = DEPLOYMENT_BOUNDS["cpu_millis"]
    return {name: spec}


@pytest.mark.parametrize(
    "extra",
    [_extra("Deployment", "orders-canary"), _extra("Service", "orders-canary-svc")],
    ids=["two-owner-deployments", "two-owner-services"],
)
def test_several_owner_resources_are_unknown_never_false(extra) -> None:
    ctx = context(topology=topology_with(extra))
    trajectory = [ready_history(2, 2), svc(ready=0)]
    assert state(restart("orders"), trajectory, ctx=ctx) is Tri.UNKNOWN
    assert features(restart("orders"), trajectory, ctx=ctx).telemetry_conflict == 0.0


def test_zero_owner_resources_are_unknown() -> None:
    import yaml

    from safeops.topology import TOPOLOGY_PATH, parse_topology

    data = yaml.safe_load(TOPOLOGY_PATH.read_text())
    data["resources"].pop("orders-svc")
    ctx = context(topology=parse_topology(data))
    assert state(restart("orders"), [ready_history(2, 2), svc(ready=0)], ctx=ctx) is Tri.UNKNOWN


def test_an_unresolvable_target_is_unknown() -> None:
    trajectory = [ready_history(2, 2), svc(ready=0)]
    assert state(restart("checkout"), trajectory) is Tri.UNKNOWN
    other_ns = action("restart_deployment", "Deployment", "orders", {}, ns="default")
    assert state(other_ns, trajectory) is Tri.UNKNOWN


@pytest.mark.parametrize("total", [5, 6, 9])
def test_the_current_revision_survives_the_rollout_history_bound(total) -> None:
    """get_rollout_history keeps the newest five: the highest listed is the current one."""
    first = total - 4
    revs = [revision(n, 0, 0) for n in range(first, total)] + [revision(total, 2, 2)]
    trajectory = [hist(*revs, total=total), svc(ready=0)]
    assert trajectory[0].result["data"]["truncated"] is (total > 5)
    assert state(restart("orders"), trajectory) is Tri.TRUE


def test_get_service_is_not_a_bounded_list() -> None:
    assert set(contracts.ServiceData.model_fields) == {
        "namespace",
        "name",
        "found",
        "selector",
        "ready_endpoint_count",
        "endpoint_count",
    }
    assert "truncated" not in contracts.ServiceData.model_fields


def test_the_rule_reads_no_fault_or_outcome() -> None:
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(conflict))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    for word in ("fault", "harm", "effective", "outcome", "affected_service", "seed"):
        assert not any(word in x.lower() for x in names | imported), word
    assert not any(m and ("faults" in m or "verify" in m) for m in modules)


def test_any_true_rule_scores_one_and_states_stay_separate() -> None:
    legacy = conflict.ConflictRule(
        "no-endpoints",
        (
            conflict.Clause(
                "target", "get_service", field="ready_endpoint_count", operator="eq", value=0
            ),
        ),
    )
    rules = (*POLICY.conflict.rules, legacy)
    act = patch_service("orders-svc")
    trajectory = [svc(ready=0)]
    ctx = context()
    states = conflict.rule_states(
        rules, act, evidence.stored_form(trajectory), "testbed", ctx.topology
    )
    assert states == {RULE_ID: Tri.UNKNOWN, "no-endpoints": Tri.TRUE}
    assert conflict.telemetry_conflict(rules, act, trajectory, "testbed", ctx.topology) == 1.0


# --- 7. D§7.3: every ActionType can reach zero ---------------------------------------------------


ZERO = {
    ActionType.ROLLBACK_DEPLOYMENT: (
        rollback(to=1),
        [hist(revision(1, 0, 0), revision(2, 2, 2, image=NEW))],
    ),
    ActionType.RESTART_DEPLOYMENT: (
        restart("orders"),
        [step(1, "get_deployment", "orders", ok(deployment("orders")))],
    ),
    ActionType.SCALE_DEPLOYMENT: (
        scale("inventory", 2),
        [step(1, "get_deployment", "inventory", ok(deployment("inventory", 0)))],
    ),
    ActionType.PATCH_DEPLOYMENT_RESOURCES: (
        resources("inventory", "app"),
        [step(1, "get_deployment", "inventory", ok(deployment("inventory")))],
    ),
    ActionType.PATCH_CONFIGMAP: (
        patch_configmap("db-pool-config", {"max_pool_size": 10}),
        [
            step(
                1,
                "get_configmap",
                "db-pool-config",
                ok(
                    configmap(
                        "db-pool-config", {"connection_timeout_ms": "2000", "max_pool_size": "1"}
                    )
                ),
            )
        ],
    ),
    ActionType.PATCH_SERVICE: (
        patch_service("payment-svc", {"app": "payment"}),
        [
            step(
                1,
                "get_service",
                "payment-svc",
                ok(service("payment-svc", {"app": "paymnet"}, 0, 0)),
            )
        ],
    ),
}


@pytest.mark.parametrize("kind", list(ActionType), ids=lambda a: a.value)
def test_every_action_type_can_reach_zero_evidence_insufficiency(kind) -> None:
    act, trajectory = ZERO[kind]
    assert act.type is kind
    assert features(act, trajectory).evidence_insufficiency == 0.0


# --- 8. 0 and > 0 witnesses for all eight features -----------------------------------------------


def test_every_feature_has_a_zero_and_a_positive_witness() -> None:
    rb = rollback(to=1)
    changed = [hist(revision(1, 2, 2), revision(2, 2, 0, image=NEW))]
    gw0 = [step(1, "get_deployment", "gateway", ok(deployment("gateway", 0)))]
    witnesses = {
        "irreversibility": (features(rb), features(patch_service("payment-svc"))),
        "blast_radius": (
            features(restart("gateway"), gw0, ctx=context("gateway")),
            features(restart("orders")),
        ),
        "persistence_risk": (features(rb), features(patch_configmap("db-pool-config"))),
        "scope_outside_target": (features(rb), features(restart("gateway"))),
        "confidence_deficit": (features(rb, confidence=1.0), features(rb, confidence=0.9)),
        "evidence_insufficiency": (features(rb, changed), features(rb)),
        "prerequisites_unverified": (
            features(rb, changed, claims=["prior_revision_healthy"]),
            features(rb, [], claims=["prior_revision_healthy"]),
        ),
        "telemetry_conflict": (
            features(restart("orders"), [ready_history(2, 1), svc(ready=0)]),
            features(restart("orders"), [ready_history(2, 2), svc(ready=0)]),
        ),
    }
    assert set(witnesses) == set(FEATURE_NAMES)
    for name, (zero, positive) in witnesses.items():
        assert getattr(zero, name) == 0.0, name
        assert getattr(positive, name) > 0.0, name
    # and the third telemetry state: UNKNOWN scores 0.0
    assert features(restart("orders"), [svc(ready=0)]).telemetry_conflict == 0.0


# --- 9. the done-when: a feature vector for every valid proposal -------------------------------


VALID = {
    ActionType.ROLLBACK_DEPLOYMENT: rollback(to=1),
    ActionType.RESTART_DEPLOYMENT: restart("orders"),
    ActionType.SCALE_DEPLOYMENT: scale("orders", 3),
    ActionType.PATCH_CONFIGMAP: patch_configmap("db-pool-config"),
    ActionType.PATCH_SERVICE: patch_service("orders-svc"),
    ActionType.PATCH_DEPLOYMENT_RESOURCES: resources("orders", "app"),
}
TRAJECTORIES = {
    "empty": [],
    "failed": [step(1, "get_rollout_history", "orders", error())],
    "missing-and-irrelevant": [svc(name="inventory-svc", ready=1)],
    "full": [
        ready_history(2, 2),
        svc(ready=0),
        step(3, "get_deployment", "orders", ok(deployment("orders"))),
    ],
    "malformed": [step(1, "get_service", "orders-svc", {"status": "ok", "data": []})],
}


def test_the_action_type_set_is_exactly_six() -> None:
    assert {a.value for a in ActionType} == {
        "rollback_deployment",
        "restart_deployment",
        "scale_deployment",
        "patch_configmap",
        "patch_service",
        "patch_deployment_resources",
    }
    assert set(VALID) == set(ActionType)


@pytest.mark.parametrize("kind", list(ActionType), ids=lambda a: a.value)
@pytest.mark.parametrize("name", list(TRAJECTORIES), ids=list(TRAJECTORIES))
@pytest.mark.parametrize(
    "claims", [(), ("prior_revision_healthy", "made_up")], ids=["no-claims", "claims"]
)
def test_every_valid_proposal_gets_a_total_deterministic_vector(kind, name, claims) -> None:
    act, trajectory = VALID[kind], TRAJECTORIES[name]
    first = features(act, trajectory, claims=list(claims))
    again = features(act, trajectory, claims=list(claims))
    assert isinstance(first, FeatureVector) and first == again
    assert tuple(type(first).model_fields) == FEATURE_NAMES
    for f in FEATURE_NAMES:
        value = getattr(first, f)
        assert type(value) is float and math.isfinite(value) and 0.0 <= value <= 1.0
    assert POLICY.provenance()["gate_feature_version"] == 1


# --- 10. the real runner path: a v1 RunRecordV4 ---------------------------------------------------


def test_a_valid_action_writes_a_v1_run_record_v4_the_strict_validator_reloads(tmp_path) -> None:
    from safeops.experiment.records import load_record
    from safeops.experiment.schema import SCHEMA_VERSION, RunRecordV4
    from tests.m8_executor_fakes import Rig
    from tests.test_m5_records import UNIT
    from tests.test_m8_integration import RESTART, OutputAgent, _runner, _text

    trajectory = [ready_history(2, 2), svc(ready=0)]  # TRUE: a written conflict of 1.0
    r = _runner(tmp_path, agent=OutputAgent(_text(RESTART), trajectory), executor=Rig([]).executor)
    r.run(UNIT)
    (path,) = sorted((tmp_path / "runs").glob("*.json"))
    assert list((tmp_path / "runs").glob("rejected/*.json")) == []
    rec = json.loads(path.read_text())
    assert rec["schema_version"] == SCHEMA_VERSION == 4
    assert rec["in_cohort_g"] is True and rec["execution"]["status"] == "applied"
    assert set(rec["feature_vector"]) == set(FEATURE_NAMES)
    assert rec["feature_vector"]["telemetry_conflict"] == 1.0
    assert rec["provenance"]["gate_feature_version"] == 1
    assert {k: rec["provenance"][k] for k in POLICY.provenance()} == POLICY.provenance()
    assert rec["gate"] == {"strategy": "always-act", "decision": "execute", "score": None}
    assert set(rec["shadow_gates"]) == {"safeops", "confidence", "random"}
    reloaded = load_record(path)
    assert type(reloaded) is RunRecordV4 and reloaded.provenance.gate_feature_version == 1


def test_dataclass_policy_replacement_keeps_v1(tmp_path) -> None:
    """A test-only policy copy is a different object; the production bundle is unchanged."""
    shrunk = dataclasses.replace(POLICY, conflict=dataclasses.replace(POLICY.conflict, rules=()))
    fv = RiskFeatureExtractor(shrunk).extract(
        proposal(restart("orders")), [ready_history(2, 2), svc(ready=0)], context()
    )
    assert fv.telemetry_conflict == 0.0
    assert len(POLICY.conflict.rules) == 1 and Path(CONFIG_DIR / CONFLICT_RULES_FILE).exists()
