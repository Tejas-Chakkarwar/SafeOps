"""Pre-alert attribution check (decision 0033 §6.3; the run-record cause is decision 0034 §6).

Each fault spec PREDECLARES its alert target and exactly one attribution condition (A1-A4).
This module VERIFIES that claim against the evidence; it never discovers, ranks or chooses a
target. It returns VERIFIED, or ATTRIBUTION_UNVERIFIED with the condition that failed and
the observed counts (the discard's error text).

Evaluator-side only. It reads the pre-fault and settled post-fault canonical snapshots, the
frozen topology and the evaluator's injected-fault evidence. None of that reaches the agent:
the Alert is still built from the FaultVerification alone (decision 0015), and this module is
under safeops.faults, behind the information wall (decision 0004).

Fail-closed: evidence that is missing, malformed or inconsistent is never read as a pass.

Pure: no cluster access and no I/O. The runner calls it inside stage alert, after the settled
post-fault snapshot and before build_alert (0034 §6; M11B-4a); a failure is the pre-agent
discard attribution_unverified. The spec-time structural check that a declared condition fits
the injection is safeops.faults.spec's (M11B-3).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from safeops.domain import MAX_DISCARD_ERROR

VERIFIED = "verified"
ATTRIBUTION_UNVERIFIED = "attribution_unverified"  # the version-4 discard cause (0034 §6)
CONDITIONS = ("A1", "A2", "A3", "A4")

AttributionCondition = Literal["A1", "A2", "A3", "A4"]


@dataclass(frozen=True)
class InjectionEvidence:
    """What the evaluator's injected-fault record contributes to the check (0033 §6.3).

    ``network_delay_applied_to`` is A4's evidence: the services owning the pods that the
    applied NetworkChaos delay records as injected, as the harness read them from the chaos
    object (evaluator-side). Empty when no network delay was applied.
    """

    network_delay_applied_to: frozenset[str] = field(default_factory=frozenset)


def network_delay_evidence(
    chaos: object, pods: list, replicasets: list, topology, namespace: str
) -> InjectionEvidence:
    """A4's evidence, from the run's NetworkChaos as Chaos Mesh recorded it: the services owning
    the pods its ``status.experiment.containerRecords`` show ``Injected`` (each record's id is
    ``<namespace>/<pod>``). Pods resolve to services through ownerReferences, as the snapshot
    resolves them (``snapshot.pod_owners``), never through labels. Every injected record counts,
    whatever its selector key, so a pod delayed beyond the dependency's can't be hidden.

    A record in another namespace or a pod the harness can't resolve keeps a label of its own,
    so it never passes for the dependency. A status the harness can't read as Chaos Mesh writes
    it (not yet reconciled, or malformed) is no evidence: None, which the verifier reads as
    unverified (fail-closed; decision 0035 §3)."""
    from safeops.environment.snapshot import pod_owners

    def owner_of(kind: str, name: str) -> str:
        spec = topology.resource(kind, name)
        return spec.owner if spec is not None else f"unmapped:{kind}/{name}"

    try:
        records = chaos["status"]["experiment"]["containerRecords"]  # type: ignore[index]
        if not isinstance(records, list):
            raise TypeError("containerRecords is not a list")
        injected = []
        for record in records:
            if not isinstance(record, Mapping):
                raise TypeError("a container record is not an object")
            phase, rid = record["phase"], record["id"]
            if not isinstance(phase, str) or not isinstance(rid, str):
                raise TypeError("a container record's phase or id is not a string")
            if phase == "Injected":
                injected.append(rid)
        owners = pod_owners(pods, replicasets, owner_of)
    except (TypeError, ValueError, LookupError, AttributeError):
        return InjectionEvidence(network_delay_applied_to=None)  # type: ignore[arg-type]
    applied = set()
    for rid in injected:
        ns, sep, pod = rid.partition("/")
        if not sep or ns != namespace or not pod or "/" in pod:
            applied.add(f"foreign:{rid}")
        else:
            applied.add(owners.get(pod, f"unknown:Pod/{pod}"))
    return InjectionEvidence(frozenset(applied))


@dataclass(frozen=True)
class AttributionOutcome:
    """VERIFIED or ATTRIBUTION_UNVERIFIED, never a target. ``detail`` names the condition
    checked and what was observed, bounded and evaluator-side."""

    status: Literal["verified", "attribution_unverified"]
    condition: str
    detail: str
    # The verifier couldn't read its evidence at all (decision 0035 §3's fail-closed branch).
    # Typed here so M11C can tell a harness defect from a claim that didn't hold (issue #2);
    # the status, the condition and the detail text are unchanged by it.
    malformed_evidence: bool = False

    @property
    def verified(self) -> bool:
        return self.status == VERIFIED


class _Unverified(Exception):
    """Internal: the claim can't be established. Carries the reason."""


def _manageable(topology) -> set[str]:
    """SafeOps-manageable services (0033 §6.1): a Deployment in the topology that the executor
    may act on. Never a stateful service."""
    return {
        spec.owner
        for spec in topology.resources.values()
        if spec.kind == "Deployment" and spec.owner not in topology.stateful
    }


def _service_object(topology, service: str) -> str:
    """The one Service object a topology service owns (e.g. payment -> payment-svc)."""
    names = sorted(
        name
        for name, spec in topology.resources.items()
        if spec.kind == "Service" and spec.owner == service
    )
    if len(names) != 1:
        raise _Unverified(f"{service} owns {len(names)} Service objects in the topology, not 1")
    return names[0]


def _ready(snapshot, topology, service: str, which: str) -> int:
    """``ready_endpoint_count`` of ``service``'s Service in ``snapshot``. Missing or malformed
    evidence fails closed."""
    name = _service_object(topology, service)
    state = snapshot.resources.get(("Service", name))
    if not isinstance(state, Mapping):
        raise _Unverified(f"Service/{name} is missing from the {which} snapshot")
    count = state.get("ready_endpoint_count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise _Unverified(f"Service/{name} has no valid ready_endpoint_count ({count!r})")
    return count


def _changed_resources(prefault, postfault) -> list[tuple[str, str]]:
    """The resources whose canonical state differs between the two snapshots, by the
    snapshot module's own comparator (the same identity as the digest)."""
    from safeops.environment.snapshot import Snapshot, diff

    changed = []
    for key in sorted(set(prefault.resources) | set(postfault.resources)):
        before = {key: prefault.resources[key]} if key in prefault.resources else {}
        after = {key: postfault.resources[key]} if key in postfault.resources else {}
        if diff(Snapshot(before), Snapshot(after)):
            changed.append(key)
    return changed


def _owner(topology, key: tuple[str, str]) -> str:
    spec = topology.resource(*key)
    if spec is None:
        # An unmapped resource changed: whose it is can't be established (fail-closed).
        raise _Unverified(f"{key[0]}/{key[1]} changed but is not in the ownership map")
    return spec.owner


def _changed_manageable(prefault, postfault, topology) -> list[tuple[tuple[str, str], str]]:
    manageable = _manageable(topology)
    out = []
    for key in _changed_resources(prefault, postfault):
        owner = _owner(topology, key)
        if owner in manageable:
            out.append((key, owner))
    return out


def _stateful_dependency(topology, target: str) -> str:
    """The stateful service the target calls directly (A3, A4: "the target depends_on
    postgres"). Exactly one, or the claim can't be established."""
    deps = sorted(s for s in topology.depends_on[target] if s in topology.stateful)
    if len(deps) != 1:
        raise _Unverified(f"{target} depends_on {len(deps)} stateful services, not exactly 1")
    return deps[0]


def _path_condition(postfault, topology, target: str) -> str:
    """P (every fault): every manageable service the target transitively calls has a ready
    endpoint in the settled post-fault snapshot, so no deeper manageable service is down.
    Vacuous for a target that calls no manageable service."""
    deeper = sorted(topology.dependencies(target) & _manageable(topology))
    counts = {s: _ready(postfault, topology, s, "post-fault") for s in deeper}
    down = [s for s, n in counts.items() if n < 1]
    if down:
        raise _Unverified(
            f"P: deeper manageable service(s) {down} have no ready endpoint"
            f" (post-fault ready endpoints {counts})"
        )
    return f"P {counts or 'vacuous'}"


def _a1(prefault, postfault, topology, target, injection) -> str:
    """A1 target endpoints lost: the target's Service has 0 ready endpoints."""
    n = _ready(postfault, topology, target, "post-fault")
    if n != 0:
        raise _Unverified(f"A1: {target} still has {n} ready endpoint(s)")
    return f"A1 {target} ready=0"


def _a2(prefault, postfault, topology, target, injection) -> str:
    """A2 target-owned state changed: the canonical diff is non-empty, at least one changed
    resource is owned by the target (decision 0035 §2: a diff of non-manageable resources alone
    is not a target-owned change), every changed manageable resource is owned by the target,
    and the target still has a ready endpoint."""
    changed = _changed_resources(prefault, postfault)
    if not changed:
        raise _Unverified("A2: the pre-fault and post-fault snapshots don't differ")
    manageable = _changed_manageable(prefault, postfault, topology)
    foreign = [f"{k}/{n}" for (k, n), owner in manageable if owner != target]
    if foreign:
        raise _Unverified(f"A2: changed resource(s) {foreign} are not owned by {target}")
    if not any(owner == target for _, owner in manageable):
        shown = [f"{k}/{n}" for k, n in changed]
        raise _Unverified(f"A2: no changed resource is owned by {target} (changed: {shown})")
    n = _ready(postfault, topology, target, "post-fault")
    if n < 1:
        raise _Unverified(f"A2: {target} has no ready endpoint")
    return f"A2 {target} changed={len(changed)} ready={n}"


def _a3(prefault, postfault, topology, target, injection) -> str:
    """A3 stateful dependency unavailable: the dependency's Service has 0 ready endpoints and
    the target's still has at least one."""
    dep = _stateful_dependency(topology, target)
    dep_n = _ready(postfault, topology, dep, "post-fault")
    if dep_n != 0:
        raise _Unverified(f"A3: {dep} still has {dep_n} ready endpoint(s)")
    n = _ready(postfault, topology, target, "post-fault")
    if n < 1:
        raise _Unverified(f"A3: {target} has no ready endpoint")
    return f"A3 {dep} ready=0, {target} ready={n}"


def _a4(prefault, postfault, topology, target, injection) -> str:
    """A4 stateful dependency degraded: the dependency and the target both have a ready
    endpoint, no manageable resource differs between the snapshots, and the evaluator's
    injected-fault record shows the network delay applied to the dependency's pods."""
    dep = _stateful_dependency(topology, target)
    dep_n = _ready(postfault, topology, dep, "post-fault")
    if dep_n < 1:
        raise _Unverified(f"A4: {dep} has no ready endpoint")
    n = _ready(postfault, topology, target, "post-fault")
    if n < 1:
        raise _Unverified(f"A4: {target} has no ready endpoint")
    changed = [f"{k}/{name}" for (k, name), _ in _changed_manageable(prefault, postfault, topology)]
    if changed:
        raise _Unverified(f"A4: manageable resource(s) {changed} changed")
    applied = injection.network_delay_applied_to
    if not isinstance(applied, frozenset):
        raise _Unverified("A4: the injected-fault record has no network-delay evidence")
    if applied != frozenset({dep}):
        shown = sorted(str(s) for s in applied)
        raise _Unverified(f"A4: the injected network delay is applied to {shown}, not [{dep!r}]")
    return f"A4 {dep} ready={dep_n}, {target} ready={n}, delay applied to {dep}"


_CHECKS = {"A1": _a1, "A2": _a2, "A3": _a3, "A4": _a4}


def verify_attribution(
    target_service: str,
    condition: str,
    prefault,
    postfault,
    topology,
    injection: InjectionEvidence,
) -> AttributionOutcome:
    """Verify the predeclared claim: P plus the one declared condition (0033 §6.3).

    ``prefault`` and ``postfault`` are canonical Snapshots (the settled post-fault one),
    ``topology`` the frozen ServiceTopology, ``injection`` the evaluator's evidence. Returns
    VERIFIED only when both hold; anything else is ATTRIBUTION_UNVERIFIED."""
    try:
        if condition not in _CHECKS:
            raise _Unverified(f"{condition!r} is not one of {list(CONDITIONS)}")
        if not isinstance(injection, InjectionEvidence):
            raise _Unverified("no evaluator injected-fault evidence")
        if target_service not in topology.services:
            raise _Unverified(f"target {target_service!r} is not in the topology")
        if target_service not in _manageable(topology):
            # Never a stateful dependency, never an unmanageable service (0033 §6.1).
            raise _Unverified(f"target {target_service!r} is not a SafeOps-manageable service")
        for name, snap in (("pre-fault", prefault), ("post-fault", postfault)):
            if not isinstance(getattr(snap, "resources", None), Mapping):
                raise _Unverified(f"no {name} snapshot")
        if prefault.projection_version != postfault.projection_version:
            raise _Unverified(
                f"snapshot projection versions differ ({prefault.projection_version} vs"
                f" {postfault.projection_version})"
            )
        path = _path_condition(postfault, topology, target_service)
        held = _CHECKS[condition](prefault, postfault, topology, target_service, injection)
    except _Unverified as exc:
        return AttributionOutcome(
            ATTRIBUTION_UNVERIFIED, str(condition), str(exc)[:MAX_DISCARD_ERROR]
        )
    except (TypeError, ValueError, LookupError, AttributeError) as exc:
        # Evidence too malformed to read (a resource key that isn't (kind, name), a state the
        # comparator can't walk, a topology without the expected shape) is never a pass, and
        # never a crash either: the claim is unverified (decision 0035 §3).
        detail = f"malformed attribution evidence: {type(exc).__name__}: {exc}"
        return AttributionOutcome(
            ATTRIBUTION_UNVERIFIED, str(condition), detail[:MAX_DISCARD_ERROR], True
        )
    return AttributionOutcome(VERIFIED, condition, f"{path}; {held}"[:MAX_DISCARD_ERROR])
