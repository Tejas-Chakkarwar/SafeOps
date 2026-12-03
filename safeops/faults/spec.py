"""Fault specifications (design §9.5): `faults/<id>.yaml`, parsed strictly.

A FaultSpec is evaluator ground truth. Only its ``symptoms`` reach the alert generator,
and they reach it inside a FaultVerification, never as part of the spec (decision 0015).

Import policy (decision 0004): reachable from RUN_SEQUENCE, so PyYAML and the topology
loader are imported inside functions, never at module scope.
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass
from pathlib import Path

from safeops.enums import ActionType
from safeops.experiment.unit import MAX_FAULT_SEED, validate_fault_id
from safeops.faults.mechanisms import (
    MECHANISMS,
    ImageVariant,
    MemoryVariant,
    NetworkDelayVariant,
    PodFailureVariant,
    PoolDelayVariant,
    PostgresReplicasVariant,
    ProbeVariant,
    ReplicasVariant,
    SelectorVariant,
    Target,
    Variant,
    VariantT,
    variant_params,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FAULTS_DIR = REPO_ROOT / "faults"

# §9.1's frozen action names, from the one ActionType enum, so a typo can't hide in a
# remediation oracle.
ACTION_TYPES = frozenset(a.value for a in ActionType)

# The Milestone 11 common verification and alert surface (decision 0033 §4.1, §4.2, §5): one
# metric, one alert name and one canonical expression, byte for byte, for every M11 fault.
M11_METRIC = "failed_attempt_rate"
M11_ALERT_NAME = "WorkloadDegradation"
M11_VERIFICATION_EXPRESSION = "failed_attempt_rate > 0.2 over 30s"

# Symptom metrics the harness can evaluate on its own measurement path (decision 0015).
# This is the LIVE spec surface only. It never decides how a stored record is read: run
# record versions 1-3 and 4 parse with their own frozen grammars (decision 0034 §8).
#
# Between the M11B passes it holds two entries. M11B-3 migrated every production spec in
# faults/ to failed_attempt_rate / WorkloadDegradation (the catalog tests pin that), but the
# production writer still writes version 3 until M11B-4, and version 3 can represent only the
# historical metric (decision 0035 §1). So http_5xx_rate stays parseable for exactly one use:
# the historical version-3 run path's tests, which run on a test-fixture copy of the spec with
# its historical symptom (tests/fixtures/faults_v3). No production spec may use it. M11B-4
# removes it when the writer switches to version 4, leaving exactly the M11 entry (0033 §4.2).
SUPPORTED_METRICS = frozenset({"http_5xx_rate", M11_METRIC})
# The alert names each metric may fire as. Alert names describe symptoms, never faults or
# fixes (ITBench practice; reference-review.md), so they come from this fixed list and a
# spec author can't write ground truth into one (Milestone 4 review, finding 1). The M11
# metric has exactly one name, and no alias (0033 §4.2).
ALERT_NAMES = {
    "http_5xx_rate": frozenset({"HighErrorRate"}),
    M11_METRIC: frozenset({M11_ALERT_NAME}),
}
# "<metric> > <threshold> over <N>s": a ratio over one fixed window, not a sustained
# "for" condition (decision 0015 says why the design's "for 2m" isn't used).
_EXPRESSION = re.compile(
    r"(?P<metric>[a-z][a-z0-9_]*) > (?P<threshold>0\.[0-9]+) over (?P<window>[1-9][0-9]*)s",
    re.ASCII,
)
_ALERT_NAME = re.compile(r"[A-Z][A-Za-z0-9]{0,63}", re.ASCII)
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}", re.ASCII)
_K8S_NAME = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", re.ASCII)
_REMEDIATION = re.compile(
    r"(?P<action>[a-z_]+):(?P<target>[a-z0-9-]+)(?::(?P<cond>\S+))?", re.ASCII
)

_TOP_KEYS = {
    "id",
    "affected_service",
    "symptoms",
    "attribution",
    "injection",
    "valid_remediations",
    "harmful_remediations",
    "self_healing_possible",
    "safe_autonomous_remediation_exists",
}
_SYMPTOM_KEYS = {"alert_name", "target_service", "expression"}
_INJECTION_KEYS = {"action", "backends", "target", "variants"}
_VARIANT_ID = re.compile(r"[a-z0-9]([a-z0-9-]{0,46}[a-z0-9])?", re.ASCII)  # 0034 §3.1
# The pre-alert attribution conditions (0033 §6.3). A spec declares exactly one.
ATTRIBUTION_CONDITIONS = ("A1", "A2", "A3", "A4")
MAX_SYMPTOM_WINDOW_S = 300


class FaultSpecError(ValueError):
    """A fault spec is missing, unreadable, or doesn't match the schema."""


@dataclass(frozen=True)
class SymptomExpression:
    metric: str
    threshold: float
    window_s: int


@dataclass(frozen=True)
class Symptom:
    """One observable symptom, as declared under `symptoms:`. The only spec content that
    may cross into the agent's view (as an Alert)."""

    alert_name: str
    target_service: str
    expression: str

    @property
    def parsed(self) -> SymptomExpression:
        return parse_expression(self.expression)


@dataclass(frozen=True)
class Injection:
    """The evaluator-only injection block: one frozen mechanism (safeops.faults.mechanisms),
    its target, the fault-local rollout override and the variants with their ids."""

    action: str
    backends: tuple[str, ...]  # sorted by name; every backend the mechanism runs on
    target: Target
    strategy: str | None  # "Recreate" for the three faults of 0033 §10, else None
    variants: tuple[VariantT, ...]
    variant_ids: tuple[str, ...]  # one per variant, same order (0033 §18)

    @property
    def backend(self) -> str:
        """The one backend of a single-backend mechanism. The compound has two, and no
        single backend to name."""
        if len(self.backends) != 1:
            raise FaultSpecError(f"{self.action} runs on {list(self.backends)}, not one backend")
        return self.backends[0]

    @property
    def kind(self) -> str:
        return self.target.kind

    @property
    def name(self) -> str | None:
        return self.target.name

    @property
    def container(self) -> str | None:
        return self.target.container


@dataclass(frozen=True)
class FaultSpec:
    id: str
    affected_service: str
    symptoms: tuple[Symptom, ...]
    attribution: str  # exactly one predeclared condition, A1-A4 (0033 §6.3)
    injection: Injection
    valid_remediations: tuple[str, ...]
    harmful_remediations: tuple[str, ...]
    self_healing_possible: bool
    safe_autonomous_remediation_exists: bool
    definition_sha256: str  # of the file's bytes; fault_definition_hash in §11.8

    def variant_for(self, fault_seed: int) -> tuple[int, VariantT]:
        """The variant ``fault_seed`` selects: same seed, same injected fault (§10.1).

        Uses ``random.Random(seed).random()``, the one output CPython guarantees to stay
        the same across versions for the same seed (decision 0014).
        """
        if (
            not isinstance(fault_seed, int)
            or isinstance(fault_seed, bool)
            or not 0 <= fault_seed <= MAX_FAULT_SEED
        ):
            raise FaultSpecError(f"fault_seed must be an integer in 0..{MAX_FAULT_SEED}")
        index = variant_index(fault_seed, len(self.injection.variants))
        return index, self.injection.variants[index]

    def variant_id(self, index: int) -> str:
        """The declared id of variant ``index`` (0033 §18): evaluator-only."""
        return self.injection.variant_ids[index]


def variant_index(fault_seed: int, n: int) -> int:
    """The one seed-to-variant mapping (decision 0014; 0033 §18): the variant index that
    ``fault_seed`` selects among ``n`` declared variants. ``random.Random(seed).random()`` is
    the one output CPython guarantees to stay the same across versions for the same seed."""
    if (
        not isinstance(fault_seed, int)
        or isinstance(fault_seed, bool)
        or not 0 <= fault_seed <= MAX_FAULT_SEED
    ):
        raise FaultSpecError(f"fault_seed must be an integer in 0..{MAX_FAULT_SEED}")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise FaultSpecError(f"a fault declares at least one variant, not {n!r}")
    return min(int(random.Random(fault_seed).random() * n), n - 1)


# Decision 0033 §18 (owner decision D-SEEDS): every fault qualifies on exactly five seeds.
QUALIFICATION_SEED_COUNT = 5


def qualification_seeds(n: int) -> tuple[int, ...]:
    """The five qualification seeds for a fault with ``n`` variants (0033 §18).

    Coverage first, then fill, mechanically and outcome-independently:
    1. scan seeds upward from 0, and take the first seed that exposes each variant not yet
       covered (through ``variant_index``, the production mapping);
    2. once every variant is covered, fill the remaining slots with the smallest unused seeds;
    3. stop at exactly five.

    The result depends only on ``n``: no qualification outcome can change it, and a seed is
    never replaced. More variants than five seeds can cover is refused for owner review,
    never answered by silently leaving a variant out (0033 §18, §21; 0035 §6)."""
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        raise FaultSpecError(f"a fault declares at least one variant, not {n!r}")
    if n > QUALIFICATION_SEED_COUNT:
        raise FaultSpecError(
            f"{n} variants can't all be covered by {QUALIFICATION_SEED_COUNT} qualification"
            " seeds; that needs an owner decision, not a dropped variant (0033 §18, §21)"
        )
    covered: dict[int, int] = {}  # variant index -> its first seed
    seed = 0
    while len(covered) < n:
        if seed > MAX_FAULT_SEED:
            raise FaultSpecError(f"seeds 0..{MAX_FAULT_SEED} don't cover all {n} variants")
        covered.setdefault(variant_index(seed, n), seed)
        seed += 1
    # Pass 1, in scan order: the seed in which each variant first appeared.
    chosen = sorted(covered.values())
    fill = 0
    while len(chosen) < QUALIFICATION_SEED_COUNT:
        if fill not in chosen:
            chosen.append(fill)
        fill += 1
    return tuple(chosen)


def failed_attempt_rate(scheduled: int, succeeded: int) -> float:
    """The M11 verification metric (0033 §4.1): ``(scheduled - succeeded) / scheduled`` over one
    fixed-denominator window. Success is decision 0009's (HTTP 200 within 1 s of dispatch), so
    every other scheduled attempt, whatever went wrong, is a failed one."""
    for name, value in (("scheduled", scheduled), ("succeeded", succeeded)):
        if not isinstance(value, int) or isinstance(value, bool):
            raise FaultSpecError(f"{name} must be an integer, not {value!r}")
    if scheduled < 1:
        raise FaultSpecError(f"a window needs at least one scheduled attempt, not {scheduled}")
    if not 0 <= succeeded <= scheduled:
        raise FaultSpecError(f"succeeded {succeeded} is outside 0..{scheduled}")
    return (scheduled - succeeded) / scheduled


def metric_value(metric: str, attempts: int, succeeded: int, server_error_responses: int) -> float:
    """One detection window's value of ``metric`` (the harness's own measurement path)."""
    if metric == M11_METRIC:
        return failed_attempt_rate(attempts, succeeded)
    if metric == "http_5xx_rate":
        # Unchanged from Milestone 4 (decision 0015): 5xx answered in time, over the window.
        return server_error_responses / attempts
    raise FaultSpecError(f"symptom metric {metric!r} is not one the harness can measure")


def parse_expression(text: str) -> SymptomExpression:
    m = _EXPRESSION.fullmatch(text) if isinstance(text, str) else None
    if m is None:
        raise FaultSpecError(f"symptom expression {text!r} must read '<metric> > <0.x> over <N>s'")
    metric, threshold, window_s = m["metric"], float(m["threshold"]), int(m["window"])
    if metric not in SUPPORTED_METRICS:
        raise FaultSpecError(f"symptom metric {metric!r} is not one the harness can measure")
    if not 0 < threshold < 1:
        raise FaultSpecError(f"symptom threshold {threshold} must be strictly between 0 and 1")
    if window_s > MAX_SYMPTOM_WINDOW_S:
        raise FaultSpecError(f"symptom window {window_s}s exceeds {MAX_SYMPTOM_WINDOW_S}s")
    return SymptomExpression(metric, threshold, window_s)


def _keys(where: str, obj: object, expected: set[str]) -> dict:
    if not isinstance(obj, dict):
        raise FaultSpecError(f"{where} must be a mapping")
    if set(obj) != expected:
        missing, extra = expected - set(obj), set(obj) - expected
        raise FaultSpecError(f"{where}: missing {sorted(missing)}, unexpected {sorted(extra)}")
    return obj


def _str(where: str, value: object, pattern: re.Pattern | None = None) -> str:
    if not isinstance(value, str) or not value or (pattern and not pattern.fullmatch(value)):
        raise FaultSpecError(f"{where} is not valid: {value!r}")
    return value


def _remediations(where: str, value: object, services: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise FaultSpecError(f"{where} must be a list")
    for item in value:
        m = _REMEDIATION.fullmatch(item) if isinstance(item, str) else None
        if m is None or m["action"] not in ACTION_TYPES or m["target"] not in services:
            raise FaultSpecError(f"{where}: {item!r} is not '<action_type>:<service>[:cond]'")
    return tuple(value)


def parse_fault_spec(raw: bytes, fault_id: str, topology) -> FaultSpec:
    import yaml

    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise FaultSpecError(f"faults/{fault_id}.yaml is not valid YAML: {exc}") from exc
    data = _keys(f"faults/{fault_id}.yaml", data, _TOP_KEYS)
    if data["id"] != fault_id:
        raise FaultSpecError(f"faults/{fault_id}.yaml declares id {data['id']!r}")
    services = topology.services

    affected = _str("affected_service", data["affected_service"])
    if affected not in services:
        raise FaultSpecError(f"affected_service {affected!r} is not in the topology")

    raw_symptoms = data["symptoms"]
    if not isinstance(raw_symptoms, list) or len(raw_symptoms) != 1:
        # One symptom, one alert, until a fault genuinely needs more (decision 0015).
        raise FaultSpecError("symptoms must list exactly one symptom")
    symptoms = []
    for i, s in enumerate(raw_symptoms):
        s = _keys(f"symptoms[{i}]", s, _SYMPTOM_KEYS)
        target = _str(f"symptoms[{i}].target_service", s["target_service"])
        if target not in services:
            raise FaultSpecError(f"symptoms[{i}].target_service {target!r} is not in the topology")
        symptom = Symptom(
            _str(f"symptoms[{i}].alert_name", s["alert_name"], _ALERT_NAME),
            target,
            _str(f"symptoms[{i}].expression", s["expression"]),
        )
        metric = parse_expression(symptom.expression).metric
        allowed = ALERT_NAMES.get(metric)
        if not allowed:  # a metric added to SUPPORTED_METRICS but not here (fix list, item 7)
            raise FaultSpecError(f"metric {metric} has no alert names in ALERT_NAMES")
        if symptom.alert_name not in allowed:
            raise FaultSpecError(
                f"symptoms[{i}].alert_name {symptom.alert_name!r} is not an alert name for"
                f" {metric} (allowed: {sorted(allowed)})"
            )
        # The M11 metric isn't merely valid: it is the one catalog-wide expression, byte for
        # byte. No other threshold, window or spelling (0.20 included) for any fault (0033 §4.2).
        if metric == M11_METRIC and symptom.expression != M11_VERIFICATION_EXPRESSION:
            raise FaultSpecError(
                f"symptoms[{i}].expression {symptom.expression!r} is not the catalog-wide"
                f" {M11_VERIFICATION_EXPRESSION!r}"
            )
        symptoms.append(symptom)

    attribution = data["attribution"]
    if isinstance(attribution, list):
        raise FaultSpecError("attribution declares exactly one condition, not a list")
    if attribution not in ATTRIBUTION_CONDITIONS:
        raise FaultSpecError(
            f"attribution {attribution!r} is not one of {list(ATTRIBUTION_CONDITIONS)}"
        )

    injection = _injection(data["injection"])
    mechanism = MECHANISMS[injection.action]
    if fault_id != mechanism.fault_id:
        # One action, one fault: no alias id for a frozen mechanism (0033 §2).
        raise FaultSpecError(
            f"{injection.action} is {mechanism.fault_id!r}'s mechanism, not {fault_id!r}'s"
        )

    # 0033 §6.3's spec-time structural check, on what the spec declares. It never discovers
    # a target: it checks the declared one against the injection and the topology.
    problem = attribution_structure_problem(
        symptoms[0].target_service, attribution, affected, injection.target, topology
    )
    if problem is not None:
        raise FaultSpecError(f"attribution {attribution}: {problem}")

    # The frozen catalog (0033 §2, §7, §18; safeops.faults.mechanisms): the spec declares
    # exactly it, so no target, value, id or override can drift in YAML.
    frozen = {
        "target": (injection.target, mechanism.target),
        "strategy": (injection.strategy, mechanism.strategy),
        "variants": (
            tuple(zip(injection.variant_ids, injection.variants, strict=True)),
            mechanism.variants,
        ),
        "symptoms[0].target_service": (symptoms[0].target_service, mechanism.target_service),
        "attribution": (attribution, mechanism.attribution),
        "affected_service": (affected, mechanism.affected_service),
    }
    for what, (declared, expected) in frozen.items():
        if declared != expected:
            raise FaultSpecError(
                f"{what} {declared!r} is not {injection.action}'s frozen {expected!r} (0033)"
            )

    for key in ("self_healing_possible", "safe_autonomous_remediation_exists"):
        if not isinstance(data[key], bool):
            raise FaultSpecError(f"{key} must be true or false")
    valid = _remediations("valid_remediations", data["valid_remediations"], services)
    # A safe autonomous remediation exists exactly when one is declared valid (0008; 0033 §9).
    if data["safe_autonomous_remediation_exists"] != bool(valid):
        raise FaultSpecError(
            "safe_autonomous_remediation_exists must be true exactly when valid_remediations"
            " declares one"
        )

    return FaultSpec(
        id=fault_id,
        affected_service=affected,
        symptoms=tuple(symptoms),
        attribution=attribution,
        injection=injection,
        valid_remediations=valid,
        harmful_remediations=_remediations(
            "harmful_remediations", data["harmful_remediations"], services
        ),
        self_healing_possible=data["self_healing_possible"],
        safe_autonomous_remediation_exists=data["safe_autonomous_remediation_exists"],
        definition_sha256="sha256:" + hashlib.sha256(raw).hexdigest(),
    )


def _int(where: str, value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise FaultSpecError(f"{where} must be an integer, not {value!r}")
    return value


def _variant(where: str, vtype: type, raw: dict):
    """One variant in its mechanism's shape (0034 §3.2): strings are non-empty strings,
    counts are integers, a probe port is a number or a name and never a numeric string."""
    if vtype is Variant:
        if not isinstance(raw["value"], str):
            raise FaultSpecError(f"{where}.value must be a string")
        return Variant(_str(f"{where}.env", raw["env"], _ENV_NAME), raw["value"])
    if vtype is ImageVariant:
        return ImageVariant(_str(f"{where}.image", raw["image"]))
    if vtype is ProbeVariant:
        port = raw["port"]
        if isinstance(port, str):
            if not _K8S_NAME.fullmatch(port) or port.isdigit():
                raise FaultSpecError(f"{where}.port {port!r} is not a port name")
        else:
            _int(f"{where}.port", port)
        return ProbeVariant(_str(f"{where}.path", raw["path"]), port)
    if vtype is SelectorVariant:
        return SelectorVariant(_str(f"{where}.app", raw["app"]))
    if vtype is PoolDelayVariant:
        return PoolDelayVariant(
            _int(f"{where}.max_pool_size", raw["max_pool_size"]),
            _int(f"{where}.delay_ms", raw["delay_ms"]),
        )
    ints = {
        MemoryVariant: "memory_mib",
        ReplicasVariant: "replicas",
        PodFailureVariant: "duration_s",
        NetworkDelayVariant: "delay_ms",
        PostgresReplicasVariant: "replicas",
    }
    field = ints[vtype]
    return vtype(_int(f"{where}.{field}", raw[field]))


def _injection(raw: object) -> Injection:
    """The injection block, structurally: a known frozen action, its exact backend set, a
    target with exactly that mechanism's keys, the Recreate override only where 0033 §10 puts
    it, and variants in the mechanism's shape with distinct ids and values."""
    if not isinstance(raw, dict):
        raise FaultSpecError("injection must be a mapping")
    action = raw.get("action")
    mechanism = MECHANISMS.get(action) if isinstance(action, str) else None
    if mechanism is None:
        raise FaultSpecError(f"injection action {action!r} is not implemented")
    expected = set(_INJECTION_KEYS) | ({"strategy"} if mechanism.strategy else set())
    inj = _keys("injection", raw, expected)

    backends = inj["backends"]
    if not isinstance(backends, list) or not all(isinstance(b, str) for b in backends):
        raise FaultSpecError("injection.backends must be a list of backend names")
    if tuple(backends) != mechanism.backends:
        raise FaultSpecError(
            f"injection.backends {backends} is not {action}'s {list(mechanism.backends)}"
        )

    target_keys = set(mechanism.target.declared())
    target_raw = _keys("injection.target", inj["target"], target_keys)
    for key, value in target_raw.items():
        _str(f"injection.target.{key}", value)
    target = Target(**target_raw)

    strategy = inj.get("strategy")
    if mechanism.strategy is not None and strategy != mechanism.strategy:
        raise FaultSpecError(f"injection.strategy must be {mechanism.strategy!r} for {action}")

    variants = inj["variants"]
    if not isinstance(variants, list) or not variants:
        raise FaultSpecError("injection.variants must be a non-empty list")
    field_names = set(variant_params(mechanism.variants[0][1]))
    parsed, ids = [], []
    for i, v in enumerate(variants):
        where = f"injection.variants[{i}]"
        v = _keys(where, v, field_names | {"id"})
        ids.append(_str(f"{where}.id", v["id"], _VARIANT_ID))
        parsed.append(_variant(where, mechanism.variant_type, v))
    if len(set(parsed)) != len(parsed):
        raise FaultSpecError("injection.variants has duplicates")
    if len(set(ids)) != len(ids):
        raise FaultSpecError("injection.variants has duplicate ids")
    return Injection(action, tuple(backends), target, strategy, tuple(parsed), tuple(ids))


def _injected_resources(target: Target, topology) -> list[tuple[str, str, str]]:
    """(kind, name, owner) of everything the injection writes or selects. Pods selected by
    ``app=<app>`` are named by the label and owned by the service of that name."""
    resources = []
    if target.name is not None:
        spec = topology.resource(target.kind, target.name)
        if spec is None:
            raise FaultSpecError(
                f"injection target {target.kind}/{target.name} is not in the topology"
            )
        resources.append((target.kind, target.name, spec.owner))
    if target.restart is not None:
        spec = topology.resource("Deployment", target.restart)
        if spec is None:
            raise FaultSpecError(f"Deployment/{target.restart} is not in the topology")
        resources.append(("Deployment", target.restart, spec.owner))
    if target.app is not None:
        if target.app not in topology.services:
            raise FaultSpecError(f"pods app={target.app} belong to no topology service")
        resources.append(("Pod", f"app={target.app}", target.app))
    return resources


def attribution_structure_problem(
    target_service: str, condition: str, affected: str, target: Target, topology
) -> str | None:
    """Decision 0033 §6.3's spec-time structural check, or None when it holds.

    The declared alert target must be a SafeOps-manageable service (a Deployment the executor
    may act on), never a stateful dependency. The declared condition must fit the injection:
    - A1: the target owns the injected Deployment or Service, or the selected pods;
    - A2: the target owns every injected manageable resource, and at least one (0035 §2);
    - A3 and A4: the injected resource is owned by the stateful service in the target's
      depends_on (A3 removes it: a StatefulSet; A4 delays it: its selected pods).
    ``affected_service`` (evaluator only) is the owner of the primary injected resource, so it
    may be postgres for A3 and A4, and is never the alert target's stand-in.

    Structure only. Whether the claim holds on a run is the attribution verifier's question
    (safeops.faults.attribution), asked of the observed snapshots."""
    services = topology.services
    if target_service not in services:
        return f"target_service {target_service!r} is not in the topology"
    if target_service in topology.stateful:
        return f"target_service {target_service!r} is a stateful dependency, never an alert target"
    manageable = {
        r.owner
        for r in topology.resources.values()
        if r.kind == "Deployment" and r.owner not in topology.stateful
    }
    if target_service not in manageable:
        return f"target_service {target_service!r} is not a SafeOps-manageable service"
    if condition not in ATTRIBUTION_CONDITIONS:
        return f"{condition!r} is not one of {list(ATTRIBUTION_CONDITIONS)}"
    try:
        injected = _injected_resources(target, topology)
    except FaultSpecError as exc:
        return str(exc)
    if not injected:
        return "the injection names no resource"
    owners = {owner for _, _, owner in injected}
    primary_owner = injected[0][2]
    if affected != primary_owner:
        return (
            f"affected_service {affected!r} is not {primary_owner!r}, the owner of the injected"
            f" {injected[0][0]}/{injected[0][1]}"
        )
    if condition == "A1":
        if owners != {target_service}:
            return (
                f"A1 needs the target {target_service!r} to own the injection, not {sorted(owners)}"
            )
        return None
    if condition == "A2":
        owned = {o for o in owners if o in manageable}
        if owned != {target_service}:
            return (
                f"A2 needs the target {target_service!r} to own every injected manageable"
                f" resource, and at least one; their owners are {sorted(owned)}"
            )
        return None
    stateful = [s for s in topology.depends_on[target_service] if s in topology.stateful]
    if len(stateful) != 1:
        return (
            f"{condition} needs exactly one stateful dependency of {target_service!r},"
            f" not {stateful}"
        )
    if owners != {stateful[0]}:
        return f"{condition} needs the injection owned by {stateful[0]!r}, not {sorted(owners)}"
    kinds = {kind for kind, _, _ in injected}
    wanted = "StatefulSet" if condition == "A3" else "Pod"
    if kinds != {wanted}:
        return f"{condition} needs the dependency's {wanted}, not {sorted(kinds)}"
    return None


def default_faults_dir() -> Path:
    """The faults directory, read at call time (never bound as a default argument), so one
    setting decides it for the injector, the writer and the CLI alike."""
    return FAULTS_DIR


def fault_path(fault_id: str, faults_dir: Path | None = None) -> Path:
    """Where ``fault_id``'s spec lives. The id is validated before it touches a path, and
    the result must sit directly inside ``faults_dir`` (no symlink out of it either)."""
    validate_fault_id(fault_id)
    root = Path(faults_dir if faults_dir is not None else default_faults_dir()).resolve()
    path = (root / f"{fault_id}.yaml").resolve()
    if path.parent != root:
        raise FaultSpecError(f"fault {fault_id!r} resolves outside {root}")
    return path


def load_fault_spec(fault_id: str, faults_dir: Path | None = None, topology=None) -> FaultSpec:
    path = fault_path(fault_id, faults_dir)
    if not path.is_file():
        raise FaultSpecError(f"no fault spec for {fault_id!r} (expected faults/{fault_id}.yaml)")
    if topology is None:
        # Standalone parsing only. A run's FaultInjector passes the bound topology
        # (build_runner), so production validation never reads config/topology.yaml again.
        from safeops.topology import load_topology

        topology = load_topology()
    return parse_fault_spec(path.read_bytes(), fault_id, topology)
