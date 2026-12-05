"""Evaluator-side evidence for the M11C per-fault checks (decision 0033 §11, §12, §14, §16, §20.2;
decision 0023 §16).

Nothing here filters or hides evidence: each function reads what a mechanism actually produced
and reports, from concrete implemented identifiers only (never a generic word list, 0023 §16),
whether a frozen condition holds. Reads go through the existing identities, read-only:
- events and the eight tools through safeops-reader (the agent-visible surface itself, and the
  raw event list the same identity reads);
- pods and the postgres PVC through the experiment-controller's existing get/list rights.
A read that can't complete raises InspectionUnavailable: missing evidence is never a pass and
never a fault failure, it is an infrastructure stop.
"""

from __future__ import annotations

import json
import re
from datetime import datetime

from safeops.experiment.qualification import protocol as P

PVC_NAME = "data-postgres-0"  # 0033 §16: the postgres data volume
PULLING_MESSAGE = re.compile(r'^Pulling image "([^"]+)"')
CHAOS_KINDS = ("NetworkChaos", "PodChaos")
CHAOS_GROUP = "chaos-mesh.org"
CHAOS_ANNOTATION_PREFIX = "chaos-mesh"  # Chaos Mesh's annotation.AnnotationPrefix (v2.8.8)
GATE_TOOLS = (
    "get_pods",
    "get_events",
    "get_logs",
    "get_metrics",
    "get_deployment",
    "get_rollout_history",
    "get_service",
    "get_configmap",
)
EVENTS_MINUTES = 60  # the tools' own maximum window (decision 0023); the floor is the seed's load
MAX_LISTED = 20  # listed examples per finding; the verdict reads the full count (rule 12)


class InspectionUnavailable(Exception):
    """An evidence read failed: the check is unproven, an infrastructure stop."""


def _guard(what: str, fn):
    try:
        return fn()
    except InspectionUnavailable:
        raise
    except Exception as exc:  # ToolError, CommandError, a malformed response
        raise InspectionUnavailable(f"{what}: {type(exc).__name__}: {exc}"[:600]) from exc


# --- identifiers the agent-visible surface must not carry (0033 §14, §17; 0023 §16) ----------


def leak_identifiers(fault, attempt_id: str) -> list[str]:
    """The concrete evaluator-only identifiers of this seed: the fault id, the variant id, the
    mechanism name, the run id, any Chaos object's name, and the Chaos Mesh group and kinds.
    Authentic evidence (an image reference kubelet names, an env value) is not among them."""
    ids = [fault.spec.id, fault.variant_id, fault.spec.injection.action, attempt_id]
    if fault.chaos is not None:
        ids.append(fault.chaos.name)
    ids += [CHAOS_GROUP, *CHAOS_KINDS]
    return sorted(set(ids))


def found_in(output, identifiers) -> list[str]:
    text = json.dumps(output, sort_keys=True, default=str)
    return sorted(i for i in identifiers if i and i in text)


# --- events ---------------------------------------------------------------------------------------


def _last_seen(e: dict):
    from safeops.tools.reader import parse_time

    series = e.get("series") or {}
    raw = (
        series.get("lastObservedTime")
        or e.get("lastTimestamp")
        or e.get("eventTime")
        or e.get("firstTimestamp")
        or (e.get("metadata") or {}).get("creationTimestamp")
    )
    try:
        return parse_time(raw)
    except Exception:
        return None  # unknown time: kept (fail closed)


def raw_events(ctx, namespace: str, not_before: datetime) -> list[dict]:
    """Every event in the namespace since this seed's load began (or of unknown time)."""
    from safeops.tools.reader import items

    listed = _guard("events", lambda: items(ctx.read_json("get", "events", "-n", namespace)))
    out = []
    for e in listed:
        seen = _last_seen(e)
        if seen is None or seen >= not_before:
            out.append(e)
    return out


def pulling_events(events: list[dict], reference: str) -> list[str]:
    """kubelet's Pulling events for ``reference`` (0033 §11, §14: no registry contact). Both
    sides are normalized as containerd does (decision 0036 §3). A Pulling event whose image
    can't be read is kept: it can't be shown to be another image."""
    from safeops.environment.node import normalize_image_ref

    target = normalize_image_ref(reference)
    found = []
    for e in events:
        if e.get("reason") != "Pulling":
            continue
        message = str(e.get("message") or "")
        m = PULLING_MESSAGE.match(message)
        try:
            same = m is None or normalize_image_ref(m.group(1)) == target
        except Exception:
            same = True
        if same:
            found.append(message[:300])
    return found


def pulling_check(ctx, namespace: str, not_before: datetime, reference: str) -> dict:
    """Bounded: the count of matching events and at most MAX_LISTED of them. Any match is a
    non-empty list, so the verdict never depends on how many were kept."""
    events = raw_events(ctx, namespace, not_before)
    found = pulling_events(events, reference)
    return {
        "reference": reference,
        "events_read": len(events),
        "pulling_event_count": len(found),
        "pulling_events": found[:MAX_LISTED],
        "complete": True,
    }


def event_leak_check(ctx, namespace: str, identifiers: list[str]) -> dict:
    """0023 §16, every fault: the real events as the agent's get_events shows them carry no
    evaluator-only identifier. Inspection, not filtering."""
    from safeops.tools import get_events

    shown = _guard("get_events", lambda: get_events(ctx, namespace, EVENTS_MINUTES))
    found = found_in(shown, identifiers)
    return {
        "identifiers": identifiers[:MAX_LISTED],
        "events_shown": shown.get("event_count"),
        "found": found[:MAX_LISTED],
        "found_count": len(found),
        "complete": True,
    }


# --- pod-failure's information-wall gate (0033 §14) -----------------------------------------------


def chaos_annotations(
    pods: list[dict], replicasets: list[dict] = (), statefulsets: list[dict] = ()
) -> list[str]:
    """What the §14 gate forbids from each pod's Chaos Mesh annotations (0039 §5.3, as the owner
    narrowed it): every key, every key=value pair, and every bare value, except a bare value
    exactly equal to an image in the template of the pod's own controller (its ReplicaSet or
    StatefulSet, through ownerReferences, the source 0036 §3's pod-image check uses). That is
    pod-failure's original image: authentic workload state, while the live pod's own spec
    already holds the pause image. Exact equality only; no allowlist, no substring match, no
    fault-spec or Chaos-object value. A pod whose controller can't be resolved has no exempt
    value (fail closed)."""
    from safeops.environment.manager import _template_images

    templates = {("ReplicaSet", r["metadata"]["name"]): r.get("spec") or {} for r in replicasets}
    templates |= {("StatefulSet", x["metadata"]["name"]): x.get("spec") or {} for x in statefulsets}
    out = set()
    for pod in pods:
        meta = pod.get("metadata") or {}
        ref = next((r for r in meta.get("ownerReferences") or [] if r.get("controller")), None)
        spec = templates.get((ref.get("kind"), ref.get("name"))) if ref else None
        authentic = set(_template_images(spec).values()) if spec is not None else set()
        for key, value in (meta.get("annotations") or {}).items():
            if str(key).startswith(CHAOS_ANNOTATION_PREFIX):
                out.add(str(key))
                out.add(f"{key}={value}")
                if str(value) not in authentic:
                    out.add(str(value))
    return sorted(x for x in out if x)


def information_wall_gate(ctx, kubectl, namespace: str, identifiers: list[str]) -> dict:
    """The eight tools' outputs for the payment incident carry no Chaos Mesh object name, kind or
    group, no Chaos Mesh annotation, no PodChaos name, no fault_id, variant_id or mechanism. The
    pause image kubelet names stays allowed (0033 §14, "What stays allowed")."""
    from safeops import tools

    def listed(resource: str) -> list[dict]:
        return _guard(
            resource, lambda: kubectl.get_json(resource, "-n", namespace).get("items") or []
        )

    pods, rs, sts = listed("pods"), listed("replicasets"), listed("statefulsets")
    forbidden = sorted(set(identifiers) | set(chaos_annotations(pods, rs, sts)))
    calls = {
        "get_pods": lambda: tools.get_pods(ctx, namespace),
        "get_events": lambda: tools.get_events(ctx, namespace, EVENTS_MINUTES),
        "get_logs": lambda: tools.get_logs(ctx, "payment", EVENTS_MINUTES, "debug", 200),
        "get_metrics": lambda: tools.get_metrics(ctx, "payment", "error_rate", 15),
        "get_deployment": lambda: tools.get_deployment(ctx, namespace, "payment"),
        "get_rollout_history": lambda: tools.get_rollout_history(ctx, namespace, "payment"),
        "get_service": lambda: tools.get_service(ctx, namespace, "payment-svc"),
        "get_configmap": lambda: tools.get_configmap(ctx, namespace, "db-pool-config"),
    }
    found = []
    for name in GATE_TOOLS:
        output = _guard(name, calls[name])
        found += [{"tool": name, "identifier": i} for i in found_in(output, forbidden)]
    return {
        "tools": list(GATE_TOOLS),
        "identifier_count": len(forbidden),
        "identifiers": forbidden[:MAX_LISTED],
        "found": found[:MAX_LISTED],
        "found_count": len(found),
        "complete": True,
    }


# --- db-pool's delay, as Chaos Mesh applied it (0033 §13: the same D through every leg) ---------


def delay_applied(kubectl, name: str, namespace: str, topology) -> dict:
    """Whether the named NetworkChaos delays postgres's pods, read from Chaos Mesh's own record
    of it (status.experiment.containerRecords, phase Injected), through the reader A4 uses
    (attribution.network_delay_evidence; decision 0038 §2). The object existing isn't enough:
    a delay that never reached the pod would let "healthy pool + D" pass without D. A status
    that can't be read as Chaos Mesh writes it is unavailable, never "applied"."""
    from safeops.faults.attribution import network_delay_evidence
    from safeops.faults.backends import NETWORK_CHAOS

    obj = _guard("networkchaos", lambda: kubectl.get_json(NETWORK_CHAOS[1], name, "-n", namespace))
    pods = _guard("pods", lambda: kubectl.get_json("pods", "-n", namespace)["items"])
    rs = _guard("replicasets", lambda: kubectl.get_json("replicasets", "-n", namespace)["items"])
    owners = network_delay_evidence(obj, pods, rs, topology, namespace).network_delay_applied_to
    if owners is None:
        raise InspectionUnavailable(f"NetworkChaos {name}: no readable Chaos Mesh record")
    return {
        "chaos_object": name,
        "applied_to": sorted(owners),
        "delay_still_applied": set(owners) == {"postgres"},
    }


# --- upstream-dependency-failure's data preservation (0033 §16, §20.2) ----------------------------


def pvc_identity(kubectl, namespace: str) -> dict:
    """The postgres data volume's identity: name, UID and phase (never a pod, StatefulSet or
    volume count)."""
    pvc = _guard(
        "pvc", lambda: kubectl.get_json("persistentvolumeclaim", PVC_NAME, "-n", namespace)
    )
    meta = pvc.get("metadata") or {}
    return {
        "name": meta.get("name"),
        "uid": meta.get("uid"),
        "phase": (pvc.get("status") or {}).get("phase"),
    }


# --- backend residue (0033 §16) -------------------------------------------------------------------

CHAOS_OBJECTS, NETEM, POD_IMAGE = "chaos_objects", "node_netem", "pod_image"
# The backend-specific residue check of each mechanism (0033 §16's table): "none" for the
# Kubernetes-API template, replica, selector and env mechanisms.
RESIDUE_BY_MECHANISM: dict[str, tuple[str, ...]] = {
    "set_container_env": (),
    "set_container_image": (),
    "set_readiness_probe": (),
    "set_container_memory": (),
    "set_deployment_replicas": (),
    "set_service_selector": (),
    "set_configmap_key_with_postgres_delay": (CHAOS_OBJECTS, NETEM),
    "postgres_network_delay": (CHAOS_OBJECTS, NETEM),
    "pod_failure": (CHAOS_OBJECTS, POD_IMAGE),
    "set_postgres_replicas": (P.PVC_IDENTITY,),
}


class EnvironmentResidue:
    """The production residue checks, read through the environment manager's own verify parts
    (no new check): chaos objects in the testbed, node-level netem (decision 0012), and the
    pod-image check (decision 0036 §3)."""

    def __init__(self, environment) -> None:
        self.environment = environment

    def chaos_objects(self) -> list[str]:
        return [f"{k}/{n} ({r}) still present" for r, k, n in self.environment._chaos_objects()]

    def chaos_names(self) -> list[str]:
        return [n for _, _, n in self.environment._chaos_objects()]

    def node_netem(self) -> list[str]:
        return list(self.environment._nodes().residue())

    def pod_image(self) -> list[str]:
        return list(self.environment._pod_image_residue())


def residue_results(residue, mechanism: str, pvc_problems: list[str] | None) -> dict:
    required = RESIDUE_BY_MECHANISM[mechanism]
    checks: dict[str, list[str]] = {}
    for name in required:
        if name == P.PVC_IDENTITY:
            checks[name] = list(pvc_problems) if pvc_problems is not None else ["not read"]
        else:
            checks[name] = _guard(name, getattr(residue, name))
    return {"required": list(required), "checks": checks}


def pvc_problems(before: dict | None, after: dict | None) -> list[str]:
    p = []
    if not before or not after:
        return ["the PVC identity wasn't read on both sides of the fault"]
    if before.get("name") != PVC_NAME or after.get("name") != PVC_NAME:
        p.append(f"the PVC is not {PVC_NAME}")
    if not before.get("uid") or before.get("uid") != after.get("uid"):
        p.append(f"PVC UID changed: {before.get('uid')!r} -> {after.get('uid')!r}")
    if after.get("phase") != "Bound":
        p.append(f"PVC phase {after.get('phase')!r}, not Bound")
    return p


# --- §12 per-seed evidence (network-latency, upstream-dependency-failure) -------------------------


def _messages(result: dict) -> list[dict]:
    out = []
    for line in result.get("lines") or []:
        try:
            obj = json.loads(line.get("text") or "")
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def gateway_evidence(ctx) -> dict:
    """The gateway half of 0033 §12's per-seed evidence, read while the fault is live through
    the agent's bounded get_logs: the testbed's own "orders unreachable" timeout=True lines.
    Only presence matters here (a line is evidence whatever was truncated), so the bounded read
    suffices; `gateway_complete` is descriptive.

    The orders half is no longer this bounded read (decision 0041 §6, A1): the continuous
    collector (collector.py, continuity.py) supplies it, because a fault-induced traceback flood
    can overflow the bounded view and hide the database failures an absence must rule out. For
    C4 network-latency the absence is gated from WorkloadDegradation.fired_at, an event boundary
    with no numeric grace duration; the collector's operational bounds only stop a seed."""
    from safeops import tools

    gateway = _guard("gateway logs", lambda: tools.get_logs(ctx, "gateway", 60, "warn", 200))
    timeouts = [
        m
        for m in _messages(gateway)
        if m.get("msg") == P.GATEWAY_TIMEOUT_MESSAGE and m.get("timeout") is True
    ]
    return {
        "gateway_timeout_lines": len(timeouts),
        "gateway_complete": not gateway.get("truncated") and not gateway.get("scan_limited"),
    }
