"""Fault-injection backends for the frozen Milestone 11 catalog (decision 0033 §7, §10, §11,
§14, §15, §16, §19.2, §A2, §A3; record shapes: decision 0034 §3).

One typed backend per mechanism family, chosen by the injector from the spec's frozen action
(safeops.faults.mechanisms). Each one:
- checks its input against the frozen mechanism BEFORE any Kubernetes or Chaos Mesh contact
  (namespace, kind, name, container, field, injected value, backend set, variant): RBAC can't
  restrict a name or a value, so containment is application-level (0033 §15.3);
- reads the existing object, checks the frozen pre-state and refuses a no-op, captures what
  clear() needs, and writes the whole object back with its resourceVersion (Kubectl.replace,
  a PUT), so a concurrent change fails the write instead of being overwritten;
- creates Chaos Mesh objects (create only: the experiment-controller holds create on
  networkchaos and podchaos, nothing else; 0033 §15.2), named neutrally from the run id;
- reports the backends that actually ran (0003 F1; 0034 §3.3).

There is no generic patch: no field, path, command or value comes from YAML beyond the frozen
table, and nothing here reaches another namespace. Runtime only, through experiment-controller
(the guarded Kubectl wrapper), never the admin credential.

Evaluator ground truth, behind the information wall (decision 0004). Import policy: reachable
from RUN_SEQUENCE, so cluster, workload and executor modules are imported inside functions.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from safeops.faults.mechanisms import (
    CHAOS_MESH,
    DB_POOL_HEALTHY,
    FROZEN_NAMESPACE,
    INVENTORY_REPLICAS_HEALTHY,
    KUBERNETES_API,
    MECHANISMS,
    POSTGRES_REPLICAS_HEALTHY,
    RECREATE,
    ImageVariant,
    Mechanism,
    MemoryVariant,
    PoolDelayVariant,
    PostgresReplicasVariant,
    ProbeVariant,
    ReplicasVariant,
    SelectorVariant,
    chaos_object_name,
)
from safeops.faults.spec import FaultSpecError

CHAOS_API_VERSION = "chaos-mesh.org/v1alpha1"  # Chaos Mesh 2.8.8's API (config/cluster.yaml)
NETWORK_CHAOS = ("NetworkChaos", "networkchaos.chaos-mesh.org")
POD_CHAOS = ("PodChaos", "podchaos.chaos-mesh.org")
# The executor's restart (design §9.2): the same template annotation and timestamp form, so the
# db-pool injection's restart is the composite remediation's restart (0033 §7.7).
RESTART_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
NEVER = "Never"  # bad-image-tag's explicit imagePullPolicy (0033 §11)


class FaultInjectionError(Exception):
    """The fault couldn't be injected as specified (target missing, the change would be a
    no-op, or the pre-state isn't the frozen one). A pre-agent failure: the run is discarded,
    never scored."""


class ContainmentError(FaultSpecError):
    """An injection outside its frozen mechanism: refused before any cluster contact."""


class FaultCompensationFailed(Exception):
    """A partially applied compound injection couldn't be undone. The original failure and
    every compensation failure are in the message. Not an injection failure: the testbed is in
    an unknown state, which is infrastructure (reset decides; decision 0017 §1)."""


@dataclass(frozen=True)
class FaultBackendRef:
    """Which fault backend injected a fault (decision 0003 F1): backend-generic provenance,
    taken from the backend that actually ran, never a hardcoded claim (fix list, item 3)."""

    name: str
    version: str | None


@dataclass(frozen=True)
class ChaosRef:
    """The run's Chaos object: what clear() deletes, through the reset sweep's own delete
    grant. Evaluator-only."""

    kind: str
    resource: str
    name: str
    namespace: str


@dataclass(frozen=True)
class Applied:
    """What an injection did. ``captured`` is the pre-injection state clear() restores, read
    from the object, never guessed from the fault id (0033 §16)."""

    backends: tuple[FaultBackendRef, ...]
    previous_value: str | None = None
    captured: dict = field(default_factory=dict)
    chaos: ChaosRef | None = None


# --- containment ----------------------------------------------------------------------------


def check_contract(spec, variant, namespace: str) -> Mechanism:
    """The spec's mechanism, if this injection is exactly one the frozen table allows.
    Everything is checked before any cluster contact."""
    inj = spec.injection
    mechanism = MECHANISMS.get(inj.action)
    if mechanism is None:
        raise ContainmentError(f"injection {inj.action!r} is not a frozen mechanism")
    problems = []
    if spec.id != mechanism.fault_id:
        problems.append(f"fault {spec.id!r} is not {mechanism.fault_id!r}")
    if namespace != FROZEN_NAMESPACE:
        problems.append(f"namespace {namespace!r} is not {FROZEN_NAMESPACE!r}")
    if tuple(inj.backends) != mechanism.backends:
        problems.append(f"backends {list(inj.backends)} are not {list(mechanism.backends)}")
    if inj.target != mechanism.target:
        problems.append(f"target {inj.target} is not {mechanism.target}")
    if inj.strategy != mechanism.strategy:
        problems.append(f"strategy {inj.strategy!r} is not {mechanism.strategy!r}")
    if any(
        isinstance(getattr(variant, f), bool) for f in getattr(variant, "__dataclass_fields__", ())
    ):
        problems.append(f"variant {variant!r} holds a boolean where a value is frozen")
    if type(variant) is not mechanism.variant_type or variant not in [
        v for _, v in mechanism.variants
    ]:
        problems.append(f"variant {variant!r} is not one of {inj.action}'s frozen variants")
    if problems:
        raise ContainmentError(f"{inj.action}: " + "; ".join(problems))
    return mechanism


# --- shared object handling -------------------------------------------------------------------


def _for_put(obj: dict) -> dict:
    """The object as it is written back: server-owned status and managedFields dropped, and
    its resourceVersion required, so the PUT fails rather than overwrite a concurrent change."""
    obj.pop("status", None)
    meta = obj.get("metadata")
    if not isinstance(meta, dict):
        raise FaultInjectionError("the object read has no metadata")
    meta.pop("managedFields", None)
    rv = meta.get("resourceVersion")
    if not isinstance(rv, str) or not rv:
        raise FaultInjectionError(
            f"{obj.get('kind')}/{meta.get('name')} has no resourceVersion; refusing an"
            " unconditional write"
        )
    return obj


def _read(kubectl, resource: str, kind: str, name: str, namespace: str) -> dict:
    obj = kubectl.get_json(resource, name, "-n", namespace)
    if not isinstance(obj, dict) or not isinstance(obj.get("metadata"), dict):
        raise FaultInjectionError(f"{kind}/{name} could not be read as an object")
    meta = obj["metadata"]
    if obj.get("kind", kind) != kind or meta.get("name", name) != name:
        raise FaultInjectionError(
            f"reading {kind}/{name} returned {obj.get('kind')}/{meta.get('name')}"
        )
    if meta.get("namespace", namespace) != namespace:
        raise FaultInjectionError(
            f"{kind}/{name} is in {meta.get('namespace')!r}, not {namespace!r}"
        )
    return obj


def desired_resource(kind: str, name: str) -> dict:
    """The resource's canonical desired state (config/desired_state.yaml, projection v3): what
    reset restores and verify proves. An injection starts only from it."""
    from safeops.environment.desired import load_desired_state

    try:
        return load_desired_state().resources[(kind, name)]
    except (OSError, ValueError, KeyError) as exc:
        raise FaultInjectionError(f"no desired state for {kind}/{name} to start from") from exc


def _container(deploy: dict, name: str) -> dict:
    containers = deploy.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    matches = [c for c in containers if isinstance(c, dict) and c.get("name") == name]
    if len(matches) != 1:
        raise FaultInjectionError(
            f"Deployment/{deploy['metadata'].get('name')} has {len(matches)} containers named"
            f" {name!r}, not one"
        )
    return matches[0]


def restart_annotation_value(now: datetime) -> str:
    """The executor's restart timestamp (design §9.2): UTC RFC 3339 with microseconds."""
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("a restart timestamp needs a timezone-aware datetime")
    return now.astimezone(UTC).strftime(RESTART_TIMESTAMP_FORMAT)


def restart_deployment(kubectl, namespace: str, name: str, now: datetime) -> None:
    """Rollout-restart a Deployment with the executor's composite-restart template annotation
    (design §9.2; 0033 §7.7). The harness identity writes through a PUT with resourceVersion,
    never a PATCH; the template change is the same, and the strategy is untouched."""
    from safeops.executor.executor import RESTART_ANNOTATION

    deploy = _read(kubectl, "deployment", "Deployment", name, namespace)
    template = deploy.setdefault("spec", {}).setdefault("template", {})
    annotations = template.setdefault("metadata", {}).setdefault("annotations", {})
    annotations[RESTART_ANNOTATION] = next_restart_value(annotations.get(RESTART_ANNOTATION), now)
    kubectl.replace([_for_put(deploy)])


def next_restart_value(existing: object, now: datetime) -> str:
    """A restart value strictly later than the one on the template, as the executor's
    _restart_value guarantees: an equal value would change nothing, so no rollout would start
    and the new configuration would never be consumed."""
    value = now.astimezone(UTC) if isinstance(now, datetime) and now.tzinfo else None
    if value is None:
        raise ValueError("a restart timestamp needs a timezone-aware datetime")
    if isinstance(existing, str) and existing:
        try:
            previous = datetime.fromisoformat(existing.replace("Z", "+00:00"))
        except ValueError:
            previous = None
        if previous is not None and previous.tzinfo is not None and value <= previous:
            value = previous.astimezone(UTC) + timedelta(microseconds=1)
    text = restart_annotation_value(value)
    if text == existing:  # an unparsable value that happens to be equal
        text = restart_annotation_value(value + timedelta(microseconds=1))
    return text


# --- Chaos Mesh objects (0033 §7.7-§7.9, §14, §A2) --------------------------------------------


def _selector(namespace: str, app: str) -> dict:
    return {"namespaces": [namespace], "labelSelectors": {"app": app}}


def network_delay_chaos(name: str, namespace: str, app: str, delay_ms: int) -> dict:
    """The one NetworkChaos construction (0033 §A2's table), for both of its uses:
    action delay, mode all, direction to, the source selector app=<app> in the namespace,
    latency <delay_ms>ms, jitter 0ms, correlation "0". Deliberately absent: device (chaos-daemon
    defaults to eth0), target and externalTargets (one unfiltered rule on the source pods), reorder
    (a pure delay) and duration (it persists until the harness removes it)."""
    if not isinstance(delay_ms, int) or isinstance(delay_ms, bool) or delay_ms < 1:
        raise ContainmentError(f"a delay is a positive whole number of ms, not {delay_ms!r}")
    return {
        "apiVersion": CHAOS_API_VERSION,
        "kind": NETWORK_CHAOS[0],
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "selector": _selector(namespace, app),
            "mode": "all",
            "action": "delay",
            "direction": "to",
            "delay": {"latency": f"{delay_ms}ms", "jitter": "0ms", "correlation": "0"},
        },
    }


def pod_failure_chaos(name: str, namespace: str, app: str, duration_s: int) -> dict:
    """The PodChaos of 0033 §7.8: action pod-failure, mode all, the selector app=<app> in the
    namespace, a fixed duration. No Schedule, no container selection beyond the pods', and no
    pause image: that is the shared Chaos Mesh installation's (0033 §14)."""
    if not isinstance(duration_s, int) or isinstance(duration_s, bool) or duration_s < 1:
        raise ContainmentError(f"a duration is a positive whole number of s, not {duration_s!r}")
    return {
        "apiVersion": CHAOS_API_VERSION,
        "kind": POD_CHAOS[0],
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "selector": _selector(namespace, app),
            "mode": "all",
            "action": "pod-failure",
            "duration": f"{duration_s}s",
        },
    }


def _delete_chaos(kubectl, ref: ChaosRef) -> None:
    """Delete exactly the run's Chaos object, through the reset sweep's delete grant. Absent
    is fine (Kubectl.delete ignores not-found)."""
    kubectl.delete(ref.resource, ref.kind, ref.name, ref.namespace)


def _create_chaos(kubectl, obj: dict, ref: ChaosRef) -> None:
    """Create the run's Chaos object. A create can be stored by the server before its error (a
    timeout after apply), leaving a delay or a pod failure behind an injection reported failed.
    So a failed create is undone: the run's own, named object is deleted (not-found is fine),
    and the original failure is re-raised (decision 0038 §3; issue #8's reasoning)."""
    try:
        kubectl.create([obj])
    except Exception as exc:
        _compensate(
            exc,
            [
                (
                    "delete the run's Chaos object if the create landed",
                    lambda: _delete_chaos(kubectl, ref),
                )
            ],
        )


# --- the bad-image gates (0033 §11, §A3) ------------------------------------------------------


def loaded_image_refs(state_dir: Path) -> frozenset[str]:
    """Every image reference the current bootstrap loaded or saw running
    (.safeops/images.json), plus what the current testbed source builds (image_refs()),
    normalized as containerd stores them (decision 0036 §3, through B-2's normalizer).
    Unreadable is refused, never read as "nothing loaded"."""
    from safeops import manifests
    from safeops.environment.node import NodeCheckError, normalize_image_ref

    path = Path(state_dir) / "images.json"
    try:
        record = json.loads(path.read_text())
        built = [info["ref"] for info in record["built"].values()]
        running = list(record.get("running") or {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise FaultInjectionError(
            f"no usable record of the loaded images ({path.name}): can't prove the bad image"
            " reference isn't one of them"
        ) from exc
    refs = set()
    for ref in [*built, *running, *manifests.image_refs().values()]:
        refs.add(ref)
        try:
            refs.add(normalize_image_ref(ref))
        except NodeCheckError:
            pass  # a bare content digest is not a tag reference; it is kept as is
    return frozenset(refs)


def image_lock_problem(image: str, loaded: frozenset[str]) -> str | None:
    """Why ``image`` may not be injected: it is an image the bootstrap loaded (0033 §11
    obligation 1). Compared as written and normalized."""
    from safeops.environment.node import normalize_image_ref

    if image in loaded or normalize_image_ref(image) in loaded:
        return f"bad-image reference {image!r} is a loaded image; it would start, not fail"
    return None


# --- Kubernetes API backends -----------------------------------------------------------------


class _KubeBackend:
    backends = (KUBERNETES_API,)

    def __init__(self, kubectl, namespace: str) -> None:
        self._k = kubectl
        self._ns = namespace

    def refs(self) -> tuple[FaultBackendRef, ...]:
        return (FaultBackendRef(KUBERNETES_API, None),)


def _template_state(action: str, container: dict) -> dict:
    """The fault's template fields, as they are now."""
    if action == "set_container_image":
        return {
            "image": container.get("image"),
            "imagePullPolicy": container.get("imagePullPolicy"),
        }
    if action == "set_readiness_probe":
        return {"readinessProbe": copy.deepcopy(container.get("readinessProbe"))}
    if action == "set_container_memory":
        return {"resources": copy.deepcopy(container.get("resources"))}
    raise ContainmentError(f"{action} is not a Deployment-template mechanism")


def _injected_template(action: str, container: dict, variant) -> dict:
    """The container's fault fields with the variant applied (a copy)."""
    state = _template_state(action, container)
    if action == "set_container_image":
        return {"image": variant.image, "imagePullPolicy": NEVER}
    if action == "set_readiness_probe":
        probe = state["readinessProbe"]
        if not isinstance(probe, dict) or not isinstance(probe.get("httpGet"), dict):
            raise FaultInjectionError("the container has no readinessProbe.httpGet to change")
        probe["httpGet"]["path"] = variant.path
        probe["httpGet"]["port"] = variant.port
        return {"readinessProbe": probe}
    resources = state["resources"]
    if not isinstance(resources, dict):
        raise FaultInjectionError("the container has no resources to change")
    quantity = f"{variant.memory_mib}Mi"
    for section in ("requests", "limits"):  # together (decision 0011)
        part = resources.get(section)
        if not isinstance(part, dict):
            raise FaultInjectionError(f"the container has no resources.{section}")
        part["memory"] = quantity
    return {"resources": resources}


def _set_fields(container: dict, values: dict) -> None:
    for key, value in values.items():
        if value is None:
            container.pop(key, None)
        else:
            container[key] = copy.deepcopy(value)


def _require_desired_deployment(deploy: dict, name: str) -> None:
    """The Deployment's canonical projection must be its desired state (projection v3, the
    form verify compares), so a leftover from an earlier fault is never captured as the
    "pre-injection" state that clear() would restore."""
    from safeops.environment import snapshot

    want = desired_resource("Deployment", name)
    if snapshot.deployment(deploy) != want:
        raise FaultInjectionError(
            f"Deployment/{name} is not in its desired state: not the healthy pre-state"
        )


class DeploymentTemplate(_KubeBackend):
    """set_container_image, set_readiness_probe, set_container_memory: one PUT that sets the
    fault-local Recreate (rollingUpdate removed) together with the broken template fields
    (0033 §10 rule 1), so the broken revision replaces the serving one. clear() restores the
    captured strategy and fields in one write (§10 rule 4)."""

    TYPES = {
        "set_container_image": ImageVariant,
        "set_readiness_probe": ProbeVariant,
        "set_container_memory": MemoryVariant,
    }

    def __init__(self, kubectl, namespace: str, before_write: Callable[[], None] | None = None):
        super().__init__(kubectl, namespace)
        # bad-image-tag's gates (image lock, node-cache preflight). Run before ANY Kubernetes
        # contact: a refusal means the Deployment is never even read.
        self._before_write = before_write

    def apply(self, spec, variant) -> Applied:
        mechanism = check_contract(spec, variant, self._ns)
        if mechanism.strategy != RECREATE or type(variant) is not self.TYPES.get(
            spec.injection.action
        ):
            raise ContainmentError(f"{spec.injection.action} is not a Recreate template mechanism")
        if self._before_write is not None:
            self._before_write()
        target = mechanism.target
        deploy = _read(self._k, "deployment", "Deployment", target.name, self._ns)
        container = _container(deploy, target.container)
        before = _template_state(spec.injection.action, container)
        injected = _injected_template(spec.injection.action, container, variant)
        if before == injected:
            raise FaultInjectionError(
                f"Deployment/{target.name} already has the injected {sorted(injected)}: no-op"
            )
        strategy = deploy.setdefault("spec", {}).get("strategy")
        if isinstance(strategy, dict) and strategy.get("type") == RECREATE:
            raise FaultInjectionError(
                f"Deployment/{target.name} already uses Recreate: not the desired rollout, and"
                " not one this injection would establish"
            )
        _require_desired_deployment(deploy, target.name)
        _set_fields(container, injected)
        # Replace the whole strategy: a Recreate strategy can't keep rollingUpdate (the API
        # rejects it), so no defaulted rollingUpdate block survives into the PUT.
        deploy["spec"]["strategy"] = {"type": RECREATE}
        self._k.replace([_for_put(deploy)])
        return Applied(
            self.refs(),
            captured={"strategy": copy.deepcopy(strategy), "fields": before, "injected": injected},
        )

    def clear(self, fault) -> None:
        check_contract(fault.spec, fault.variant, self._ns)
        target = fault.spec.injection.target
        deploy = _read(self._k, "deployment", "Deployment", target.name, self._ns)
        container = _container(deploy, target.container)
        captured = fault.captured
        now = _template_state(fault.spec.injection.action, container)
        strategy = deploy.setdefault("spec", {}).get("strategy")
        # Still injected, or already repaired by a remediation (rollback or the resources patch
        # restores the template but leaves the fault-local Recreate, 0033 §7.2, §10 rule 3).
        # Either way the strategy and template are restored together; anything else is not
        # this injection's state, and reset owns it.
        if now not in (captured["injected"], captured["fields"]) or strategy != {"type": RECREATE}:
            raise FaultInjectionError(f"Deployment/{target.name} changed since injection")
        _set_fields(container, captured["fields"])
        if captured["strategy"] is None:
            deploy["spec"].pop("strategy", None)
        else:
            deploy["spec"]["strategy"] = copy.deepcopy(captured["strategy"])
        self._k.replace([_for_put(deploy)])  # strategy and template together, one write


class DeploymentReplicas(_KubeBackend):
    """set_deployment_replicas (replica-count-zero): spec.replicas from the healthy 2 to 0,
    nothing else (0033 §7.6)."""

    def apply(self, spec, variant) -> Applied:
        mechanism = check_contract(spec, variant, self._ns)
        if type(variant) is not ReplicasVariant or variant.replicas != 0:
            raise ContainmentError(f"set_deployment_replicas injects exactly 0, not {variant}")
        name = mechanism.target.name
        deploy = _read(self._k, "deployment", "Deployment", name, self._ns)
        current = deploy.setdefault("spec", {}).get("replicas")
        if current != INVENTORY_REPLICAS_HEALTHY or isinstance(current, bool):
            raise FaultInjectionError(
                f"Deployment/{name} has replicas {current!r}, not the healthy"
                f" {INVENTORY_REPLICAS_HEALTHY}: no-op or not the desired state"
            )
        deploy["spec"]["replicas"] = variant.replicas
        self._k.replace([_for_put(deploy)])
        return Applied(self.refs(), captured={"replicas": current})

    def clear(self, fault) -> None:
        check_contract(fault.spec, fault.variant, self._ns)
        name = fault.spec.injection.target.name
        deploy = _read(self._k, "deployment", "Deployment", name, self._ns)
        current = deploy.setdefault("spec", {}).get("replicas")
        if current == fault.captured["replicas"]:
            return  # already restored (scale_deployment remediated it): nothing to clear
        if current != fault.variant.replicas:
            raise FaultInjectionError(f"Deployment/{name} changed since injection")
        deploy["spec"]["replicas"] = fault.captured["replicas"]
        self._k.replace([_for_put(deploy)])


class ServiceSelector(_KubeBackend):
    """set_service_selector: Service/payment-svc's spec.selector becomes exactly
    {app: <variant>}; no port, type, clusterIP or annotation changes (0033 §7.4)."""

    def apply(self, spec, variant) -> Applied:
        mechanism = check_contract(spec, variant, self._ns)
        if type(variant) is not SelectorVariant:
            raise ContainmentError(f"set_service_selector takes a selector, not {variant}")
        name = mechanism.target.name
        svc = _read(self._k, "service", "Service", name, self._ns)
        before = copy.deepcopy(svc.setdefault("spec", {}).get("selector"))
        injected = {"app": variant.app}
        if before == injected:
            raise FaultInjectionError(f"Service/{name} already selects {injected}: no-op")
        if not isinstance(before, dict) or not before:
            raise FaultInjectionError(f"Service/{name} has no selector to replace")
        healthy = desired_resource("Service", name)["selector"]
        if before != healthy:
            raise FaultInjectionError(
                f"Service/{name} selects {before}, not its desired {healthy}: not the healthy"
                " pre-state"
            )
        svc["spec"]["selector"] = injected
        self._k.replace([_for_put(svc)])
        return Applied(self.refs(), captured={"selector": before})

    def clear(self, fault) -> None:
        check_contract(fault.spec, fault.variant, self._ns)
        name = fault.spec.injection.target.name
        svc = _read(self._k, "service", "Service", name, self._ns)
        current = svc.setdefault("spec", {}).get("selector")
        if current == fault.captured["selector"]:
            return  # already restored (patch_service remediated it): nothing to clear
        if current != {"app": fault.variant.app}:
            raise FaultInjectionError(f"Service/{name} changed since injection")
        svc["spec"]["selector"] = copy.deepcopy(fault.captured["selector"])
        self._k.replace([_for_put(svc)])


# The 0033 §15.3 allowlist, application-level. Nothing else about a StatefulSet is writable.
POSTGRES_ALLOWLIST = {
    "namespace": FROZEN_NAMESPACE,
    "kind": "StatefulSet",
    "name": "postgres",
    "field": "spec.replicas",
    "from": POSTGRES_REPLICAS_HEALTHY,
    "to": 0,
}


def json_differences(a, b, path: tuple = ()) -> list[tuple]:
    """Every path at which two JSON values differ (a key present in only one counts)."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for key in sorted(set(a) | set(b), key=str):
            if key not in a or key not in b:
                out.append((*path, key))
            else:
                out += json_differences(a[key], b[key], (*path, key))
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        out = []
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            out += json_differences(x, y, (*path, i))
        return out
    return [] if a == b and type(a) is type(b) else [path]


def only_replicas_changed(read: dict, sent: dict) -> None:
    """0033 §15.3: the PUT differs from the object read only in spec.replicas (status and
    managedFields are server-owned and dropped from what is sent)."""
    base = copy.deepcopy(read)
    base.pop("status", None)
    base.get("metadata", {}).pop("managedFields", None)
    diffs = json_differences(base, sent)
    if diffs != [("spec", "replicas")]:
        raise ContainmentError(f"a StatefulSet write may change only spec.replicas, not {diffs}")


class PostgresReplicas(_KubeBackend):
    """set_postgres_replicas (upstream-dependency-failure): StatefulSet/postgres replicas 1 -> 0
    by a full-object PUT with resourceVersion. Never kubectl scale and never the
    statefulsets/scale subresource, which the experiment-controller doesn't hold. A generic
    StatefulSet backend is forbidden (0033 §15.3)."""

    def _contain(self, spec, variant) -> None:
        check_contract(spec, variant, self._ns)
        target = spec.injection.target
        want = POSTGRES_ALLOWLIST
        declared = (self._ns, target.kind, target.name, target.field)
        if declared != (want["namespace"], want["kind"], want["name"], want["field"]):
            raise ContainmentError(f"StatefulSet backend allows only {want}, not {declared}")
        if (
            type(variant) is not PostgresReplicasVariant
            or isinstance(variant.replicas, bool)
            or variant.replicas != want["to"]
        ):
            raise ContainmentError(f"StatefulSet/postgres may be set to {want['to']} only")

    def _write(self, expect: int, value: int, build=None) -> int:
        sts = _read(self._k, "statefulset", "StatefulSet", "postgres", self._ns)
        current = sts.get("spec", {}).get("replicas")
        if current != expect or isinstance(current, bool):
            raise FaultInjectionError(
                f"StatefulSet/postgres has replicas {current!r}, not {expect}: no-op or not the"
                " expected state"
            )
        sent = (build or _with_replicas)(sts, value)
        only_replicas_changed(sts, sent)
        self._k.replace([_for_put(sent)])
        return current

    def apply(self, spec, variant) -> Applied:
        self._contain(spec, variant)
        current = self._write(POSTGRES_ALLOWLIST["from"], variant.replicas)
        return Applied(self.refs(), captured={"replicas": current})

    def clear(self, fault) -> None:
        self._contain(fault.spec, fault.variant)
        self._write(fault.variant.replicas, fault.captured["replicas"])


def _with_replicas(sts: dict, value: int) -> dict:
    sent = copy.deepcopy(sts)
    sent.pop("status", None)
    sent["metadata"].pop("managedFields", None)
    sent["spec"]["replicas"] = value
    return sent


# --- Chaos Mesh backends ---------------------------------------------------------------------


class _ChaosBackend:
    backends = (CHAOS_MESH,)

    def __init__(self, kubectl, namespace: str, chaos_version: str, run_id: str | None) -> None:
        self._k = kubectl
        self._ns = namespace
        self._version = chaos_version
        self._run_id = run_id

    def _name(self) -> str:
        if not self._run_id:
            raise ContainmentError("a Chaos object is named from the run id, and none was given")
        return chaos_object_name(self._run_id)

    def chaos_ref(self) -> FaultBackendRef:
        if not isinstance(self._version, str) or not self._version:
            raise ContainmentError("the chaos-mesh backend carries its installed chart version")
        return FaultBackendRef(CHAOS_MESH, self._version)

    def clear(self, fault) -> None:
        check_contract(fault.spec, fault.variant, self._ns)
        _delete_chaos(self._k, fault.chaos)


class PodFailure(_ChaosBackend):
    """pod_failure: one PodChaos, created once (0033 §7.8). clear() deletes it."""

    def apply(self, spec, variant) -> Applied:
        mechanism = check_contract(spec, variant, self._ns)
        ref = ChaosRef(*POD_CHAOS, self._name(), self._ns)
        backend = self.chaos_ref()
        obj = pod_failure_chaos(ref.name, self._ns, mechanism.target.app, variant.duration_s)
        _create_chaos(self._k, obj, ref)
        return Applied((backend,), chaos=ref)


class PostgresNetworkDelay(_ChaosBackend):
    """postgres_network_delay: one NetworkChaos, no duration (0033 §7.9). clear() deletes it."""

    def apply(self, spec, variant) -> Applied:
        mechanism = check_contract(spec, variant, self._ns)
        ref = ChaosRef(*NETWORK_CHAOS, self._name(), self._ns)
        backend = self.chaos_ref()
        obj = network_delay_chaos(ref.name, self._ns, mechanism.target.app, variant.delay_ms)
        _create_chaos(self._k, obj, ref)
        return Applied((backend,), chaos=ref)


# --- the compound (0033 §7.7) ------------------------------------------------------------------


class PoolWithPostgresDelay(_ChaosBackend):
    """set_configmap_key_with_postgres_delay (db-pool-exhaustion), in exactly this order:
    1. create the postgres NetworkChaos delay (150 ms);
    2. PUT ConfigMap/db-pool-config max_pool_size "10" -> "1";
    3. rollout-restart Deployment/orders (the executor's template-annotation restart), so the
       new pool size is consumed. Default strategy: no Recreate.

    A failure after step 1 is compensated in reverse, with experiment-owned cleanup only, and
    the original failure is re-raised: the fault is never reported injected. A write that may
    have landed before its error is undone too: step 2's is read back (0037 §3), and after step
    3's the restored pool is consumed by one more orders restart (issue #8). A compensation that
    fails too raises FaultCompensationFailed, naming both."""

    backends = (CHAOS_MESH, KUBERNETES_API)

    def __init__(self, kubectl, namespace, chaos_version, run_id, clock: Callable[[], datetime]):
        super().__init__(kubectl, namespace, chaos_version, run_id)
        self._clock = clock

    def _contain(self, spec, variant) -> Mechanism:
        mechanism = check_contract(spec, variant, self._ns)
        target = spec.injection.target
        declared = (target.kind, target.name, target.key, target.restart, target.app)
        if declared != ("ConfigMap", "db-pool-config", "max_pool_size", "orders", "postgres"):
            raise ContainmentError(f"the pool compound allows only db-pool-config, not {declared}")
        if type(variant) is not PoolDelayVariant or str(variant.max_pool_size) != "1":
            raise ContainmentError(f"the pool compound injects max_pool_size 1 only, not {variant}")
        return mechanism

    def _read_pool(self) -> tuple[dict, str | None]:
        cm = _read(self._k, "configmap", "ConfigMap", "db-pool-config", self._ns)
        data = cm.get("data")
        if not isinstance(data, dict):
            raise FaultInjectionError("ConfigMap/db-pool-config has no data")
        return cm, data.get("max_pool_size")

    def _set_pool(self, expect: str, value: str) -> None:
        cm, current = self._read_pool()
        if current != expect:
            raise FaultInjectionError(
                f"ConfigMap/db-pool-config max_pool_size is {current!r}, not {expect!r}"
            )
        cm["data"]["max_pool_size"] = value
        self._k.replace([_for_put(cm)])

    def _restart(self) -> None:
        restart_deployment(self._k, self._ns, "orders", self._clock())

    def _restore_and_restart(self, injected: str) -> None:
        """Step 3's compensation: the healthy pool size back, then one more orders restart, so
        no pod started by an uncertain step-3 restart keeps the injected value. A restore that
        errors may still have been stored (a timeout after apply): it is read back, and if the
        healthy value is there the restart still runs (decision 0038 §3)."""
        try:
            self._set_pool(injected, DB_POOL_HEALTHY)
        except Exception:
            _, current = self._read_pool()
            if current != DB_POOL_HEALTHY:
                raise
        self._restart()

    def _restore_if_written(self, injected: str) -> None:
        """A failed ConfigMap write may still have reached the server (a timeout after it was
        stored). Read it back: if it holds the injected value, restore the healthy one."""
        _, current = self._read_pool()
        if current == injected:
            self._set_pool(injected, DB_POOL_HEALTHY)

    def apply(self, spec, variant) -> Applied:
        mechanism = self._contain(spec, variant)
        ref = ChaosRef(*NETWORK_CHAOS, self._name(), self._ns)
        backends = (self.chaos_ref(), FaultBackendRef(KUBERNETES_API, None))
        injected = str(variant.max_pool_size)
        # The frozen pre-state, read before anything is written: no step runs on another one.
        _, current = self._read_pool()
        if current != DB_POOL_HEALTHY:
            raise FaultInjectionError(
                f"ConfigMap/db-pool-config max_pool_size is {current!r}, not the healthy"
                f" {DB_POOL_HEALTHY!r}: no-op or not the desired state"
            )
        chaos = network_delay_chaos(ref.name, self._ns, mechanism.target.app, variant.delay_ms)
        # Step 1. A create that may have landed before its error is deleted again.
        _create_chaos(self._k, chaos, ref)
        # Step 2.
        try:
            self._set_pool(DB_POOL_HEALTHY, injected)
        except Exception as exc:
            _compensate(
                exc,
                [
                    (
                        f"restore max_pool_size {DB_POOL_HEALTHY!r} if the write landed",
                        lambda: self._restore_if_written(injected),
                    ),
                    ("delete the run's NetworkChaos", lambda: _delete_chaos(self._k, ref)),
                ],
            )
        # Step 3. The restart PUT may have reached the server before the error (a timeout after
        # it was stored), so new orders pods may already be starting on pool size 1. Restoring
        # "10" alone wouldn't reach them: orders is restarted once more on the restored value,
        # through the same restart (a value strictly later than the uncertain one), and only
        # then is the NetworkChaos deleted (issue #8; 0037 §3's reasoning for step 2). The
        # restart runs only once the restore has succeeded: restarting on "1" undoes nothing.
        try:
            self._restart()
        except Exception as exc:
            _compensate(
                exc,
                [
                    (
                        f"restore max_pool_size {DB_POOL_HEALTHY!r}, then restart orders on it",
                        lambda: self._restore_and_restart(injected),
                    ),
                    ("delete the run's NetworkChaos", lambda: _delete_chaos(self._k, ref)),
                ],
            )
        return Applied(
            backends, captured={"max_pool_size": current, "injected": injected}, chaos=ref
        )

    def clear(self, fault) -> None:
        """0033 §16: delete the NetworkChaos, restore the captured key, restart orders so the
        restored value is consumed."""
        self._contain(fault.spec, fault.variant)
        _delete_chaos(self._k, fault.chaos)
        _, current = self._read_pool()
        if current == fault.captured["max_pool_size"]:
            return  # patch_configmap remediated it, and its composite restart consumed it
        self._set_pool(fault.captured["injected"], fault.captured["max_pool_size"])
        self._restart()


def _compensate(original: Exception, steps: list[tuple[str, Callable[[], None]]]):
    """Undo a partial compound injection, then re-raise the original failure. Every step is
    attempted; any that fails turns the outcome into FaultCompensationFailed."""
    failures = []
    for what, step in steps:
        try:
            step()
        except Exception as exc:
            failures.append(f"{what}: {type(exc).__name__}: {exc}")
    if failures:
        raise FaultCompensationFailed(
            f"injection failed ({type(original).__name__}: {original}); compensation failed:"
            f" {'; '.join(failures)}"
        ) from original
    original.add_note("compensated: " + ", ".join(what for what, _ in steps))
    raise original
