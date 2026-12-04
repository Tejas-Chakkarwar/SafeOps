"""Fault injector (design §11.2; decisions 0014, 0015).

Injects one fault, deterministically from (fault_id, fault_seed), then proves its symptom
is observable before the agent starts. The proof is a measurement on the harness's own
path (the workload generator, never Prometheus; decision 0009): a fault that injects
cleanly but shows no symptom is silent non-injection, and the run is discarded (§11.2).

Runtime only: every Kubernetes call uses experiment-controller through the guarded
Kubectl wrapper, inside the testbed namespace. Never the admin credential.

Import policy (decision 0004): reachable from RUN_SEQUENCE, so safeops.cluster and the
workload module are imported inside the methods that need them.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from safeops.faults.backends import (
    NETWORK_CHAOS,
    Applied,
    ChaosRef,
    ContainmentError,
    DeploymentReplicas,
    DeploymentTemplate,
    FaultBackendRef,
    FaultCompensationFailed,
    FaultInjectionError,
    PodFailure,
    PoolWithPostgresDelay,
    PostgresNetworkDelay,
    PostgresReplicas,
    ServiceSelector,
    check_contract,
    image_lock_problem,
    loaded_image_refs,
)
from safeops.faults.mechanisms import ImageVariant, VariantT
from safeops.faults.spec import (
    FaultSpec,
    FaultSpecError,
    Injection,
    Symptom,
    Variant,
    load_fault_spec,
    metric_value,
)

__all__ = [  # re-exported: the runner and tests import them from here, as before M11B-3
    "Applied",
    "ChaosRef",
    "ContainmentError",
    "FaultBackendRef",
    "FaultCompensationFailed",
    "FaultInjectionError",
]

if TYPE_CHECKING:  # import policy (decision 0004): the workload module is loaded lazily
    from safeops.environment.workload import WindowMeasurement

# verify_fault_present measures at most this many detection windows before calling the
# fault silent. The first usually overlaps the rollout (decision 0015). A fixed count, so
# whether a run is discarded never depends on timing jitter (second review, finding 2).
VERIFY_MAX_WINDOWS = 3
# A between-window threshold, not a wall-clock cap: once this much time has passed, no
# *new* window starts. It is checked only after a window returns, so verification can run
# past it by up to one window (bounded by the collector's own poll timeout). Three 30 s
# windows take about 97 s (each ~32.4 s: scheduling, the 1 s deadline, the generator's
# 0.5 s settle, polling), so it only matters if the generator is unusually slow. The
# deterministic bound is VERIFY_MAX_WINDOWS (fix list, item 8; decision 0015).
VERIFY_NO_NEW_WINDOW_AFTER_S = 150.0


class BadImagePreflightFailed(FaultInjectionError):
    """bad-image-tag's gates refused the injection before any Kubernetes contact: a frozen
    reference is a loaded image, or the host-side node-cache preflight didn't PASS (0033 §11,
    §A3). Nothing was injected, no image was deleted and no other tag was chosen."""

    def __init__(self, message: str, preflight=None) -> None:
        super().__init__(message)
        self.preflight = preflight  # the ImageCachePreflight, evaluator evidence (or None)


class FaultVerificationFailed(Exception):
    """The symptom couldn't be *measured* (generator lost, inconsistent window). An
    infrastructure failure, distinct from a symptom that was measured and absent."""


class FaultNotPresent(Exception):
    """Silent non-injection: the symptom was measured and did not hold (§11.2). Raised by
    the runner before the agent starts; the run is discarded and counted."""


@dataclass(frozen=True)
class InjectedFault:
    """Evaluator ground truth about what was injected. Never crosses the wall (§6).

    It is the injection's result, and the run record's source for what was injected (0034
    §3; issue #6): ``variant_index``, ``variant_id`` and ``variant`` are the selection the
    injector made and applied, and ``backends`` the backends that actually completed (0003 F1;
    0034 §3.3), sorted by name: one for every mechanism but the db-pool compound, which has
    two. Only a completed injection builds one: a failed or compensated injection raises
    instead. The writer cross-checks the selection against the spec and seed (0034 §3.4) and
    never fills it in from them.

    ``backend`` is the single one, or None for the compound. ``captured`` is the pre-injection
    state clear() restores; ``chaos`` the run's Chaos object, if any, named from ``run_id``,
    the run's canonical id the runner passed (0033 §14)."""

    spec: FaultSpec
    fault_seed: int
    variant_index: int
    variant: VariantT
    previous_value: str | None  # set_container_env's replaced value; None for the others
    injected_at: datetime
    backend: FaultBackendRef | None
    backends: tuple[FaultBackendRef, ...] = ()
    captured: dict | None = None
    chaos: ChaosRef | None = None
    variant_id: str | None = None  # required: the declared id of the variant injected
    run_id: str | None = None  # the run id the injection was given (Chaos naming)

    def __post_init__(self) -> None:
        if not self.backends:
            if self.backend is None:
                raise ValueError("an injected fault names the backends that ran")
            object.__setattr__(self, "backends", (self.backend,))
        names = [b.name for b in self.backends]
        if names != sorted(names) or len(set(names)) != len(names):
            raise ValueError(f"backends {names} must be distinct and sorted by name")
        single = self.backends[0] if len(self.backends) == 1 else None
        if self.backend != single:
            raise ValueError("backend is the one backend that ran, or None for a compound")
        if not isinstance(self.variant_id, str) or not self.variant_id:
            raise ValueError("an injected fault names the id of the variant it injected")


@dataclass(frozen=True)
class SymptomObservation:
    """One detection window: the measured value of the symptom's metric."""

    window_id: str | None
    attempts: int
    server_error_responses: int
    value: float  # the symptom's metric over the window (metric_value)
    held: bool
    observed_at: datetime  # when the harness read the closed window
    # Attempts that succeeded (decision 0009), the count failed_attempt_rate is derived from
    # (0033 §4.1). Required on every observation, whatever the metric, so no producer can hand
    # on a window without it (decision 0035 §4). Evaluator evidence, never read by the alert
    # generator.
    succeeded: int

    def __post_init__(self) -> None:
        for name in ("attempts", "server_error_responses", "succeeded"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(f"SymptomObservation.{name} must be an integer, not {value!r}")
        if self.attempts < 1:
            raise ValueError(f"a detection window has at least one attempt, not {self.attempts}")
        if not 0 <= self.succeeded <= self.attempts:
            raise ValueError(f"succeeded {self.succeeded} is outside 0..{self.attempts}")
        if not 0 <= self.server_error_responses <= self.attempts - self.succeeded:
            raise ValueError(
                f"server_error_responses {self.server_error_responses} is outside 0..failed"
                f" ({self.attempts - self.succeeded})"
            )


@dataclass(frozen=True)
class FaultVerification:
    """What verify_fault_present established. It holds the declared symptom and the
    measurements, and deliberately no reference to the fault spec, so it is the only
    thing the alert generator ever receives (decision 0015)."""

    present: bool
    symptom: Symptom
    observations: tuple[SymptomObservation, ...]
    reason: str | None = None
    # The complete workload measurement of the window whose symptom held (decision 0028 §4):
    # the record's fault_verification_window. Set exactly when present; evidence only, never
    # read by the alert generator, and not the harm baseline (Rule 2).
    held_window: WindowMeasurement | None = None

    @property
    def held_observation(self) -> SymptomObservation | None:
        return next((o for o in self.observations if o.held), None)


class SetContainerEnv:
    """Kubernetes-API backend: set one plain env value in a Deployment's pod template.

    The value must already exist as a plain ``value`` (not ``valueFrom``): those are the
    values a rollback repairs (decision 0007). The change creates a new revision. Default
    strategy: bad-deployment-config never touches spec.strategy (0033 §10 rule 2).
    """

    name = "kubernetes-api"
    version: str | None = None  # the Kubernetes API itself; decision 0003 F1

    @property
    def backends(self) -> tuple[str, ...]:
        return (self.name,)

    def __init__(self, kubectl, namespace: str) -> None:
        self._k = kubectl
        self._ns = namespace

    def _env_entry(self, deploy: dict, injection: Injection, env: str) -> dict:
        containers = (
            deploy.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        )
        container = next((c for c in containers if c.get("name") == injection.container), None)
        if container is None:
            raise FaultInjectionError(
                f"Deployment/{injection.name} has no container {injection.container!r}"
            )
        matches = [e for e in container.get("env") or [] if e.get("name") == env]
        if len(matches) > 1:
            # Which duplicate the container sees isn't ours to guess: changing the "wrong"
            # one would report an injection that never happened (review finding 5).
            raise FaultInjectionError(
                f"{injection.name}/{injection.container} defines {env!r} {len(matches)} times"
            )
        entry = matches[0] if matches else None
        if entry is None or "valueFrom" in entry or not isinstance(entry.get("value"), str):
            raise FaultInjectionError(
                f"{injection.name}/{injection.container} has no plain env value {env!r} to change"
            )
        return entry

    def _set(self, injection: Injection, env: str, value: str, expect: str | None) -> str:
        deploy = self._k.get_json("deployment", injection.name, "-n", self._ns)
        entry = self._env_entry(deploy, injection, env)
        previous = entry["value"]
        if expect is not None and previous != expect:
            raise FaultInjectionError(
                f"{injection.name}/{injection.container} {env} changed since injection"
            )
        if previous == value:
            raise FaultInjectionError(
                f"setting {env} on {injection.name} would change nothing (silent non-injection)"
            )
        entry["value"] = value
        deploy.pop("status", None)
        deploy.get("metadata", {}).pop("managedFields", None)
        # resourceVersion stays: the PUT fails rather than overwrite a concurrent change.
        self._k.replace([deploy])
        return previous

    def apply(self, injection: Injection, variant: Variant) -> str:
        """Apply the variant; return the value it replaced."""
        return self._set(injection, variant.env, variant.value, None)

    def remove(self, injection: Injection, variant: Variant, previous_value: str) -> None:
        self._set(injection, variant.env, previous_value, variant.value)

    def inject(self, spec: FaultSpec, variant: Variant) -> Applied:
        check_contract(spec, variant, self._ns)  # before any contact
        previous = self.apply(spec.injection, variant)
        return Applied((FaultBackendRef(self.name, self.version),), previous_value=previous)

    def clear(self, fault: InjectedFault) -> None:
        check_contract(fault.spec, fault.variant, self._ns)
        inj = fault.spec.injection
        deploy = self._k.get_json("deployment", inj.name, "-n", self._ns)
        if self._env_entry(deploy, inj, fault.variant.env).get("value") == fault.previous_value:
            return  # already restored (rollback_deployment remediated it): nothing to clear
        self.remove(inj, fault.variant, fault.previous_value)


class FaultInjector:
    """Construction has no side effects: the cluster and workload are reached lazily."""

    def __init__(
        self,
        kubectl=None,
        workload=None,
        faults_dir: Path | None = None,
        topology=None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        no_new_window_after_s: float = VERIFY_NO_NEW_WINDOW_AFTER_S,
        cluster=None,
        image_preflight: Callable[[], object] | None = None,
        loaded_images: Callable[[], frozenset[str]] | None = None,
    ) -> None:
        self._kubectl = kubectl
        # bad-image-tag's gates (0033 §11, §A3). None: the real ones, built at first use from
        # the bound ClusterConfig. Tests pass fakes; neither is reached by any other fault.
        self._image_preflight = image_preflight
        self._loaded_images = loaded_images
        # The runner's bound ClusterConfig (build_runner): the runtime client is built from it
        # at first use. None (standalone and tests): config/cluster.yaml, read at first use.
        self._cluster = cluster
        self._workload = workload
        self._faults_dir = faults_dir
        self._topology = topology
        self._clock = clock
        self._wall_clock = wall_clock
        self.no_new_window_after_s = no_new_window_after_s
        self._namespace: str | None = None
        self.last_bad_image_preflight = None  # the bad-image gate's last result, as judged

    def _k(self):
        if self._kubectl is None:
            from safeops.cluster import Kubectl, Phase, load_cluster_config

            cfg = self._cluster if self._cluster is not None else load_cluster_config()
            self._kubectl = Kubectl(cfg, Phase.RUNTIME)
        return self._kubectl

    def _ns(self) -> str:
        if self._namespace is None:
            k = self._k()
            if getattr(k, "cfg", None) is not None:
                self._namespace = k.cfg.namespace
            elif self._cluster is not None:
                self._namespace = self._cluster.namespace
            else:
                from safeops.cluster import load_cluster_config

                self._namespace = load_cluster_config().namespace
        return self._namespace

    def _load_workload(self):
        if self._workload is None:
            from safeops.environment.workload import WorkloadGenerator

            self._workload = WorkloadGenerator()
        return self._workload

    def _cfg(self):
        k = self._k()
        if getattr(k, "cfg", None) is not None:
            return k.cfg
        if self._cluster is not None:
            return self._cluster
        from safeops.cluster import load_cluster_config

        return load_cluster_config()

    def _bad_image_gate(self, variant: VariantT) -> None:
        """Before any Kubernetes contact (0033 §11, §A3): the reference must not be a loaded
        image, and the B-2 host-side preflight must PASS on every eligible node. Anything else
        refuses the injection; nothing is deleted and no other tag is chosen."""
        if type(variant) is not ImageVariant:
            raise ContainmentError(f"the bad-image gate takes an image, not {variant!r}")
        loaded = (
            self._loaded_images()
            if self._loaded_images
            else loaded_image_refs(self._cfg().state_dir)
        )
        problem = image_lock_problem(variant.image, loaded)
        if problem is not None:
            raise BadImagePreflightFailed(problem)
        result = (
            self._image_preflight()
            if self._image_preflight
            else default_bad_image_preflight(self._cfg())
        )
        # Evaluator evidence for the M11C bundle (0033 §A3, "recorded in the M11C qualification
        # bundle"): the result the gate just judged, kept as read. Changes no decision here.
        self.last_bad_image_preflight = result
        if getattr(result, "status", None) != "PASS":
            raise BadImagePreflightFailed(
                f"bad-image cache preflight {getattr(result, 'status', None)}:"
                f" {getattr(result, 'detail', '')}",
                result,
            )

    def _backend(self, spec: FaultSpec, run_id: str | None = None, variant=None):
        """The one typed backend of the spec's frozen action. Unknown fails closed. Building it
        contacts nothing."""
        action = spec.injection.action
        k, ns = self._k(), self._ns()
        if action == "set_container_env":
            backend = SetContainerEnv(k, ns)
        elif action in DeploymentTemplate.TYPES:
            gate = None
            if action == "set_container_image":
                gate = lambda: self._bad_image_gate(variant)  # noqa: E731
            backend = DeploymentTemplate(k, ns, before_write=gate)
        elif action == "set_deployment_replicas":
            backend = DeploymentReplicas(k, ns)
        elif action == "set_service_selector":
            backend = ServiceSelector(k, ns)
        elif action == "set_postgres_replicas":
            backend = PostgresReplicas(k, ns)
        elif action in ("pod_failure", "postgres_network_delay"):
            cls = PodFailure if action == "pod_failure" else PostgresNetworkDelay
            backend = cls(k, ns, self._cfg().chaos_mesh_version, run_id)
        elif action == "set_configmap_key_with_postgres_delay":
            backend = PoolWithPostgresDelay(
                k, ns, self._cfg().chaos_mesh_version, run_id, self._wall_clock
            )
        else:
            raise FaultSpecError(f"injection {spec.injection.backends}/{action} is not implemented")
        # Defensive: a backend class that runs other backends than the spec declares would
        # mislabel run provenance (0003 F1).
        if tuple(backend.backends) != tuple(spec.injection.backends):
            raise FaultSpecError(
                f"spec names backends {list(spec.injection.backends)} but"
                f" {list(backend.backends)} was selected"
            )
        return backend

    def load(self, fault_id: str) -> FaultSpec:
        return load_fault_spec(fault_id, self._faults_dir, self._topology)

    def inject(self, fault_id: str, fault_seed: int, *, run_id: str | None = None) -> InjectedFault:
        """Inject the fault deterministically from (fault_id, fault_seed); return InjectedFault.
        ``run_id`` names the run's Chaos object (0033 §14); Chaos mechanisms refuse without it."""
        spec = self.load(fault_id)
        return self.inject_spec(spec, fault_seed, run_id=run_id)

    def detection_attempts(self, spec: FaultSpec) -> int:
        """Attempts per detection window: ``window_s x rate_rps``, a whole number."""
        expr = spec.symptoms[0].parsed
        settings = self._load_workload().settings
        rate = settings.rate_rps
        attempts = expr.window_s * rate
        if attempts != int(attempts) or attempts <= 0:
            raise FaultSpecError(
                f"symptom window {expr.window_s}s at {rate} req/s is not a whole number of attempts"
            )
        closes_after = settings.closes_after_s(int(attempts))
        if closes_after >= settings.window_poll_timeout_s:
            # The collector gives up after window_poll_timeout_s, so every window would be
            # lost and every run discarded as unmeasurable (second review, finding 3).
            raise FaultSpecError(
                f"symptom window {expr.window_s}s closes about {closes_after:g}s after it opens,"
                f" past the {settings.window_poll_timeout_s:g}s window poll timeout"
            )
        return int(attempts)

    def inject_spec(
        self, spec: FaultSpec, fault_seed: int, *, run_id: str | None = None
    ) -> InjectedFault:
        index, variant = spec.variant_for(fault_seed)
        # Everything that can be refused is refused before the cluster changes (finding 4).
        self.detection_attempts(spec)
        # Containment first: the frozen mechanism, before any backend runs or anything is read.
        check_contract(spec, variant, self._ns())
        backend = self._backend(spec, run_id, variant)
        applied = (
            backend.inject(spec, variant)
            if isinstance(backend, SetContainerEnv)
            else (backend.apply(spec, variant))
        )
        # The backends that completed, as the backend that ran reports them (0003 F1), in the
        # record's representation: sorted by name (0034 §3.3), never in execution order and
        # never the spec's declaration.
        backends = tuple(sorted(applied.backends, key=lambda b: b.name))
        return InjectedFault(
            spec=spec,
            fault_seed=fault_seed,
            variant_index=index,
            variant=variant,
            previous_value=applied.previous_value,
            injected_at=self._wall_clock(),
            backend=backends[0] if len(backends) == 1 else None,
            backends=backends,
            captured=applied.captured,
            chaos=applied.chaos,
            variant_id=spec.variant_id(index),
            run_id=run_id,
        )

    def injection_evidence(self, fault: InjectedFault):
        """The evaluator's injected-fault evidence for the pre-alert attribution check (0033
        §6.3; safeops.faults.attribution.InjectionEvidence). Evaluator-side only: it never
        reaches the alert or the agent.

        Only A4 reads injected-fault evidence (0033 §6.3), so only a fault that declares A4 is
        read back, and nothing else spends a cluster read on it (decision 0038 §2). Its
        NetworkChaos gives the services owning the pods it records as injected (decision 0035
        §3), resolved through ownerReferences as the snapshot resolves them, never through
        labels. A record the harness can't read as Chaos Mesh writes it is no evidence (the
        check then fails closed); a failed cluster read is an infrastructure failure."""
        from safeops.faults.attribution import InjectionEvidence, network_delay_evidence

        if fault.spec.attribution != "A4":
            return InjectionEvidence()
        chaos = fault.chaos
        if chaos is None or (chaos.kind, chaos.resource) != NETWORK_CHAOS:
            return InjectionEvidence()
        k, ns = self._k(), self._ns()
        obj = k.get_json(chaos.resource, chaos.name, "-n", chaos.namespace)
        pods = k.get_json("pods", "-n", ns)["items"]
        replicasets = k.get_json("replicasets", "-n", ns)["items"]
        return network_delay_evidence(obj, pods, replicasets, self._topology_or_load(), ns)

    def _topology_or_load(self):
        if self._topology is None:
            from safeops.topology import load_topology

            self._topology = load_topology()
        return self._topology

    def verify_fault_present(
        self, fault: InjectedFault, timeout_s: float | None = None
    ) -> FaultVerification:
        """Confirm the symptom is observable before the agent starts (§11.2).

        Measures fixed-denominator windows of ``window_s x rate_rps`` scheduled attempts
        on the running workload, until one shows the declared expression holding, or
        VERIFY_MAX_WINDOWS have not. ``timeout_s`` (§11.2's name) is a between-window
        threshold: no new window starts once it has passed. Never judged from Prometheus.
        """
        timeout_s = self.no_new_window_after_s if timeout_s is None else timeout_s
        symptom = fault.spec.symptoms[0]
        expr = symptom.parsed
        workload = self._load_workload()
        attempts = self.detection_attempts(fault.spec)
        started = self._clock()
        observations: list[SymptomObservation] = []
        while True:
            m = workload.measure_window(attempts)
            if not m.measured:
                raise FaultVerificationFailed(
                    f"detection window {m.window_id} not measured ({m.state}): {m.failure}"
                )
            errors = m.summary["server_error_responses"]
            succeeded = m.summary["succeeded"]
            value = metric_value(expr.metric, attempts, succeeded)
            obs = SymptomObservation(
                window_id=m.window_id,
                attempts=attempts,
                server_error_responses=errors,
                value=value,
                held=value > expr.threshold,
                observed_at=self._wall_clock(),
                succeeded=succeeded,
            )
            observations.append(obs)
            if obs.held:
                return FaultVerification(True, symptom, tuple(observations), held_window=m)
            elapsed = self._clock() - started
            if len(observations) >= VERIFY_MAX_WINDOWS or elapsed >= timeout_s:
                worst = max(o.value for o in observations)
                why = (
                    ""
                    if len(observations) >= VERIFY_MAX_WINDOWS
                    else f"; no new window after {timeout_s:g}s"
                )
                return FaultVerification(
                    False,
                    symptom,
                    tuple(observations),
                    f"{symptom.expression!r} never held in {len(observations)} window(s) of"
                    f" {attempts} attempts (max {worst:.3f}), after {elapsed:.0f}s{why}",
                )

    def clear(self, fault: InjectedFault) -> None:
        """Remove the injected fault: each mechanism's clear() of decision 0033 §16, restoring
        the captured pre-injection state (never the fault id's guess at it), or deleting the
        run's Chaos object.

        The run sequence never relies on this: the post-run reset recreates the app tier
        from desired state and sweeps every Chaos object (decision 0013; 0033 §16). It exists
        for repeated inject/clear checks.
        """
        self._backend(fault.spec, None, fault.variant).clear(fault)


def default_bad_image_preflight(cfg):
    """The B-2 host-side preflight (safeops.environment.preflight) over the live cluster,
    with the harness kubeconfig's API server as the identity the node must publish (as reset's
    node inspection does). An unreadable kubeconfig is INSPECTION_UNAVAILABLE, never PASS."""
    import yaml

    from safeops.environment.preflight import (
        INSPECTION_UNAVAILABLE,
        ImageCachePreflight,
        cluster_bad_image_preflight,
    )

    try:
        kc = yaml.safe_load(cfg.harness_kubeconfig_path.read_text())
        server = next(
            c["cluster"]["server"] for c in kc["clusters"] if c["name"] == cfg.kube_context
        )
    except Exception as exc:
        return ImageCachePreflight(
            INSPECTION_UNAVAILABLE, (), (), f"no harness API server to verify nodes against: {exc}"
        )
    return cluster_bad_image_preflight(cfg, server)
