"""telemetry_conflict: the deterministic conflict-rule engine (design §11.5, Rule 19; decision
0025 D§7.2; Gate v1, decision 0043 §7-§8).

A rule is a conjunction of clauses. Each clause reads the latest successful matching
observation (D§5) of one tool for one bound resource and evaluates to one of three states:

    TRUE     the observation is present and the clause holds
    FALSE    the observation is present and the clause does not hold
    UNKNOWN  the clause cannot be evaluated: no matching observation, the field absent, null or
             of the wrong type, malformed content, or a binding that does not resolve to
             exactly one resource

A rule is TRUE if every clause is TRUE; FALSE if every clause is evaluable and at least one is
FALSE; otherwise UNKNOWN. **The feature mapping is frozen code semantics, not configuration:**
telemetry_conflict is 1.0 if any rule is TRUE, else 0.0. UNKNOWN means no conflict
determination was possible; it is not evidence that a conflict exists and so does not itself
raise the feature (0043 §7). The three states stay separately recomputable (`rule_states`):
FALSE and UNKNOWN both score 0.0 and are never the same state.

**Binding** (0043 §8), from the action target, never the alert target:
- `owner_deployment` / `owner_service`: the target's topology owner O (`owner_of`), then the
  one Deployment / Service whose owner is O. Zero or several such resources make the clause
  UNKNOWN. A name is never guessed, suffixed, stripped or prefix-matched.
- `target` (only the single-clause legacy form): the action target's own name, as before.

**Clauses, a closed grammar:**
- a field clause compares one top-level scalar of the bound observation (closed table FIELDS)
  with a typed literal, through a closed operator set;
- a revision clause (`get_rollout_history` under `owner_deployment` only) selects the current
  revision, the highest listed one (`revision: current`, the only selector), and applies the
  closed predicate `fully_ready`: replicas > 0 and ready_replicas == replicas. The highest
  listed revision is always visible: the tool keeps the newest five (safeops/tools/kube.py).

Not built: joins beyond the owner relation, field-to-field references, expressions, nested
paths, free text, eval, dynamic imports, LLMs, or any fault or outcome input.

FIELDS is a closed table, written by hand from the frozen structured contracts in
safeops/tools/contracts.py and pinned to them by tests/test_m8_features.py. It is not imported
from there: any import of safeops.tools initializes the kubectl-backed tool package.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from safeops.domain import RecommendedAction, TrajectoryStep
from safeops.features.evidence import fully_ready, latest, listed_revisions
from safeops.topology import ServiceTopology

# tool -> top-level scalar field -> its type. Optional (nullable) contract fields are listed
# with their non-null type; a stored null makes a clause UNKNOWN.
FIELDS: Mapping[str, Mapping[str, type]] = MappingProxyType(
    {
        "get_deployment": MappingProxyType(
            {"found": bool, "current_revision": int, "replicas": int, "container_count": int}
        ),
        "get_rollout_history": MappingProxyType(
            {"revision_count": int, "total_revisions": int, "truncated": bool}
        ),
        "get_configmap": MappingProxyType(
            {"found": bool, "entry_count": int, "total_keys": int, "truncated": bool}
        ),
        "get_service": MappingProxyType(
            {"found": bool, "ready_endpoint_count": int, "endpoint_count": int}
        ),
    }
)
OPERATORS: Mapping[str, Callable[[object, object], bool]] = MappingProxyType(
    {
        "eq": operator.eq,
        "ne": operator.ne,
        "lt": operator.lt,
        "le": operator.le,
        "gt": operator.gt,
        "ge": operator.ge,
    }
)
ORDERING = frozenset({"lt", "le", "gt", "ge"})  # integer fields only

TARGET = "target"  # the single-clause legacy form only
OWNER_DEPLOYMENT = "owner_deployment"
OWNER_SERVICE = "owner_service"
# bind -> (the topology kind it resolves to, the tools a clause may read through it)
BINDS: Mapping[str, tuple[str, frozenset[str]]] = MappingProxyType(
    {
        OWNER_DEPLOYMENT: ("Deployment", frozenset({"get_deployment", "get_rollout_history"})),
        OWNER_SERVICE: ("Service", frozenset({"get_service"})),
    }
)
REVISION_SELECTORS = frozenset({"current"})  # the highest listed revision
REVISION_PREDICATES: Mapping[str, Callable[[dict], bool]] = MappingProxyType(
    {"fully_ready": fully_ready}
)


class Tri(StrEnum):
    """A clause or rule state. Never a bool: UNKNOWN can't silently behave as FALSE."""

    TRUE = "TRUE"
    FALSE = "FALSE"
    UNKNOWN = "UNKNOWN"


# The frozen Gate-v1 feature mapping (0043 §7). Code, not configuration.
SCORE: Mapping[Tri, float] = MappingProxyType({Tri.TRUE: 1.0, Tri.FALSE: 0.0, Tri.UNKNOWN: 0.0})


@dataclass(frozen=True)
class Clause:
    bind: str  # TARGET, OWNER_DEPLOYMENT or OWNER_SERVICE
    tool: str
    field: str | None = None  # a field clause
    operator: str | None = None
    value: bool | int | None = None
    revision: str | None = None  # a revision clause
    predicate: str | None = None


@dataclass(frozen=True)
class ConflictRule:
    id: str
    clauses: tuple[Clause, ...]


def _bound_name(clause: Clause, action: RecommendedAction, namespace: str, topology) -> str | None:
    """The one resource name the clause reads, or None (UNKNOWN). From the action target."""
    target = action.target
    if clause.bind == TARGET:
        return target.name
    if target.ns != namespace or not isinstance(topology, ServiceTopology):
        return None
    if topology.resource(target.kind, target.name) is None:
        return None
    owner = topology.owner_of(target.kind, target.name)  # resolved above: never raises
    kind = BINDS[clause.bind][0]
    matches = [
        spec.name
        for spec in topology.resources.values()
        if spec.kind == kind and spec.owner == owner
    ]
    return matches[0] if len(matches) == 1 else None


def clause_state(
    clause: Clause, action: RecommendedAction, trajectory, namespace: str, topology
) -> Tri:
    name = _bound_name(clause, action, namespace, topology)
    if name is None:
        return Tri.UNKNOWN
    data = latest(trajectory, clause.tool, namespace, name)
    if data is None:
        return Tri.UNKNOWN
    if clause.revision is not None:
        listed = listed_revisions(data)
        if not listed or clause.revision != "current":
            return Tri.UNKNOWN
        current = listed[max(listed)]
        replicas, ready = current.get("replicas"), current.get("ready_replicas")
        if type(replicas) is not int or type(ready) is not int or replicas < 0 or ready < 0:
            return Tri.UNKNOWN
        return Tri.TRUE if REVISION_PREDICATES[clause.predicate](current) else Tri.FALSE
    if clause.field not in data:
        return Tri.UNKNOWN
    observed = data[clause.field]
    if type(observed) is not FIELDS[clause.tool][clause.field]:
        return Tri.UNKNOWN  # null, a bool for an int, or any other malformed value
    return Tri.TRUE if OPERATORS[clause.operator](observed, clause.value) else Tri.FALSE


def rule_state(
    rule: ConflictRule, action: RecommendedAction, trajectory, namespace: str, topology
) -> Tri:
    states = [clause_state(c, action, trajectory, namespace, topology) for c in rule.clauses]
    if states and all(s is Tri.TRUE for s in states):
        return Tri.TRUE
    if states and Tri.UNKNOWN not in states:
        return Tri.FALSE
    return Tri.UNKNOWN


def rule_states(
    rules: Sequence[ConflictRule],
    action: RecommendedAction,
    trajectory: Sequence[TrajectoryStep],
    namespace: str,
    topology,
) -> dict[str, Tri]:
    """Each rule's state, for reporting (FALSE and UNKNOWN stay distinct)."""
    return {r.id: rule_state(r, action, trajectory, namespace, topology) for r in rules}


def telemetry_conflict(
    rules: Sequence[ConflictRule],
    action: RecommendedAction,
    trajectory: Sequence[TrajectoryStep],
    namespace: str,
    topology,
) -> float:
    """1.0 if any rule is TRUE, else 0.0 (0043 §7-§8)."""
    states = rule_states(rules, action, trajectory, namespace, topology).values()
    return max((SCORE[s] for s in states), default=0.0)
