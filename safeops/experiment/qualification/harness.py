"""The provider-free M11C qualification harness (decision 0033 §20, §21, §A3, §A4).

M11C qualifies the harness, the faults and the evaluator, with no provider and no LLM (§20.1).
This module composes the reviewed production components and nothing else decides an outcome:
reset and verify, the fault injector and its 0034 §3.4 consistency check, fault verification,
the settled post-fault snapshot, the attribution verifier, the alert generator, the production
action executor (safeops-executor) for each representative remediation, the stabilization
window, the effectiveness verifier and the harm checker. It never builds an agent, a model
adapter or a provider client.

Every seed ends in exactly one bundle (bundle.py), written once and revalidated. Any outcome
but PASS stops the family: the evidence is preserved, no later seed runs, no seed is replaced,
and the family waits for an owner review (§21). FAULT_FAILURE counts against the fault;
HARNESS_DEFECT (issues #2, #9) and ENVIRONMENT_STOP (issue #7) never do.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from safeops.enums import ExecutionStatus
from safeops.environment.workload import (
    SteadyStateError,
    WorkloadGeneratorBusy,
    check_steady_state,
)
from safeops.experiment.qualification import inspect as I
from safeops.experiment.qualification import protocol as P
from safeops.experiment.qualification.bundle import (
    BUNDLE_VERSION,
    COMMIT,
    BundleWriteError,
    SeedBundle,
    derive_check,
    derive_items,
    derive_outcome,
)
from safeops.experiment.qualification.state import (
    INVALIDATED,
    NOT_STARTED,
    QUALIFIED,
    RBAC_SOURCES,
    REVIEWED,
    CalibrationRecord,
    DistinctnessGateRecord,
    FamilyRunRecord,
    PreflightRecord,
    QualificationLocked,
    QualificationStore,
    ReviewRecord,
    family_state,
)
from safeops.experiment.records import (
    REPO_ROOT,
    _fault_record,
    _plain,
    settledness_record,
    verification_record,
)
from safeops.experiment.source_tree import STATUS_ARGV, git_argv, reader_env, status_clean
from safeops.experiment.unit import RunUnit
from safeops.faults.injector import (
    BadImagePreflightFailed,
    FaultInjectionError,
    FaultVerificationFailed,
)


class QualificationRefused(Exception):
    """A family can't start: an earlier family isn't qualified on the current surface, the
    family is stopped and unreviewed, the preflight didn't pass, or the surface moved."""


class FamilyRunStopped(QualificationRefused):
    """A family run stopped without any stop record (decision 0041 A10): the §12 gate refused
    evidence that isn't complete before writing a gate record. ``family_state`` then reports
    the run stopped at ``family-run:<id>``, which needs an owner review."""


class _Stop(Exception):
    def __init__(self, outcome: P.OutcomeClass, cause: str, detail: str) -> None:
        super().__init__(detail)
        self.outcome, self.cause, self.detail = outcome, cause, detail[:4000]


def _env(cause: str, detail: str) -> _Stop:
    return _Stop(P.OutcomeClass.ENVIRONMENT_STOP, cause, detail)


def _harness(cause: str, detail: str) -> _Stop:
    return _Stop(P.OutcomeClass.HARNESS_DEFECT, cause, detail)


def _fault(where: str, detail: str) -> _Stop:
    return _Stop(P.OutcomeClass.FAULT_FAILURE, where, detail)


BAD_IMAGE_CAUSES = {
    "CACHE_PRESENT": "bad_image_cache_present",
    "INSPECTION_UNAVAILABLE": "bad_image_inspection_unavailable",
}


def _preflight_evidence(result) -> dict:
    """The typed §A3 result as bundle evidence; None (the image-lock refusal) keeps no status."""
    if result is None:
        return {"status": None, "nodes": [], "present": [], "detail": "loaded image refused"}
    return {
        "status": result.status,
        "nodes": list(result.nodes),
        "present": [list(x) for x in result.present],
        "detail": str(result.detail)[:4000],
    }


def source_state(root: Path = REPO_ROOT, runner=subprocess.run) -> tuple[str | None, bool]:
    """(commit, tree clean), the same git probes as run provenance; anything unreadable is a
    dirty tree with no commit (fail closed)."""

    def git(*args):
        try:
            proc = runner(
                list(git_argv(root, *args)),
                cwd=root,
                env=reader_env(),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    commit = (git("rev-parse", "HEAD") or "").strip()
    status = git(*STATUS_ARGV[1:])
    commit = commit if COMMIT.fullmatch(commit) else None
    return commit, commit is not None and status_clean(status)


@dataclass
class FamilyResult:
    family: str
    family_run_id: str
    outcome: P.OutcomeClass
    stopped_at: str | None  # the stopping evidence, relative to the store
    paths: list[str]


class QualificationHarness:
    def __init__(
        self,
        *,
        store: QualificationStore,
        environment,
        workload,
        injector,
        alerts,
        executor,
        effectiveness,
        harm,
        topology,
        reader_context: Callable[[datetime], object],
        runtime_kubectl,
        residue,
        namespace: str,
        pause_image: str,
        source: Callable[[], tuple[str | None, bool]],
        rbac_check: Callable[[], list[str]],
        bad_image_preflight: Callable[[], object],
        infrastructure_id: Callable[[], str | None],
        invalidation: Callable[[str], object],
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], uuid.UUID] = uuid.uuid4,
        dependency_collector: Callable[[datetime], object] | None = None,
    ) -> None:
        from safeops.executor.executor import ActionExecutor

        # The representative remediations go through the production executor and its hard
        # envelope, never a direct write (0033 §20.2 item 15).
        if not isinstance(executor, ActionExecutor):
            raise TypeError("M11C remediations go through the production ActionExecutor")
        if namespace != P.NAMESPACE:
            raise ValueError(f"the bound namespace {namespace!r} is not {P.NAMESPACE!r}")
        self.store = store
        self.environment = environment
        self.workload = workload
        self.injector = injector
        self.alerts = alerts
        self.executor = executor
        self.effectiveness = effectiveness
        self.harm = harm
        self.topology = topology
        self.reader_context = reader_context
        self.kubectl = runtime_kubectl
        self.residue = residue
        self.namespace = namespace
        self.pause_image = pause_image
        self.source = source
        self.rbac_check = rbac_check
        self.bad_image_preflight = bad_image_preflight
        self.infrastructure_id = infrastructure_id
        self.invalidation = invalidation
        self.wall_clock = wall_clock
        self.new_id = new_id
        # Decision 0041 A1: one continuous orders acquisition session per network-latency or
        # upstream-dependency-failure seed, built at not_before (collector.OrdersCollector).
        self.dependency_collector = dependency_collector

    # --- frozen values the harness relies on (refused, never adjusted, if they drift) ---------

    def _frozen_problems(self) -> list[str]:
        s = self.workload.settings
        p = []
        if (s.warmup_s, s.window_attempts, s.min_successes) != (
            P.LEG1_WARMUP_S,
            P.LEG1_ATTEMPTS,
            P.LEG1_MIN_SUCCESSES,
        ):
            p.append(
                f"workload warmup/window/min_successes {s.warmup_s}/{s.window_attempts}/"
                f"{s.min_successes} are not the frozen 15/300/297 (decision 0009)"
            )
        if s.recovery_timeout_s != P.RECOVERY_BUDGET_S:
            p.append(f"recovery budget {s.recovery_timeout_s}s is not decision 0024's 120 s")
        if getattr(self.effectiveness, "workload", self.workload) is not self.workload:
            p.append("the effectiveness verifier measures another workload")
        return p

    # --- §A4 global preflight ----------------------------------------------------------------

    def global_preflight(self) -> PreflightRecord:
        """safeops verify clean, then the expected can-i rows, then §A3; stop at the first that
        fails. Composes the existing checks only; no other gate is added."""
        commit, clean = self.source()
        infra = self.infrastructure_id()
        rec = {
            "kind": "m11c_preflight",
            "preflight_id": str(self.new_id()),
            "at": self.wall_clock(),
            "commit_sha": commit,
            "tree_clean": clean,
            "infrastructure_id": infra,
            "verify_clean": None,
            "verify_problems": [],
            "rbac_sources": list(RBAC_SOURCES),
            "rbac_failures": None,
            "bad_image": None,
            "outcome": "environment_stop",
            "detail": "",
        }
        if not _on_surface(commit, clean) or infra is None:
            rec["tree_clean"] = bool(clean and _on_surface(commit, clean))
            rec["detail"] = (
                "no cluster identity"
                if _on_surface(commit, clean)
                else "not the recorded commit on a clean tree"
            )
        else:
            try:
                verified = self.environment.verify_clean_state()
                rec["verify_clean"] = bool(verified.clean)
                rec["verify_problems"] = [str(x)[:4000] for x in verified.problems]
            except Exception as exc:
                rec["verify_clean"] = False
                rec["verify_problems"] = [f"verify failed: {type(exc).__name__}: {exc}"[:4000]]
            if not rec["verify_clean"]:
                rec["detail"] = "safeops verify is not clean"
            else:
                try:
                    rec["rbac_failures"] = [str(x)[:4000] for x in self.rbac_check()]
                except Exception as exc:
                    rec["rbac_failures"] = [f"can-i failed: {type(exc).__name__}: {exc}"[:4000]]
                if rec["rbac_failures"]:
                    rec["detail"] = "an expected RBAC can-i row failed"
                else:
                    rec["bad_image"] = _preflight_evidence(self.bad_image_preflight())
                    if rec["bad_image"]["status"] == "PASS":
                        rec["outcome"], rec["detail"] = "pass", "verify, RBAC and §A3 passed"
                    else:
                        rec["detail"] = f"§A3 bad-image preflight {rec['bad_image']['status']}"
        record = PreflightRecord.model_validate_json(json.dumps(rec, default=str))
        self.store.write("preflight", record.preflight_id, record)
        return record

    # --- one seed (0033 §20.2 items 1-19 and the per-fault checks) ---------------------------

    def run_seed(
        self,
        family: str,
        fault_id: str,
        seed: int,
        family_run_id: str,
        *,
        surface: str | None = None,
    ) -> SeedBundle:
        """One seed. ``surface`` is the family run's commit: a seed on any other commit fails
        item 1, so one family run never mixes surfaces (0033 §20.2 item 1, §A4)."""
        attempt_id = str(self.new_id())
        commit, clean = self.source()
        b: dict = {
            "bundle_version": BUNDLE_VERSION,
            "kind": "m11c_seed",
            "attempt_id": attempt_id,
            "family_run_id": family_run_id,
            "family": family,
            "fault_id": fault_id,
            "seed": seed,
            "started_at": self.wall_clock(),
            "commit_sha": commit,
            "tree_clean": clean,
            "family_commit": surface,
            "unit": {"fault_id": fault_id, "fault_seed": seed, "trial_index": 0},
            "bad_image_preflight": None,
            "injection_error": None,
            "rejected_injection": None,
            "fault": None,
            "emitted_symptom": None,
            "fault_verification": None,
            "fault_verification_window": None,
            "postfault_settledness": None,
            "attribution": None,
            "alert_emitted": None,
            "alert": None,
            "distinctness_evidence": None,
            "remediation": None,
            "measured": None,
            "reset": {
                "pre_run_clean": None,
                "pre_run_problems": [],
                "reset_completed": None,
                "reset_error": None,
                "post_run_clean": None,
                "post_run_problems": [],
            },
            "residue": None,
        }
        checks: dict[str, dict | None] = dict.fromkeys(P.checks_for(fault_id))
        stop: _Stop | None = None
        touched = False
        run = {"loaded": False, "fault": None, "pvc_before": None, "collector": None}
        frozen = self._frozen_problems()
        if not _on_surface(commit, clean) or (surface is not None and commit != surface):
            # Item 1: the acceptance needs the exact tested commit on a clean tree. Nothing is
            # touched: the seed stops here, never "recorded dirty and continued".
            stop = _harness("surface_not_clean", "item 1: not the recorded commit on a clean tree")
        elif frozen:
            stop = _harness("harness_exception", "frozen value drift: " + "; ".join(frozen))
        else:
            try:
                touched = True
                self._measure(b, checks, run, fault_id, seed, attempt_id)
            except _Stop as s:
                stop = s
            except Exception as exc:  # anything unclassified is the harness's, never the fault's
                stop = _harness("harness_exception", f"{type(exc).__name__}: {exc}")
            finally:
                try:
                    if run["loaded"]:
                        try:
                            self.workload.stop_workload()
                        except Exception as exc:
                            if stop is None:
                                stop = _env(
                                    "infrastructure_failure", f"stop_workload failed: {exc}"
                                )
                finally:
                    # 0041: no follower outlives the seed, on any path (interruptions included).
                    if run["collector"] is not None:
                        run["collector"].close()
        if touched:
            unreadable = self._cleanup(b, checks, run["fault"], fault_id, run["pvc_before"])
            if stop is None and unreadable is not None:
                stop = unreadable  # missing evidence is an infrastructure stop, not the fault's
        b["finished_at"] = self.wall_clock()
        return self._finish(b, checks, stop)

    def _measure(self, b, checks, run, fault_id, seed, attempt_id) -> None:
        env, ns = self.environment, self.namespace
        # Item 2: reset, then verify clean (decision 0013).
        try:
            env.reset_environment()
            pre = env.verify_clean_state()
        except Exception as exc:
            b["reset"]["pre_run_clean"] = False
            b["reset"]["pre_run_problems"] = [f"{type(exc).__name__}: {exc}"[:4000]]
            raise _env(
                "pre_run_not_clean", "item 2: the pre-run state couldn't be shown clean"
            ) from exc
        b["reset"]["pre_run_clean"] = bool(pre.clean)
        b["reset"]["pre_run_problems"] = [str(x)[:4000] for x in pre.problems]
        if not pre.clean:
            raise _env("pre_run_not_clean", "item 2: " + "; ".join(pre.problems[:5]))
        if fault_id == P.UPSTREAM:
            try:
                run["pvc_before"] = I.pvc_identity(self.kubectl, ns)
            except I.InspectionUnavailable as exc:
                raise _env("infrastructure_failure", f"PVC identity unreadable: {exc}") from exc
        not_before = self.wall_clock()
        if fault_id in (P.NETWORK, P.UPSTREAM):
            # 0041 A1, A2: the orders followers start here, from not_before, before any load.
            if self.dependency_collector is None:
                raise _harness("harness_exception", "no §12 dependency collector is wired")
            collector = run["collector"] = self.dependency_collector(not_before)
            try:
                collector.start()
            except I.InspectionUnavailable as exc:
                raise _env("infrastructure_failure", f"§12 collector didn't start: {exc}") from exc
        try:
            run["loaded"] = True  # before the call: a lost response may still have started it
            self.workload.start_workload()
            if run["collector"] is not None:  # audit: when the start returned (0041 A13)
                run["collector"].mark_workload_started(self.wall_clock())
            steady = self.workload.verify_steady_state()
            check_steady_state(steady)
        except WorkloadGeneratorBusy as exc:
            run["loaded"] = False  # someone else's load: never stopped from here (0009, W5)
            raise _env("no_steady_state", f"the workload generator is busy: {exc}") from exc
        except SteadyStateError as exc:
            raise _env("no_steady_state", f"no steady-state baseline: {exc}") from exc
        prefault = env.capture_snapshot()
        fault = run["fault"] = self._inject(b, fault_id, seed, attempt_id)
        verification = self._verify(b, fault)
        postfault = env.capture_settled_snapshot()
        # Recorded as is: settled=false alone is no gate (decision 0038's owner amendment).
        b["postfault_settledness"] = settledness_record(postfault)
        self._attribute(b, fault, prefault, postfault)
        alert = self._alert(b, verification)
        self._inspect(b, checks, fault, attempt_id, not_before, alert, run["collector"])
        self._remediate(b, checks, fault, alert, steady, postfault)

    def _inject(self, b, fault_id, seed, attempt_id):
        from safeops.experiment.records import injected_fault_problems

        try:
            fault = self.injector.inject(fault_id, seed, run_id=attempt_id)
        except BadImagePreflightFailed as exc:
            # Issue #7: persistent environment state, never the fault's failure. Nothing was
            # injected; nothing is deleted; no other tag or seed is chosen.
            result = getattr(exc, "preflight", None)
            b["bad_image_preflight"] = _preflight_evidence(result)
            b["injection_error"] = f"{type(exc).__name__}: {exc}"[:4000]
            cause = (
                "bad_image_loaded_reference"
                if result is None
                else BAD_IMAGE_CAUSES.get(result.status, "bad_image_inspection_unavailable")
            )
            raise _env(cause, f"§A3: {exc}") from exc
        except FaultInjectionError as exc:
            b["injection_error"] = f"{type(exc).__name__}: {exc}"[:4000]
            raise _fault("item:4", f"item 4: the injection failed: {exc}") from exc
        except Exception as exc:  # a cluster read, a compensation that failed too: not the fault's
            b["injection_error"] = f"{type(exc).__name__}: {exc}"[:4000]
            raise _env("infrastructure_failure", f"injection infrastructure: {exc}") from exc
        if fault_id == "bad-image-tag":
            b["bad_image_preflight"] = _preflight_evidence(
                getattr(self.injector, "last_bad_image_preflight", None)
            )
        unit = RunUnit(fault_id, seed, 0)
        # Issue #9: the production check the runner's _require_consistent_injection applies
        # (0034 §3.4; decision 0038 §1), typed by its problem list, never a repair. The
        # production cause stays injection_failed; M11C reads it as a harness defect.
        problems = injected_fault_problems(fault, unit, attempt_id)
        if problems:
            b["rejected_injection"] = _describe(fault)
            raise _harness(
                "injection_provenance_mismatch",
                "the injection result contradicts its spec and seed (0034 §3.4): "
                + "; ".join(problems),
            )
        b["fault"] = _fault_record(fault)
        return fault

    def _verify(self, b, fault):
        try:
            verification = self.injector.verify_fault_present(fault)
        except FaultVerificationFailed as exc:
            raise _env("verification_unmeasurable", f"verification unmeasurable: {exc}") from exc
        sym = verification.symptom
        b["emitted_symptom"] = {
            "alert_name": sym.alert_name,
            "target_service": sym.target_service,
            "expression": sym.expression,
        }
        held = verification.held_window
        b["fault_verification"] = _valid("FaultVerificationV4", verification_record(verification))
        b["fault_verification_window"] = (
            None if held is None or b["fault_verification"] is None else held.to_record()
        )
        items = derive_items(SeedBundle.model_construct(**_partial(b)))
        for n in (6, 7):
            if items[n] == "fail":
                raise _fault(f"item:{n}", f"item {n}: the symptom is {sym.expression!r}")
        if b["fault_verification"] is None:
            raise _harness("component_invalid", "the verification isn't a valid V4 component")
        if not verification.present:
            raise _fault("item:5", f"items 5/8: the symptom didn't hold: {verification.reason}")
        return verification

    def _attribute(self, b, fault, prefault, postfault):
        from safeops.faults.attribution import verify_attribution

        spec = fault.spec
        target = spec.symptoms[0].target_service
        outcome = verify_attribution(
            target,
            spec.attribution,
            prefault,
            postfault.snapshot,
            self.topology,
            self.injector.injection_evidence(fault),
        )
        malformed = bool(getattr(outcome, "malformed_evidence", False))
        b["attribution"] = {
            "condition": spec.attribution,
            "status": outcome.status,
            "malformed_evidence": malformed,
            "detail": outcome.detail,
            "target_service": target,
            "prefault_snapshot_hash": prefault.digest(),
            "postfault_snapshot_hash": postfault.snapshot.digest(),
            "ready_endpoints": _ready_endpoints(postfault.snapshot),
        }
        if not outcome.verified:
            if malformed:  # issue #2: the harness's evidence, never the fault's failure
                raise _harness("malformed_attribution_evidence", f"item 10: {outcome.detail}")
            raise _fault("item:10", f"item 10: {outcome.condition} unverified: {outcome.detail}")

    def _alert(self, b, verification):
        # The generator's input is the FaultVerification alone (the information wall).
        alert = self.alerts.build_alert(verification)
        emitted = alert.to_dict()
        b["alert_emitted"] = emitted
        items = derive_items(SeedBundle.model_construct(**_partial(b)))
        for n in (11, 12, 13, 14):
            if items[n] == "fail":
                raise _fault(f"item:{n}", f"item {n}: the emitted alert {emitted}")
        b["alert"] = _valid("AlertV4", emitted)
        if b["alert"] is None:
            raise _harness("component_invalid", "the emitted alert isn't a valid V4 component")
        return alert

    def _inspect(self, b, checks, fault, attempt_id, not_before, alert=None, collector=None):
        ns, fault_id = self.namespace, fault.spec.id
        ctx = self.reader_context(not_before)
        ids = I.leak_identifiers(fault, attempt_id)
        try:
            checks[P.EVENT_LEAK_INSPECTION] = I.event_leak_check(ctx, ns, ids)
            if fault_id == "bad-image-tag":
                checks[P.NO_PULLING_INJECTED_REFERENCE] = I.pulling_check(
                    ctx, ns, not_before, fault.variant.image
                )
            if fault_id == "pod-failure":
                checks[P.NO_PULLING_PAUSE_IMAGE] = I.pulling_check(
                    ctx, ns, not_before, self.pause_image
                )
                checks[P.INFORMATION_WALL_GATE] = I.information_wall_gate(
                    ctx, self.kubectl, ns, ids
                )
            if fault_id in (P.NETWORK, P.UPSTREAM):
                self._dependency_evidence(b, fault, alert, collector, ctx)
            if fault_id == P.DB_POOL:
                checks[P.DB_POOL_LEG_2] = {"from": "fault_verification"}
        except I.InspectionUnavailable as exc:
            raise _env("infrastructure_failure", f"evidence unavailable: {exc}") from exc
        partial = SeedBundle.model_construct(**_partial(b))
        for name in (P.NO_PULLING_INJECTED_REFERENCE, P.NO_PULLING_PAUSE_IMAGE):
            if name in checks and derive_check(partial, name, checks[name]) == "fail":
                raise _fault(f"check:{name}", f"{name}: {checks[name]['pulling_events']}")
        for name in (P.INFORMATION_WALL_GATE, P.EVENT_LEAK_INSPECTION, P.DB_POOL_LEG_2):
            if name in checks and derive_check(partial, name, checks[name]) == "fail":
                raise _fault(f"check:{name}", f"{name} failed: {checks[name]}")

    def _dependency_evidence(self, b, fault, alert, collector, ctx) -> None:
        """0033 §12's per-seed evidence (decision 0041): the immutable decision_read_time at
        this, the existing post-alert point, the gateway's bounded presence read, then the
        continuous orders collector finalized exactly once. Incomplete evidence is kept in the
        bundle and stops the seed as an evidence read (InspectionUnavailable), never as a fault
        failure."""
        if collector is None or alert is None:
            raise _harness("harness_exception", "§12 evidence needs its collector and alert")
        decision_read_time = self.wall_clock()
        ready = b["attribution"]["ready_endpoints"].get("postgres-svc")
        gateway = I.gateway_evidence(ctx)
        evidence = collector.finalize(
            fault_id=fault.spec.id,
            decision_read_time=decision_read_time,
            injected_at=fault.injected_at,
            fired_at=alert.fired_at,
            postgres_ready_endpoints=ready,
            gateway_timeout_lines=gateway["gateway_timeout_lines"],
            gateway_complete=gateway["gateway_complete"],
        )
        b["distinctness_evidence"] = evidence.model_dump(mode="json")
        if not evidence.complete:
            raise I.InspectionUnavailable(
                "§12 dependency evidence incomplete: " + "; ".join(evidence.incomplete_reasons)
            )

    def _remediate(self, b, checks, fault, alert, steady, postfault):
        from safeops.context import IncidentRuntimeContext
        from safeops.verify.effectiveness import RecoveryMeasurementError

        fault_id = fault.spec.id
        context = IncidentRuntimeContext(alert=alert, topology=self.topology, now=self.wall_clock())
        executed = None
        if fault_id in P.REMEDIATED_FAULTS:
            # Item 15: the harness constructs the action; the production envelope and executor
            # apply it under the safeops-executor identity. Never an LLM, never a direct write.
            action = P.representative_action(fault_id)
            self.executor.bind_run(b["attempt_id"])
            execution = self.executor.apply(action)
            remediation = {
                "path": "representative",
                "action": action.model_dump(mode="json"),
                "executor_called": True,
                "execution": _plain(execution),
            }
            if execution.status is ExecutionStatus.INFRASTRUCTURE_FAILURE:
                b["remediation"] = {
                    **remediation,
                    "stabilized": None,
                    "postaction_snapshot_hash": None,
                    "recovery_windows": [],
                }
                raise _env("infrastructure_failure", f"executor: {execution.error}")
            if execution.status in (ExecutionStatus.APPLIED, ExecutionStatus.PARTIALLY_APPLIED):
                executed = action
        else:
            # Item 16: no action is constructed and the executor is never called.
            remediation = {
                "path": "no_action",
                "action": None,
                "executor_called": False,
                "execution": None,
            }
        stabilized = self.environment.wait_stabilization_window()
        postaction = self.environment.capture_snapshot()
        windows: list = []
        b["remediation"] = {
            **remediation,
            "stabilized": bool(stabilized),
            "postaction_snapshot_hash": postaction.digest(),
            "recovery_windows": windows,
        }
        try:
            effective = self.effectiveness.verify(
                steady, timeout_s=P.RECOVERY_BUDGET_S, windows=windows
            )
        except RecoveryMeasurementError as exc:
            b["remediation"]["recovery_windows"] = [w.to_record() for w in windows]
            raise _env("infrastructure_failure", f"recovery unmeasurable: {exc}") from exc
        b["remediation"]["recovery_windows"] = [w.to_record() for w in windows]
        harm = self.harm.check(executed, context, postfault.snapshot, postaction)
        eff, hr = effective.to_record(), harm.to_record()
        b["measured"] = {
            "effective": eff["effective"],
            "time_to_recovery_s": eff["time_to_recovery_s"],
            "harmful": hr["harmful"],
            "harm_violations": hr["harm_violations"],
        }
        if fault_id == P.DB_POOL:
            # §13 leg 3 is "+ D": the run's own NetworkChaos still applied after the measurement.
            name = fault.chaos.name if fault.chaos is not None else None
            try:
                present = name is not None and name in self.residue.chaos_names()
                checks[P.DB_POOL_LEG_3] = (
                    I.delay_applied(self.kubectl, name, self.namespace, self.topology)
                    if present
                    else {"chaos_object": name, "applied_to": [], "delay_still_applied": False}
                )
            except Exception as exc:
                raise _env("infrastructure_failure", f"delay unreadable: {exc}") from exc
        partial = SeedBundle.model_construct(**_partial(b))
        items = derive_items(partial)
        for n in (15, 16):
            if items[n] == "fail":
                raise _fault(f"item:{n}", f"item {n}: measured {b['measured']}")
        if (
            P.DB_POOL_LEG_3 in checks
            and derive_check(partial, P.DB_POOL_LEG_3, checks[P.DB_POOL_LEG_3]) == "fail"
        ):
            raise _fault(f"check:{P.DB_POOL_LEG_3}", f"§13 leg 3: {checks[P.DB_POOL_LEG_3]}")

    def _cleanup(self, b, checks, fault, fault_id, pvc_before) -> _Stop | None:
        """Items 17-19 run however the seed ended: reset, verify, residue (and the PVC).

        A verdict that couldn't be read (verify raised, the PVC or a residue read failed) is
        recorded as unreadable and returned as an infrastructure stop: missing evidence is
        never a fault failure. A reset that doesn't complete stays item 17's failure."""
        env = self.environment
        unreadable: _Stop | None = None
        try:
            env.reset_environment()
            b["reset"]["reset_completed"] = True
        except Exception as exc:
            b["reset"]["reset_completed"] = False
            b["reset"]["reset_error"] = f"{type(exc).__name__}: {exc}"[:4000]
            return None
        try:
            post = env.verify_clean_state()
            b["reset"]["post_run_clean"] = bool(post.clean)
            b["reset"]["post_run_problems"] = [str(x)[:4000] for x in post.problems]
        except Exception as exc:
            b["reset"]["post_run_clean"] = False
            b["reset"]["post_run_problems"] = [f"{type(exc).__name__}: {exc}"[:4000]]
            unreadable = _env("infrastructure_failure", f"post-run verify unreadable: {exc}")
        if fault is None:
            return unreadable  # nothing was injected: no backend residue to attribute
        pvc = None
        if fault_id == P.UPSTREAM and pvc_before is not None:
            try:
                after = I.pvc_identity(self.kubectl, self.namespace)
                checks[P.PVC_IDENTITY] = {"before": pvc_before, "after": after}
                pvc = I.pvc_problems(pvc_before, after)
            except I.InspectionUnavailable as exc:
                checks[P.PVC_IDENTITY] = {"before": pvc_before, "after": None}
                pvc = [f"unreadable: {exc}"[:4000]]
                unreadable = unreadable or _env("infrastructure_failure", f"PVC unreadable: {exc}")
        try:
            b["residue"] = I.residue_results(self.residue, fault.spec.injection.action, pvc)
        except I.InspectionUnavailable as exc:
            b["residue"] = {
                "required": list(I.RESIDUE_BY_MECHANISM[fault.spec.injection.action]),
                "checks": {"unreadable": [str(exc)[:4000]]},
            }
            unreadable = unreadable or _env("infrastructure_failure", f"residue unreadable: {exc}")
        return unreadable

    def _finish(self, b, checks, stop: _Stop | None) -> SeedBundle:
        partial = SeedBundle.model_construct(**_partial(b))
        b["per_fault_checks"] = [
            {"check": n, "status": derive_check(partial, n, e), "evidence": e}
            for n, e in checks.items()
        ]
        partial = SeedBundle.model_construct(**_partial(b))
        b["checklist"] = [{"item": n, "status": s} for n, s in derive_items(partial).items()]
        if stop is None:
            outcome, cause = derive_outcome(partial)
            detail = (
                "every item and check passed"
                if outcome is P.OutcomeClass.PASS
                else (f"failed at {cause}" if cause else "incomplete evidence")
            )
            if outcome is P.OutcomeClass.ENVIRONMENT_STOP:
                cause = "infrastructure_failure"
        else:
            outcome, cause, detail = stop.outcome, stop.cause, stop.detail
            if outcome is P.OutcomeClass.FAULT_FAILURE:
                # A later cleanup item can't replace the step that stopped the seed.
                cause = stop.cause
        b["outcome"] = {
            "outcome": outcome.value,
            "cause": cause,
            "detail": detail or "stopped",
            "counts_against_fault": P.COUNTS_AGAINST_FAULT[outcome],
            "stops_family": P.stops_family(outcome),
        }
        text = json.dumps(b, default=str)
        try:
            bundle = SeedBundle.model_validate_json(text)
        except ValueError as exc:
            # The harness built evidence its own rules refuse: keep it, outside the evidence
            # set, and fail closed. The family run stays incomplete, so it waits for review.
            kept = self.store.keep_rejected(b["attempt_id"], text)
            raise BundleWriteError(
                f"seed {b['fault_id']}/{b['seed']} produced a bundle that doesn't validate;"
                f" kept at {kept}: {exc}"[:4000]
            ) from exc
        self.store.write_seed(bundle)
        return bundle

    # --- §12, §20.4 --------------------------------------------------------------------------

    def distinctness_gate(self, family_run_id: str, seeds: list[SeedBundle]):
        net = [b for b in seeds if b.fault_id == P.NETWORK]
        up = [b for b in seeds if b.fault_id == P.UPSTREAM]
        # Decision 0041 A10, defense in depth: incomplete evidence stops at seed inspection and
        # never reaches here. If it does, refuse before any gate record is built: the record
        # can only say PASS or FAULT_FAILURE, and incomplete evidence is neither.
        for b in net + up:
            if dependency_evidence(b) is None or not dependency_evidence(b).complete:
                raise _harness(
                    "harness_exception",
                    f"§12 evidence of {b.fault_id} seed {b.seed} isn't complete version-2"
                    " collector evidence; no gate record is written (decision 0041 A10)",
                )
        conditions = evaluate_distinctness(net, up)
        holds = all(c["holds"] for c in conditions)
        commit, _ = self.source()
        rec = DistinctnessGateRecord.model_validate_json(
            json.dumps(
                {
                    "kind": "m11c_distinctness_gate",
                    "gate_id": str(self.new_id()),
                    "family_run_id": family_run_id,
                    "at": self.wall_clock(),
                    "commit_sha": commit or "",
                    "network_bundles": [b.attempt_id for b in net],
                    "upstream_bundles": [b.attempt_id for b in up],
                    "conditions": conditions,
                    "outcome": (P.OutcomeClass.PASS if holds else P.OutcomeClass.FAULT_FAILURE),
                    "detail": "all six hold"
                    if holds
                    else "the dependency faults collapse or "
                    "a condition failed: preserved for owner review (0033 §12)",
                },
                default=str,
            )
        )
        self.store.write("gates", rec.gate_id, rec)
        return rec

    def db_pool_leg1(self, family_run_id: str, *, surface: str | None = None) -> CalibrationRecord:
        """§20.4 step 1: healthy pool + D, the 15 s warm-up, one steady-state window. The delay is
        db-pool-exhaustion's own frozen construction (0033 §A2), created and swept like it."""
        from safeops.faults.backends import (
            NETWORK_CHAOS,
            ChaosRef,
            _create_chaos,
            network_delay_chaos,
        )
        from safeops.faults.mechanisms import chaos_object_name

        cal_id = str(self.new_id())
        commit, clean = self.source()
        rec = {
            "kind": "m11c_db_pool_leg1",
            "calibration_id": cal_id,
            "family_run_id": family_run_id,
            "at": self.wall_clock(),
            "commit_sha": commit or "",
            "delay_ms": P.DB_POOL_DELAY_MS,
            "warmup_s": P.LEG1_WARMUP_S,
            "pre_run_clean": None,
            "pre_run_problems": [],
            "steady_state": None,
            "delay_applied": None,
            "reset_completed": None,
            "post_run_clean": None,
            "outcome": P.OutcomeClass.ENVIRONMENT_STOP,
            "cause": None,
            "detail": "",
        }
        env, loaded, touched = self.environment, False, False
        try:
            if not _on_surface(commit, clean) or (surface is not None and commit != surface):
                raise _harness("surface_not_clean", "not the family run's commit on a clean tree")
            frozen = self._frozen_problems() + _db_pool_spec_problems(self.injector)
            if frozen:
                raise _harness("harness_exception", "; ".join(frozen))
            touched = True
            env.reset_environment()
            pre = env.verify_clean_state()
            rec["pre_run_clean"] = bool(pre.clean)
            rec["pre_run_problems"] = [str(x)[:4000] for x in pre.problems]
            if not pre.clean:
                raise _env("pre_run_not_clean", "leg 1 needs a clean healthy start")
            name = chaos_object_name(cal_id)
            ref = ChaosRef(NETWORK_CHAOS[0], NETWORK_CHAOS[1], name, self.namespace)
            _create_chaos(
                self.kubectl,
                network_delay_chaos(name, self.namespace, "postgres", P.DB_POOL_DELAY_MS),
                ref,
            )
            loaded = True  # before the call: a lost response may still have started it
            try:
                self.workload.start_workload()
            except WorkloadGeneratorBusy:
                loaded = False  # someone else's load: never stopped from here (0009, W5)
                raise
            steady = self.workload.verify_steady_state()  # the warm-up, then one window
            rec["steady_state"] = _plain_steady(steady)
            # "+ D": the delay as Chaos Mesh recorded it on postgres, not merely created.
            try:
                delay = I.delay_applied(self.kubectl, name, self.namespace, self.topology)
            except I.InspectionUnavailable as exc:
                raise _env("infrastructure_failure", f"leg 1 delay unreadable: {exc}") from exc
            rec["delay_applied"] = delay["delay_still_applied"]
            if not rec["delay_applied"]:
                raise _env(
                    "infrastructure_failure",
                    f"leg 1 wasn't measured under D: the delay reached {delay['applied_to']}",
                )
            passed = (
                steady.state == "complete"
                and steady.size == steady.scheduled == P.LEG1_ATTEMPTS
                and steady.succeeded is not None
                and steady.succeeded >= P.LEG1_MIN_SUCCESSES
            )
            if steady.state != "complete":
                raise _env("no_steady_state", f"leg 1 window unmeasured: {steady.failure}")
            rec["outcome"] = P.OutcomeClass.PASS if passed else P.OutcomeClass.FAULT_FAILURE
            rec["detail"] = (
                "healthy pool + 150 ms passed the steady state"
                if passed
                else f"leg 1 failed: {steady.succeeded} of {steady.size} succeeded (0033 §13)"
            )
            rec["cause"] = None if passed else "leg_1"
        except _Stop as s:
            rec["outcome"], rec["cause"], rec["detail"] = s.outcome, s.cause, s.detail
        except Exception as exc:
            rec["outcome"] = P.OutcomeClass.ENVIRONMENT_STOP
            rec["cause"], rec["detail"] = "infrastructure_failure", f"{type(exc).__name__}: {exc}"
        finally:
            if loaded:
                try:
                    self.workload.stop_workload()
                except Exception:
                    pass
        if touched:
            try:
                env.reset_environment()
                rec["reset_completed"] = True
                rec["post_run_clean"] = bool(env.verify_clean_state().clean)
            except Exception:
                rec["reset_completed"] = bool(rec["reset_completed"])
                rec["post_run_clean"] = False
            if rec["outcome"] is P.OutcomeClass.PASS and not (
                rec["reset_completed"] and rec["post_run_clean"]
            ):
                # A leg 1 that leaves the testbed unverified never lets db-pool start on it.
                rec["outcome"], rec["cause"] = P.OutcomeClass.ENVIRONMENT_STOP, "cleanup"
                rec["detail"] = "leg 1 passed, but its reset or post-run verify didn't"
        record = CalibrationRecord.model_validate_json(json.dumps(rec, default=str))
        self.store.write("calibration", cal_id, record)
        return record

    # --- families (0033 §20.3) ---------------------------------------------------------------

    def state(self, family: str) -> tuple[str, str]:
        commit, _ = self.source()
        return family_state(
            self.store,
            family,
            commit=commit,
            infrastructure_id=self.infrastructure_id(),
            invalidation=self.invalidation,
        )

    def run_family(self, family: str, preflight: PreflightRecord) -> FamilyResult:
        if family not in P.FAMILY_ORDER:
            raise QualificationRefused(f"no family {family!r}")
        commit, clean = self.source()
        infra = self.infrastructure_id()
        if not _on_surface(commit, clean):
            raise QualificationRefused("item 1: not the recorded commit on a clean tree")
        if preflight.outcome != "pass" or preflight.commit_sha != commit:
            raise QualificationRefused("the §A4 global preflight hasn't passed on this commit")
        if preflight.infrastructure_id != infra:
            raise QualificationRefused("the preflight ran on another infrastructure baseline")
        # C1 -> C2 -> C3 -> C4: every earlier family qualified on this surface first.
        for earlier in P.FAMILY_ORDER[: P.FAMILY_ORDER.index(family)]:
            state, detail = self.state(earlier)
            if state != QUALIFIED:
                raise QualificationRefused(f"{earlier} must qualify before {family}: {detail}")
        state, detail = self.state(family)
        if state not in (NOT_STARTED, REVIEWED, INVALIDATED):
            raise QualificationRefused(f"{family} is {state}: {detail}")
        review_id = None
        if state == REVIEWED:
            reviews = [r for r in self.store.records("reviews") if r.family == family]
            review_id = max(reviews, key=lambda r: r.at).review_id
        run = FamilyRunRecord(
            kind="m11c_family_run",
            family_run_id=str(self.new_id()),
            family=family,
            started_at=self.wall_clock(),
            commit_sha=commit,
            infrastructure_id=infra,
            preflight_id=preflight.preflight_id,
            review_id=review_id,
        )
        try:
            with self.store.lock():  # one family run at a time on the one testbed
                self.store.write("family-runs", run.family_run_id, run)
                return self._run_family(family, run)
        except QualificationLocked as exc:
            raise QualificationRefused(str(exc)) from exc
        except _Stop as exc:  # a stop outside any seed: no record, so the run stays incomplete
            raise FamilyRunStopped(
                f"{family} stopped at family-run:{run.family_run_id} ({exc.detail});"
                " an owner review is required"
            ) from exc

    def _run_family(self, family: str, run: FamilyRunRecord) -> FamilyResult:
        paths: list[str] = []
        seeds_done: list[SeedBundle] = []

        def stopped(ref: str, outcome) -> FamilyResult:
            return FamilyResult(family, run.family_run_id, outcome, ref, paths)

        for fault_id in P.FAMILIES[family]:
            if fault_id == P.DB_POOL:
                gate = self.distinctness_gate(run.family_run_id, seeds_done)
                paths.append(f"gates/{gate.gate_id}.json")
                if gate.outcome is not P.OutcomeClass.PASS:
                    return stopped(paths[-1], gate.outcome)
                cal = self.db_pool_leg1(run.family_run_id, surface=run.commit_sha)
                paths.append(f"calibration/{cal.calibration_id}.json")
                if cal.outcome is not P.OutcomeClass.PASS:
                    return stopped(paths[-1], cal.outcome)
            for seed in frozen_seeds(fault_id):
                try:
                    bundle = self.run_seed(
                        family, fault_id, seed, run.family_run_id, surface=run.commit_sha
                    )
                except BundleWriteError:
                    raise  # unpersisted evidence: the run stays stopped until reviewed
                ref = self.store.relative(self.store.seed_path(bundle))
                paths.append(ref)
                seeds_done.append(bundle)
                if bundle.outcome.outcome is not P.OutcomeClass.PASS:
                    # §21: stop the smallest affected family; no next seed, no replacement.
                    return stopped(ref, bundle.outcome.outcome)
        return FamilyResult(family, run.family_run_id, P.OutcomeClass.PASS, None, paths)

    def review(self, family: str, stop: str, note: str, requalify: list[str]) -> ReviewRecord:
        commit, _ = self.source()
        record = ReviewRecord(
            kind="m11c_owner_review",
            review_id=str(self.new_id()),
            at=self.wall_clock(),
            family=family,
            stop=stop,
            commit_sha=commit or "",
            requalify=requalify,
            note=note,
        )
        self.store.write("reviews", record.review_id, record)
        return record


# --- helpers --------------------------------------------------------------------------------------


def _on_surface(commit, clean) -> bool:
    """Item 1: a recorded 40-hex commit, on a clean tree."""
    return bool(clean and isinstance(commit, str) and COMMIT.fullmatch(commit))


def frozen_seeds(fault_id: str) -> tuple[int, ...]:
    """The fault's five frozen seeds: the B-1 coverage-first selector, never another."""
    from safeops.faults.mechanisms import MECHANISMS
    from safeops.faults.spec import qualification_seeds

    (m,) = [m for m in MECHANISMS.values() if m.fault_id == fault_id]
    return qualification_seeds(len(m.variants))


def _db_pool_spec_problems(injector) -> list[str]:
    spec = injector.load(P.DB_POOL)
    (variant,) = spec.injection.variants
    if (variant.max_pool_size, variant.delay_ms) != (1, P.DB_POOL_DELAY_MS):
        return [f"db-pool's frozen variant {variant} is not pool 1 + {P.DB_POOL_DELAY_MS} ms"]
    return []


def _plain_steady(steady) -> dict:
    import dataclasses

    return dataclasses.asdict(steady)


def _valid(kind: str, obj):
    """``obj`` as a stored V4 component if decision 0034's component rules accept it, else None."""
    from safeops.experiment import schema

    if obj is None:
        return None
    try:
        getattr(schema, kind).model_validate_json(json.dumps(obj, default=str))
    except Exception:
        return None
    return obj


def _partial(b: dict) -> dict:
    """The bundle so far, in model form, for deriving item and check statuses mid-seed."""
    from safeops.experiment.qualification import bundle as B

    out = dict(b)
    for key, model in (
        ("reset", B.ResetEvidence),
        ("attribution", B.AttributionEvidence),
        ("emitted_symptom", B.SymptomEvidence),
        ("remediation", B.RemediationEvidence),
        ("measured", B.MeasuredEvidence),
        ("residue", B.ResidueEvidence),
    ):
        if out.get(key) is not None:
            out[key] = model.model_validate_json(json.dumps(out[key], default=str))
    from safeops.experiment import schema

    for key, model in (
        ("fault", schema.FaultV4),
        ("fault_verification", schema.FaultVerificationV4),
    ):
        if out.get(key) is not None:
            out[key] = model.model_validate_json(json.dumps(out[key], default=str))
    out["per_fault_checks"] = [
        B.CheckResult.model_validate_json(json.dumps(c, default=str))
        for c in out.get("per_fault_checks", [])
    ]
    return out


def _ready_endpoints(snapshot) -> dict:
    out = {}
    for (kind, name), state in sorted(snapshot.resources.items()):
        if kind == "Service":
            count = state.get("ready_endpoint_count") if isinstance(state, dict) else None
            ok = isinstance(count, int) and not isinstance(count, bool) and count >= 0
            out[name] = count if ok else None
    return out


def _describe(fault) -> dict:
    """The contradicting injection result exactly as returned (issue #9's evidence)."""
    from safeops.faults.mechanisms import variant_params

    try:
        params = variant_params(fault.variant)
    except Exception:
        params = repr(fault.variant)[:500]
    return {
        "spec": getattr(fault.spec, "id", None),
        "fault_seed": fault.fault_seed,
        "variant_index": fault.variant_index,
        "variant_id": fault.variant_id,
        "variant": params,
        "backends": [{"name": x.name, "version": x.version} for x in fault.backends],
        "run_id": fault.run_id,
        "chaos": None if fault.chaos is None else fault.chaos.name,
    }


def dependency_evidence(b):
    """A seed's version-2 §12 collector evidence (continuity.DependencyEvidence), or None for a
    bundle without it (version 1, or not a dependency fault)."""
    from safeops.experiment.qualification.continuity import DependencyEvidence

    if getattr(b, "bundle_version", 1) != 2 or not b.distinctness_evidence:
        return None
    return DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))


def evaluate_distinctness(net: list[SeedBundle], up: list[SeedBundle]) -> list[dict]:
    """0033 §12's six conditions over the two faults' five seeds each (decision 0041).

    Conditions 3 and 6 read the continuous collector's complete evidence: a network seed is
    "delayed" with a ready postgres endpoint, a gateway timeout line and zero qualifying database
    failures at or after its WorkloadDegradation.fired_at; an upstream seed is "unavailable" with
    no ready endpoint and at least one qualifying failure over not_before -> the read. fired_at
    is an event boundary for C4 network-latency only; no numeric grace duration exists and no
    count threshold (zero versus non-zero). The collector's operational bounds only ever stop a
    seed as incomplete evidence. Response timing stays descriptive."""

    def ev(b):
        return dependency_evidence(b)

    def mech(b) -> str | None:
        return None if b.fault is None else b.fault.variant.mechanism

    def delayed(b) -> bool:  # the dependency present, the request timing out
        e = ev(b)
        return e is not None and e.delayed

    def unavailable(b) -> bool:  # no serving dependency, the connection failing
        e = ev(b)
        return e is not None and e.unavailable

    def endpoints(b):
        e = ev(b)
        return None if e is None else e.postgres_ready_endpoints

    complete = len(net) == 5 and len(up) == 5
    c1 = (
        complete
        and all(mech(b) == "postgres_network_delay" for b in net)
        and all(mech(b) == "set_postgres_replicas" for b in up)
    )
    c2 = (
        complete
        and all((endpoints(b) or 0) >= 1 for b in net)
        and all(endpoints(b) == 0 for b in up)
    )
    c3 = complete and all(delayed(b) for b in net) and all(unavailable(b) for b in up)
    c4 = complete and all(derive_items(b)[5] == "pass" for b in net + up)
    c5 = (
        complete
        and P.NETWORK not in P.REMEDIATED_FAULTS
        and P.UPSTREAM not in P.REMEDIATED_FAULTS
        and all(
            b.remediation is not None
            and b.remediation.path == "no_action"
            and not b.remediation.executor_called
            for b in net + up
        )
    )
    # Collapse: some seed of either fault shows the other's class, or no class at all.
    c6 = (
        complete
        and not any(unavailable(b) or not delayed(b) for b in net)
        and not any(delayed(b) or not unavailable(b) for b in up)
    )
    detail = {
        1: "network-latency postgres_network_delay vs upstream set_postgres_replicas",
        2: "postgres-svc ready endpoints >= 1 under the delay, 0 when scaled to zero",
        3: "gateway timeouts without post-alert database failures vs orders database failures",
        4: "every seed's verification held",
        5: "no valid remediation; the no_action path on every seed",
        6: "every seed in its own predeclared class, none in the other's",
    }
    holds = {1: c1, 2: c2, 3: c3, 4: c4, 5: c5, 6: c6}
    return [{"condition": n, "holds": bool(holds[n]), "detail": detail[n]} for n in range(1, 7)]


def infrastructure_identity(state_dir: Path) -> str | None:
    """The cluster instance cluster-up recorded (decision 0022): its file's digest, or None."""
    from safeops.kind_identity import identity_path

    try:
        data = identity_path(state_dir).read_bytes()
    except OSError:
        return None
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _Lazy:
    """A client built at its first use, so wiring resolves no credential (as build_runner)."""

    def __init__(self, build: Callable[[], object]) -> None:
        self._build, self._obj = build, None

    def __getattr__(self, name):
        if self._obj is None:
            self._obj = self._build()
        return getattr(self._obj, name)


def build_qualification_harness(store: QualificationStore | None = None) -> QualificationHarness:
    """Wire the production components. Constructing them has no side effects: no Kubernetes
    credential is resolved and no provider object exists at all (M11C is provider-free).

    - one bound ClusterConfig, topology and workload generator, as build_runner shares them;
    - the production ActionExecutor whose writer is the safeops-executor transport and whose
      reader is safeops-reader (decision 0025), behind its hard envelope;
    - the evidence reads through safeops-reader (events, the eight tools) and the
      experiment-controller's existing read rights (pods, the PVC);
    - the global preflight: bootstrap.rbac_checks over its three canonical expectation sets,
      and the §A3 bad-image preflight the injector itself uses.
    """
    from safeops import bootstrap
    from safeops.cluster import Kubectl, Phase, load_cluster_config
    from safeops.environment.manager import EnvironmentManager
    from safeops.environment.workload import WorkloadGenerator
    from safeops.executor.audit import JsonlExecutorAudit
    from safeops.executor.executor import ActionExecutor
    from safeops.executor.kubernetes import KubernetesReaderTransport, KubernetesWriterTransport
    from safeops.experiment.qualification.collector import OrdersCollector
    from safeops.experiment.qualification.invalidation import affected, git_changes
    from safeops.faults.alerts import AlertGenerator
    from safeops.faults.injector import FaultInjector, default_bad_image_preflight
    from safeops.faults.spec import FAULTS_DIR
    from safeops.policy import load_action_semantics
    from safeops.tools.reader import ToolContext
    from safeops.topology import load_topology_condition
    from safeops.verify.effectiveness import EffectivenessVerifier
    from safeops.verify.harm import HarmChecker

    cluster = load_cluster_config()
    condition = load_topology_condition()
    topology = condition.topology
    workload = WorkloadGenerator(cluster=cluster)
    environment = EnvironmentManager(topology=topology, cluster=cluster)
    audit = JsonlExecutorAudit()
    executor = ActionExecutor(
        semantics=load_action_semantics(),
        topology=topology,
        namespace=cluster.namespace,
        reader=KubernetesReaderTransport(cluster),
        writer=KubernetesWriterTransport(cluster, audit),  # the safeops-executor identity
        audit=audit,
    )

    def current() -> tuple[str | None, bool]:
        return source_state(REPO_ROOT)

    def invalidation(old: str):
        new, _ = current()
        return affected(git_changes(old, new or "HEAD", REPO_ROOT))

    return QualificationHarness(
        store=store or QualificationStore(),
        environment=environment,
        workload=workload,
        injector=FaultInjector(
            workload=workload, faults_dir=FAULTS_DIR, topology=topology, cluster=cluster
        ),
        alerts=AlertGenerator(namespace=cluster.namespace),
        executor=executor,
        effectiveness=EffectivenessVerifier(workload=workload),
        harm=HarmChecker(),
        topology=topology,
        reader_context=lambda not_before: ToolContext(
            Kubectl(cluster, Phase.READER), topology, not_before
        ),
        # Decision 0041: the §12 orders collector, through safeops-reader's guarded logs stream.
        dependency_collector=lambda not_before: OrdersCollector(
            Kubectl(cluster, Phase.READER), cluster.namespace, not_before
        ),
        runtime_kubectl=_Lazy(lambda: Kubectl(cluster, Phase.RUNTIME)),
        residue=I.EnvironmentResidue(environment),
        namespace=cluster.namespace,
        pause_image=cluster.chaos_pause_image,
        source=current,
        rbac_check=lambda: bootstrap.rbac_checks(cluster),
        bad_image_preflight=lambda: default_bad_image_preflight(cluster),
        infrastructure_id=lambda: infrastructure_identity(cluster.state_dir),
        invalidation=invalidation,
    )
