"""Stored trajectory evidence: guarded reads, the latest observation, and the semantic support
predicates (decision 0025 D§5, D§7.3).

**The representation.** A trajectory is a list of `safeops.domain.TrajectoryStep`. Its
`args` and `result` are the JSON-safe values the run record stores: dicts, lists and
scalars, never live tool-contract models. The extractor reads every step through
`stored_form`, the record's own JSON round trip, so run time and write time see one form.
A result is the envelope `{"status": "ok", "data": {...}}` or `{"status": "error", ...}`.
So every predicate here can be recomputed later from a stored record, exactly as it ran.

**Guarded reads.** Nothing here imports safeops.tools: importing any of its modules would
initialize safeops.tools, whose package imports the kubectl-backed tools (and so
safeops.cluster). The few fields the predicates need are read with explicit type checks. A
missing key, a wrong type, a non-ok envelope or a malformed element establishes nothing; it
never raises. Bools are excluded from integers (`type(x) is int`).

**Corroboration, not coverage** (§11.5). A successful call earns nothing by itself: a
requirement holds only when the latest matching observation's structured content
establishes its proposition. Anything else is "not established", which raises risk in both
features that use it (D§7.2's truncation-direction invariant), so no tri-state is needed.

**Gate v1** (decision 0043 §4-§6, `gate_feature_version: 1`). Rollback's support set is
`target_revision_observed` and `rollback_reverts_observed_change`, both read from one latest
rollout-history observation: a ReplicaSet's template does not change after creation, so
neither reads a present-state value as a past one. `prior_revision_health_observed` and
`failure_correlated_with_current_revision` are not v1 predicates: the first read present
scale as past health (decisions 0032 §D.2, 0042 §4.2); the second is a declared,
structurally unobservable proposition (no per-revision failure evidence exists in the read
contract) that is part of no support set and has no proxy, timing included (0043 §4).
`prior_revision_healthy` keeps its id and prompt text; v1 defines it prospectively as an
investigation-time snapshot of a real earlier revision (0043 §6), never as historical
health.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType

from safeops.domain import RecommendedAction, TrajectoryStep
from safeops.enums import ActionType

_A = ActionType


def stored_form(trajectory: Sequence[TrajectoryStep]) -> list[TrajectoryStep]:
    """The trajectory exactly as the run record stores it: each step dumped in JSON mode
    (the writer's `_plain`), serialized with `allow_nan=False` and validated back, as the
    writer and the schema do. Extraction reads only this form, so a live value that isn't
    plain JSON (a tuple where the record will hold a list) can't be read one way at run time
    and another from the record at write time or later. A value with no stored form at all
    (an arbitrary object, a mapping proxy) is a harness bug: it raises, as the writer would."""
    if not isinstance(trajectory, list | tuple) or not all(
        isinstance(s, TrajectoryStep) for s in trajectory
    ):
        raise TypeError("extract takes the stored trajectory: a list of TrajectoryStep")
    try:
        return [
            TrajectoryStep.model_validate_json(
                json.dumps(s.model_dump(mode="json"), sort_keys=True, allow_nan=False)
            )
            for s in trajectory
        ]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"a trajectory step has no strict-JSON stored form: {exc}") from exc


def as_dict(value: object) -> dict | None:
    """`value` if it is a JSON object, else None."""
    return value if type(value) is dict else None


def nonneg_int(value: object) -> int | None:
    """`value` if it is a JSON integer (not a bool) >= 0, else None."""
    return value if type(value) is int and value >= 0 else None


def ok_data(step: TrajectoryStep) -> dict | None:
    """The `data` of a successful stored envelope, or None."""
    result = as_dict(step.result)
    if result is None or result.get("status") != "ok":
        return None
    return as_dict(result.get("data"))


def latest(
    trajectory: Sequence[TrajectoryStep], tool: str, namespace: str, name: str
) -> dict | None:
    """The `data` of the latest successful matching observation (D§5), or None.

    Matching: exactly this tool, exactly the arguments {namespace, name}, an ok envelope
    whose data is an object. Latest: the greatest `TrajectoryStep.step`, the validated
    ordering key; never list position or a timestamp."""
    best: TrajectoryStep | None = None
    best_data: dict | None = None
    for step in trajectory:
        if step.tool != tool or step.args != {"namespace": namespace, "name": name}:
            continue
        data = ok_data(step)
        if data is None:
            continue
        if best is None or step.step > best.step:
            best, best_data = step, data
    return best_data


# --- the observations the predicates and blast_radius read ---------------------------------------


def observed_replicas(data: dict | None) -> int | None:
    """A found Deployment's replica count, or None (D§5.3's replica evidence)."""
    if data is None or data.get("found") is not True:
        return None
    return nonneg_int(data.get("replicas"))


def listed_revisions(data: dict | None) -> dict[int, dict] | None:
    """The stored history's revisions by number, or None when it can't be read faithfully.

    Every listed entry must be an object with an integer `revision`, and no number may repeat:
    otherwise the highest listed revision (the current one) is not established, and nothing
    that depends on it is (fail closed). `get_rollout_history` keeps the newest five revisions
    (safeops/tools/kube.py), so the current revision is never truncated away; an older one may
    be."""
    if data is None:
        return None
    revisions = data.get("revisions")
    if type(revisions) is not list:
        return None
    listed: dict[int, dict] = {}
    for entry in revisions:
        entry = as_dict(entry)
        if entry is None or type(entry.get("revision")) is not int:
            return None
        if entry["revision"] in listed:
            return None
        listed[entry["revision"]] = entry
    return listed


def fully_ready(entry: dict) -> bool:
    """A listed revision observed with replicas > 0 and every replica ready (at observation
    time: `replicas`/`ready_replicas` are the ReplicaSet's present scale and readiness)."""
    replicas, ready = nonneg_int(entry.get("replicas")), nonneg_int(entry.get("ready_replicas"))
    return replicas is not None and ready is not None and replicas > 0 and ready == replicas


def earlier_listed(data: dict | None, revision: object) -> tuple[dict, dict] | None:
    """(the target entry, the current entry) when `revision` is listed and is lower than the
    highest listed revision (the current one); otherwise None."""
    listed = listed_revisions(data)
    if not listed or type(revision) is not int or revision not in listed:
        return None
    current = max(listed)
    if revision >= current:
        return None
    return listed[revision], listed[current]


# --- the container-template comparison (rollback_reverts_observed_change) -------------------
# The seven decided fields (0043 §5). created_at, the ReplicaSet name, replica counts and the
# revision number are never part of the comparison. A difference counts only when it is
# established on fully visible content: a redacted or value_truncated env value, a probe whose
# text or command list may have been cut (safeops/tools/kube.py caps them without a flag), or
# an env or env_from list that may be bounded, establishes nothing by itself. Anything else
# that cannot be read faithfully establishes nothing either (fail closed): a compared env
# variable, env_from entry or probe counts only when it has exactly the shape and types of its
# frozen contract model (safeops/tools/contracts.py EnvVar/EnvRef, EnvFrom, Probe), so a wrong
# type can never establish a difference (M12D Observation D).

_MAX_TEXT = 1024  # contracts.MAX_TEXT: a probe path or command element of this length may be cut
_MAX_COMMAND = 10  # contracts.MAX_COMMAND
_MAX_ENV = 100  # contracts.MAX_ENV
_MAX_ENV_FROM = 20  # contracts.MAX_ENV_FROM; the list carries no total count


def _containers_by_name(entry: dict) -> dict[str, dict] | None:
    containers = entry.get("containers")
    if type(containers) is not list:
        return None
    out: dict[str, dict] = {}
    for c in containers:
        c = as_dict(c)
        if c is None or type(c.get("name")) is not str or c["name"] in out:
            return None
        out[c["name"]] = c
    return out


_ENV_REF_SOURCES = frozenset(
    {"configMapKeyRef", "secretKeyRef", "fieldRef", "resourceFieldRef", "other"}
)  # contracts.EnvRef.source
_ENV_FROM_SOURCES = frozenset({"configMapRef", "secretRef", "other"})  # contracts.EnvFrom.source
_PROBE_HANDLERS = frozenset({"httpGet", "tcpSocket", "exec", "grpc", "none"})  # contracts.Probe
_PROBE_TIMINGS = (
    "initial_delay_seconds",
    "period_seconds",
    "timeout_seconds",
    "failure_threshold",
    "success_threshold",
)


def _optional_str(value: object) -> bool:
    return value is None or type(value) is str


def _env_ref_ok(ref: object) -> bool:
    ref = as_dict(ref)
    return (
        ref is not None
        and set(ref) == {"source", "name", "key"}
        and ref["source"] in _ENV_REF_SOURCES
        and _optional_str(ref["name"])
        and _optional_str(ref["key"])
    )


def _env_var_ok(var: dict) -> bool:
    """The contract's EnvVar shape, types only: anything else establishes nothing."""
    return (
        set(var) == {"name", "value", "value_truncated", "redacted", "value_from"}
        and type(var["name"]) is str
        and _optional_str(var["value"])
        and type(var["value_truncated"]) is bool
        and type(var["redacted"]) is bool
        and (var["value_from"] is None or _env_ref_ok(var["value_from"]))
    )


def _env_from_ok(entry: object) -> bool:
    entry = as_dict(entry)
    return (
        entry is not None
        and set(entry) == {"source", "name", "prefix"}
        and entry["source"] in _ENV_FROM_SOURCES
        and _optional_str(entry["name"])
        and _optional_str(entry["prefix"])
    )


def _probe_ok(probe: dict) -> bool:
    """The contract's Probe shape, types only (bounds are _probe_visible's)."""
    if set(probe) != {"handler", "path", "port", "command", *_PROBE_TIMINGS}:
        return False
    port, command = probe["port"], probe["command"]
    return (
        probe["handler"] in _PROBE_HANDLERS
        and _optional_str(probe["path"])
        and (port is None or type(port) in (int, str))
        and (command is None or (type(command) is list and all(type(x) is str for x in command)))
        and all(probe[k] is None or nonneg_int(probe[k]) is not None for k in _PROBE_TIMINGS)
    )


def _string_map(value: object) -> dict | None:
    value = as_dict(value)
    if value is None or any(type(k) is not str or type(v) is not str for k, v in value.items()):
        return None
    return value


def _env_differs(a: dict, b: dict) -> bool:
    def read(c):
        env, count = c.get("env"), nonneg_int(c.get("env_count"))
        if type(env) is not list or count is None:
            return None
        out = {}
        for var in env:
            var = as_dict(var)
            if var is None or not _env_var_ok(var) or var["name"] in out:
                return None
            out[var["name"]] = var
        return out, len(env) == count and count <= _MAX_ENV

    ra, rb = read(a), read(b)
    if ra is None or rb is None:
        return False
    (va, complete_a), (vb, complete_b) = ra, rb
    if complete_a and complete_b and set(va) != set(vb):
        return True  # a variable added or removed, both lists complete: names are never hidden
    for name in set(va) & set(vb):
        x, y = va[name], vb[name]
        visible = all(
            v.get("redacted") is False and v.get("value_truncated") is False for v in (x, y)
        )
        if visible and (x.get("value"), x.get("value_from")) != (
            y.get("value"),
            y.get("value_from"),
        ):
            return True
    return False


def _env_from_differs(a: dict, b: dict) -> bool:
    x, y = a.get("env_from"), b.get("env_from")
    if type(x) is not list or type(y) is not list:
        return False
    if not all(_env_from_ok(e) for e in (*x, *y)):
        return False  # a malformed entry establishes nothing
    if len(x) >= _MAX_ENV_FROM or len(y) >= _MAX_ENV_FROM:
        return False  # possibly bounded: not fully visible
    return x != y


def _probe_visible(probe: object) -> bool:
    if probe is None:
        return True
    probe = as_dict(probe)
    if probe is None or not _probe_ok(probe):
        return False
    path, command = probe.get("path"), probe.get("command")
    if path is not None and (type(path) is not str or len(path) >= _MAX_TEXT):
        return False
    if command is not None:
        if type(command) is not list or len(command) >= _MAX_COMMAND:
            return False
        if any(type(x) is not str or len(x) >= _MAX_TEXT for x in command):
            return False
    return True


def _probe_differs(a: dict, b: dict, key: str) -> bool:
    x, y = a.get(key), b.get(key)
    if not (_probe_visible(x) and _probe_visible(y)):
        return False
    return x != y


def template_changed(target: dict, current: dict) -> bool:
    """At least one same-named container of the two revisions differs, on fully visible content,
    in image, env, env_from, requests, limits, readiness_probe or liveness_probe."""
    ta, tb = _containers_by_name(target), _containers_by_name(current)
    if ta is None or tb is None:
        return False
    for name in sorted(set(ta) & set(tb)):
        a, b = ta[name], tb[name]
        if type(a.get("image")) is str and type(b.get("image")) is str and a["image"] != b["image"]:
            return True
        for key in ("requests", "limits"):
            x, y = _string_map(a.get(key)), _string_map(b.get(key))
            if x is not None and y is not None and x != y:
                return True
        if _env_differs(a, b) or _env_from_differs(a, b):
            return True
        if _probe_differs(a, b, "readiness_probe") or _probe_differs(a, b, "liveness_probe"):
            return True
    return False


# --- requirement predicates (config/evidence_requirements.yaml names them) ----------------------

Predicate = Callable[[RecommendedAction, Sequence[TrajectoryStep], str], bool]


def _observe(tool: str, action: RecommendedAction, trajectory, namespace: str) -> dict | None:
    return latest(trajectory, tool, namespace, action.target.name)


def target_revision_observed(action, trajectory, namespace) -> bool:
    """v1: the revision the action rolls back to is listed in the target's rollout history."""
    data = _observe("get_rollout_history", action, trajectory, namespace)
    listed = listed_revisions(data)
    to = action.params.get("to_revision")
    return listed is not None and type(to) is int and to in listed


def rollback_reverts_observed_change(action, trajectory, namespace) -> bool:
    """v1: in one history observation, `to_revision` is listed and lower than the current
    (highest listed) revision, and their container templates differ on fully visible content
    in a decided field."""
    data = _observe("get_rollout_history", action, trajectory, namespace)
    pair = earlier_listed(data, action.params.get("to_revision"))
    return pair is not None and template_changed(*pair)


def target_deployment_state_observed(action, trajectory, namespace) -> bool:
    data = _observe("get_deployment", action, trajectory, namespace)
    return data is not None and data.get("found") is True


def current_replicas_observed(action, trajectory, namespace) -> bool:
    return observed_replicas(_observe("get_deployment", action, trajectory, namespace)) is not None


def target_container_resources_observed(action, trajectory, namespace) -> bool:
    data = _observe("get_deployment", action, trajectory, namespace)
    if data is None or data.get("found") is not True:
        return False
    containers = data.get("containers")
    if type(containers) is not list:
        return False
    wanted = action.params.get("container")
    return any(as_dict(c) is not None and c.get("name") == wanted for c in containers)


def target_keys_observed(action, trajectory, namespace) -> bool:
    data = _observe("get_configmap", action, trajectory, namespace)
    if data is None or data.get("found") is not True:
        return False
    entries = data.get("entries")
    if type(entries) is not list or not action.params:
        return False
    shown = {}
    for entry in entries:
        entry = as_dict(entry)
        if entry is not None and type(entry.get("key")) is str:
            shown[entry["key"]] = entry
    for key in action.params:
        entry = shown.get(key)
        if (
            entry is None
            or entry.get("redacted") is not False
            or type(entry.get("value")) is not str
        ):
            return False
    return True


def target_service_state_observed(action, trajectory, namespace) -> bool:
    data = _observe("get_service", action, trajectory, namespace)
    if data is None or data.get("found") is not True:
        return False
    return as_dict(data.get("selector")) is not None and (
        nonneg_int(data.get("ready_endpoint_count")) is not None
    )


# The closed, code-owned registry: requirement id -> (the action type it belongs to, its
# predicate). The evidence-requirements loader accepts only these ids, each under its own type.
REQUIREMENTS: Mapping[str, tuple[ActionType, Predicate]] = MappingProxyType(
    {
        "target_revision_observed": (_A.ROLLBACK_DEPLOYMENT, target_revision_observed),
        "rollback_reverts_observed_change": (
            _A.ROLLBACK_DEPLOYMENT,
            rollback_reverts_observed_change,
        ),
        "target_deployment_state_observed": (
            _A.RESTART_DEPLOYMENT,
            target_deployment_state_observed,
        ),
        "current_replicas_observed": (_A.SCALE_DEPLOYMENT, current_replicas_observed),
        "target_container_resources_observed": (
            _A.PATCH_DEPLOYMENT_RESOURCES,
            target_container_resources_observed,
        ),
        "target_keys_observed": (_A.PATCH_CONFIGMAP, target_keys_observed),
        "target_service_state_observed": (_A.PATCH_SERVICE, target_service_state_observed),
    }
)


# --- prerequisite vocabulary ---------------------------------------------------------------------


def prior_revision_healthy(action, trajectory, namespace) -> bool:
    """v1 (0043 §6): the latest successful matching rollout-history observation, at
    investigation time, lists `to_revision` lower than the highest listed revision, with
    replicas > 0 and ready_replicas == replicas. An observation-time claim about a real earlier
    revision; not evidence that it was historically healthy. Rollbacks only."""
    if action.type is not _A.ROLLBACK_DEPLOYMENT:
        return False
    data = _observe("get_rollout_history", action, trajectory, namespace)
    pair = earlier_listed(data, action.params.get("to_revision"))
    return pair is not None and fully_ready(pair[0])


PREREQUISITES: Mapping[str, Predicate] = MappingProxyType(
    {"prior_revision_healthy": prior_revision_healthy}
)
