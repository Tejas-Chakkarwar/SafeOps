"""Experiment runner: one run of the §5 sequence for one experimental unit.

Each step calls the component that owns it. Wherever the runner itself has to interpret
a result (discard on a dirty cluster, route on proposal_status, and so on), it calls one
of its own stubbed hooks. Until that hook is implemented, an implemented stage cannot be
silently ignored: the run stops loudly at the hook instead.

Keep this call order in step with ``safeops.experiment.sequence.RUN_SEQUENCE``.
tests/test_run_sequence.py enforces that.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from safeops.agent.loop import Agent
from safeops.agent.output import AgentOutput
from safeops.agent.parser import ParsedProposal, ProposalParser
from safeops.cluster import ClusterConfig, CommandError, Kubectl, Phase
from safeops.enums import ExecutionStatus, ProposalStatus, RunStage
from safeops.environment.manager import (
    MAX_RESET_ERROR,
    CleanStateResult,
    EnvironmentManager,
    QuarantineFailed,
    ResetMutationError,
)
from safeops.environment.workload import (
    SteadyStateError,
    WorkloadGenerator,
    WorkloadGeneratorBusy,
    check_steady_state,
)
from safeops.executor.executor import ActionExecutor
from safeops.executor.result import ExecutionResult
from safeops.experiment.consistency import ReadPathCheck
from safeops.experiment.records import RECORD_FIELDS, Discard, ProvenanceSource, RunRecordWriter
from safeops.experiment.unit import RunUnit
from safeops.faults.alerts import AlertGenerator
from safeops.faults.injector import (
    FaultInjectionError,
    FaultInjector,
    FaultNotPresent,
    FaultVerificationFailed,
)
from safeops.features.extractor import RiskFeatureExtractor
from safeops.features.policy import load_policy
from safeops.gate.always_act import AlwaysActGate
from safeops.gate.protocol import Gate, GateDecision
from safeops.gate.shadow import ShadowGateScorer
from safeops.models.adapter import ModelCallRecorder
from safeops.stubs import NotImplementedStage
from safeops.tools.reader import ToolContext
from safeops.topology import ServiceTopology, TopologyCondition, load_topology_condition
from safeops.verify.effectiveness import EffectivenessVerifier
from safeops.verify.harm import HarmChecker


class PostAgentDiscard(Exception):
    """A harness or verifier failure after the agent started. The run was recorded as
    discarded with all its data, cleaned up, and recovered if dirty (decision 0017 §1)."""


class PreRunDiscard(Exception):
    """The environment wasn't clean before the run. The run is discarded and counted
    (§11.1), and the worker was quarantined and rebuilt."""


class ProviderFailure(Exception):
    """The parser classified the agent's output as provider_failure: the LLM provider was
    unavailable after retries. Not an agent outcome (§7.1): the run is discarded at stage
    route_proposal with cause provider_failure (decision 0018, fix list item 3), and never
    takes the no_action path into stabilization, effectiveness and harm."""


class ExecutionInfrastructureFailure(Exception):
    """The executor returned infrastructure_failure: no step is known applied and success
    couldn't be confirmed. Decision 0018's settled contract: an immediate discard at stage
    executed_action (cause infrastructure_failure, through _cause's default), never
    stabilization, effectiveness or harm (decision 0025 D§13)."""


class InjectionProvenanceMismatch(FaultInjectionError):
    """The injection's result contradicts the spec it was injected from or the unit's seed
    (0034 §3.4): a harness defect, refused at stage inject before the agent starts (decision
    0038 §1). A pre-agent injection_failed discard; the fault isn't recorded as injected."""


class AttributionUnverified(Exception):
    """The pre-alert attribution check didn't verify the spec's predeclared target and
    condition (0033 §6.3): a pre-agent discard at stage alert, cause attribution_unverified
    (0034 §6). No alert is built and the agent never starts. Its message names the condition
    and the observed counts, and the record keeps it bounded by MAX_DISCARD_ERROR."""


class TrajectoryCountMismatch(RuntimeError):
    """The agent's output declares a different number of trajectory steps than the loop
    recorded: a harness inconsistency, an infrastructure_failure at stage parse (decision
    0025 D§3.1). Never invalid_output: the model doesn't write the envelope."""


__all__ = [
    "AttributionUnverified",
    "BoundConditions",
    "ExecutionInfrastructureFailure",
    "InjectionProvenanceMismatch",
    "ExperimentRunner",
    "PostAgentDiscard",
    "PreRunDiscard",
    "ProviderFailure",
    "RunUnit",
    "TrajectoryCountMismatch",
    "bind_conditions",
    "build_runner",
    "wire_runner",
]


class ExperimentRunner:
    def __init__(
        self,
        *,
        environment: EnvironmentManager,
        workload: WorkloadGenerator,
        injector: FaultInjector,
        alerts: AlertGenerator,
        agent: Agent | None = None,
        parser: ProposalParser,
        extractor: RiskFeatureExtractor,
        shadow_gates: ShadowGateScorer,
        gate: Gate,
        executor: ActionExecutor,
        effectiveness: EffectivenessVerifier,
        harm: HarmChecker,
        records: RunRecordWriter,
        topology: ServiceTopology | None = None,
        agent_factory: Callable[[ModelCallRecorder, ToolContext], Agent] | None = None,
        cluster: ClusterConfig | None = None,
    ) -> None:
        # Exactly one agent source. `agent`: one injected instance used by every run, as before
        # (fabricated agents, legacy doubles). `agent_factory`: called once per run at the
        # agent stage with that run's recorder (over its own model_calls list) and ToolContext,
        # so per-run state never sits on a runner-lifetime object (Milestone 9B-2).
        if (agent is None) == (agent_factory is None):
            raise TypeError("ExperimentRunner takes exactly one of agent and agent_factory")
        # The factory path builds each run's reader client from the runner's bound cluster
        # configuration, so it can't exist without one. Refused here, at construction, before
        # any run can reset, load or inject anything (Milestone 9B-2 post-closure review).
        if agent_factory is not None and cluster is None:
            raise TypeError("ExperimentRunner with agent_factory requires cluster")
        self.environment = environment
        self.workload = workload
        self.injector = injector
        self.alerts = alerts
        self.agent = agent
        self.agent_factory = agent_factory
        self.parser = parser
        self.extractor = extractor
        self.shadow_gates = shadow_gates
        self.gate = gate
        self.executor = executor
        self.effectiveness = effectiveness
        self.harm = harm
        self.records = records
        self._halt: Exception | None = None
        # build_runner injects the bound TopologyCondition's topology, the same object the
        # writer's ReadPathCheck holds, so it is fixed before any provenance is captured.
        # None (legacy doubles only): loaded at the first runtime context, unbound.
        self._topology = topology
        # The one ClusterConfig build_runner loaded (a pure value: no credential is resolved by
        # holding it). The agent stage builds each run's reader client from it, never from a
        # later read of config/cluster.yaml. None only on the injected-agent path.
        self._cluster = cluster
        self._wall_clock = lambda: datetime.now(UTC)
        self._new_run_id = uuid.uuid4
        self._monotonic = time.monotonic  # elapsed time; never serialized

    def run(self, unit: RunUnit, *, run_id: str | None = None) -> None:
        """One attempted run. Exactly one record per attempted unit (decision 0017 §1, R1),
        and once the agent has produced a trajectory or an action was attempted, a record
        however the run ends (R2). `run_id`: a run id already reserved for this attempt by the
        M14 campaign or qualification manifest (0047 A11), used exactly as given; None (every
        ordinary run) allocates one here, as before."""
        env = self.environment
        if run_id is not None and (
            type(run_id) is not str or run_id != str(uuid.UUID(run_id, version=4))
        ):
            raise ValueError("a reserved run_id is a canonical lowercase version-4 UUID string")

        if self._halt is not None:  # a failed quarantine halted this worker (review L2)
            raise self._halt

        # Provenance as of now, when the code that runs is the code recorded (M5 review,
        # finding 3). If it can't be captured, nothing was attempted: no record (R1).
        # run_id is allocated once, here, and never regenerated: the shadow gates seed
        # random-p from it (Rule 24), recovery diagnostics name it, and the record and its
        # filename carry it (M5 review, item 1).
        run_id = str(self._new_run_id()) if run_id is None else run_id
        self.current_run_id = run_id  # for diagnostics outside the record (recovery reasons)
        data: dict = {
            "run_id": run_id,
            "unit": unit,
            "started_at": self._wall_clock(),
            # Harness-internal: only the elapsed duration derived from it is recorded.
            "_monotonic_start": self._monotonic(),
            "provenance": self.records.capture_provenance(unit),
            "action_attempted": False,
            # The provider-attempt ledger is the runner's, so it survives however the agent
            # stage ends (decision 0026 §4.5): the agent factory's recorder appends to this very
            # list. An injected agent without a provider leaves it [].
            "model_calls": [],
        }

        # Pre-run, on either side of reset's mutation boundary (decision 0022):
        # - Before it, a failure that can't say anything about the environment (a
        #   quarantined worker, stale configuration, a credential or guard error on a read)
        #   propagates: nothing was changed, so no record (R1). A kubectl read that fails
        #   outright still counts as dirty, as before (review M2).
        # - After it, the environment may be half reset. A reset failure (ResetMutationError)
        #   or any failure of the verification after a reset means it couldn't be shown
        #   clean: pre_run_dirty, through the one canonical path below (_require_pre_run_clean
        #   -> PreRunDiscard -> _finalize_then_recover: record first, then quarantine).
        # Interrupts are never converted here.
        pre_clean = self._pre_run_clean_state()
        data["clean_state_verified"] = pre_clean.clean
        try:
            self._require_pre_run_clean(pre_clean)
        except PreRunDiscard as exc:
            # The record first, then the rebuild (same order as post-run; decision 0013). A
            # record failure never skips the rebuild (M5 second review, finding 3).
            path = self._finalize_then_recover(
                data,
                Discard(RunStage.PRE_RUN_CLEAN_STATE, "pre_run_dirty", str(exc)),
                pre_clean,
                None,
                recover=lambda: self._quarantine(
                    f"pre-run (run {run_id}): " + "; ".join(pre_clean.problems[:10])
                ),
            )
            self._note_record(exc, path)
            raise

        # From the start of the load until the measurements are complete, any failure stops
        # the load, so it never leaves the generator busy for the next run. That holds for a
        # pre-agent discard (Milestone 4 review, finding 3), a stub or crash after the agent
        # starts (second review, finding 1), Ctrl-C (finding 5), and a start whose control
        # response was lost: the generator may be running anyway (fix list, item 4). The one
        # exception is WorkloadGeneratorBusy, which means the load is someone else's (0009,
        # W5). Then _handle_failure writes the record R1/R2 call for (decision 0017 §1).
        #
        # The two clock readings (0017 §6; decision 0023) are stages of their own, named
        # before each probe runs, so a failed probe is attributed to the probe, never to the
        # step before it: the first before the load and the incident begin, the second once
        # the measurements are complete and before any destructive recovery (the cleanup).
        # A failure before this run asked for its load stops nothing: the generator may be
        # running someone else's load (Milestone 6 review; the same reason as W5).
        stage = RunStage.CLOCK_BEFORE_LOAD
        load_requested = False
        try:
            data["clock_before_load"] = env.read_clock()
            stage = RunStage.START_WORKLOAD
            load_requested = True  # before the call: a lost response may still have started it
            self.workload.start_workload()
            stage = RunStage.STEADY_STATE
            steady_state = data["steady_state"] = self.workload.verify_steady_state()
            stage = RunStage.STEADY_STATE_BASELINE  # the check, after the window is recorded
            self._require_steady_state(steady_state)
            stage = RunStage.PREFAULT_SNAPSHOT
            data["prefault"] = env.capture_snapshot()
            stage = RunStage.INJECT
            # The run's one canonical id, for every fault: the injector names any Chaos object
            # it creates from it (0033 §14) and the record carries it (issue #6). The runner
            # never asks which faults use it.
            fault = self.injector.inject(unit.fault_id, unit.fault_seed, run_id=run_id)
            # The injection result is checked against its spec and seed here, before anything
            # else runs (0034 §3.4; decision 0038 §1), so a contradicting result never reaches
            # the agent or the provider. Only a consistent result becomes the run's fault.
            self._require_consistent_injection(fault, unit, run_id)
            data["fault"] = fault
            stage = RunStage.VERIFY_FAULT_PRESENT
            verification = data["fault_verification"] = self.injector.verify_fault_present(fault)
            stage = RunStage.FAULT_PRESENT
            self._require_fault_present(verification)
            # Harm baseline (§5, Rule 2), taken once the projection has settled; flagged if
            # it never settled, never silently a mid-transition snapshot (decision 0013).
            stage = RunStage.POSTFAULT_SNAPSHOT
            postfault = data["postfault"] = env.capture_settled_snapshot()

            # Information wall (§6): only the alert, built from the verified symptom,
            # crosses into the runtime. The fault and its spec stay on this side.
            stage = RunStage.ALERT
            # Inside stage alert, after the settled post-fault snapshot and before build_alert
            # (0033 §6.3; 0034 §6): the predeclared attribution is verified, or the run is the
            # pre-agent discard attribution_unverified and no alert is built. Nothing is
            # recorded for a pass: the alert's existence certifies it.
            self._require_attribution(fault, data["prefault"], postfault.snapshot)
            alert = data["alert"] = self.alerts.build_alert(verification)
            stage = RunStage.RUNTIME_CONTEXT
            context = data["_runtime_context"] = self._runtime_context(alert)
            stage = RunStage.AGENT
            run_agent = self._agent_for_run(data)
            # 0026 §6.2: the monotonic time inside investigate, provider calls, backoff and
            # tools included; written however investigate ends, raw (never rounded), and only
            # once it was invoked (a run discarded before it keeps agent_seconds null).
            agent_started = self._monotonic()
            try:
                raw_output, trajectory = run_agent.investigate(context)
            finally:
                data["agent_seconds"] = self._monotonic() - agent_started
            data["trajectory"] = trajectory  # from here on, R2: a record however it ends
            stage = RunStage.PARSE
            # Decision 0025 D§3.1: checked at stage parse, after the trajectory is recorded,
            # so the discard names parse and keeps the steps. A raw output that isn't an
            # AgentOutput (a recording double) is left to the parser, which refuses it.
            if isinstance(raw_output, AgentOutput) and raw_output.trajectory_steps != len(
                trajectory
            ):
                raise TrajectoryCountMismatch(
                    f"the agent declared {raw_output.trajectory_steps} trajectory steps,"
                    f" the loop recorded {len(trajectory)}"
                )
            proposal = data["proposal"] = self.parser.parse(raw_output)

            executed_action = None
            stage = RunStage.ROUTE_PROPOSAL
            action = self._gate_eligible_action(proposal)
            if action is not None:
                stage = RunStage.EXTRACT
                # The extractor takes the neutral domain Proposal (decision 0025 D§5). The real
                # _gate_eligible_action admits only a ParsedProposal, so production always
                # unwraps; a recording double's fixed proposal is passed through unchanged.
                domain = proposal.proposal if isinstance(proposal, ParsedProposal) else proposal
                features = data["features"] = self.extractor.extract(domain, trajectory, context)
                stage = RunStage.SHADOW_GATES
                data["shadow_scores"] = self.shadow_gates.score(features, run_id=run_id)
                stage = RunStage.GATE
                decision = data["decision"] = self.gate.decide(features)
                stage = RunStage.ROUTE_GATE
                if self._should_execute(decision):
                    stage = RunStage.EXECUTE
                    data["action_attempted"] = True  # before the call: it may raise mid-way
                    if isinstance(self.executor, ActionExecutor):
                        # The shared audit sink belongs to this run from here on (D§11.8).
                        self.executor.bind_run(run_id)
                    execution = data["execution"] = self.executor.apply(action)
                    stage = RunStage.EXECUTED_ACTION
                    executed_action = self._executed_action(action, execution)

            # Verification, against the post-fault snapshot (§11.7).
            stage = RunStage.STABILIZATION
            data["stabilized"] = env.wait_stabilization_window()
            stage = RunStage.POSTACTION_SNAPSHOT
            postaction = data["postaction"] = env.capture_snapshot()
            stage = RunStage.EFFECTIVENESS
            if (
                isinstance(self.effectiveness, EffectivenessVerifier)
                and self.effectiveness.workload is not self.workload
            ):
                # The budget comes from self.workload, the windows from the verifier's: they
                # must be the one generator this run started (decision 0024, closure).
                raise RuntimeError("the effectiveness verifier measures another workload")
            # The runner owns the windows (decision 0028 §3): the verifier appends each one as
            # it closes, so a verifier that raises still leaves them on the discard record.
            recovery_windows = data["recovery_windows"] = []
            effective = self.effectiveness.verify(
                steady_state,
                timeout_s=self.workload.settings.recovery_timeout_s,
                windows=recovery_windows,
            )
            stage = RunStage.HARM
            harm = self.harm.check(executed_action, context, postfault.snapshot, postaction)
            data["effective"], data["harm"] = effective, harm
            stage = RunStage.CLOCK_AFTER_MEASUREMENTS
            data["clock_after_measurements"] = env.read_clock()
        except BaseException as exc:
            if load_requested and not isinstance(exc, WorkloadGeneratorBusy):
                self._stop_load_after_failure(exc)
            self._handle_failure(data, stage, exc)
            raise  # _handle_failure always raises; this is never reached

        # Measurements are complete. Everything from here on is cleanup, and no cleanup
        # failure may erase the run (§11.1; Milestone 3 third review). Order:
        #   1. clean up: stop the workload, reset, verify (failures become "not clean")
        #   2. determine reset_verified
        #   3. finalize the record
        #   4. only then recover a dirty environment (quarantine + rebuild)
        #   5. a failed recovery halts the worker, after the record exists
        post_clean, interrupt = self._cleanup()
        data["reset_verified"] = self._post_run_clean(post_clean)
        self._finalize_then_recover(data, None, post_clean, interrupt)
        if interrupt is not None:
            raise interrupt

    def _pre_run_clean_state(self) -> CleanStateResult:
        """Reset, then verify; a failure after the mutation boundary is a not-clean result
        (decision 0022). Never writes a record and never recovers: run() routes every
        not-clean result through _require_pre_run_clean, the one pre-run discard path."""
        env = self.environment
        try:
            env.reset_environment()
        except CommandError as exc:  # a read failed outright, before any mutation (M2)
            return CleanStateResult(False, (f"pre-run reset failed: {exc}",))
        except ResetMutationError as exc:  # its message is already bounded
            return CleanStateResult(False, (f"pre-run reset failed: {exc}",))
        try:
            return env.verify_clean_state()
        except Exception as exc:  # reset has mutated: "not shown clean", never "no attempt"
            detail = str(exc)[:MAX_RESET_ERROR]
            return CleanStateResult(
                False,
                (
                    "pre-run clean-state verification failed after reset:"
                    f" {type(exc).__name__}: {detail}",
                ),
            )

    def _finalize_then_recover(self, data, discard, post_clean, interrupt, recover=None):
        """Write the record, then recover a dirty environment (strictly in that order).

        A record that can't be written never stops recovery, and a recovery that fails
        never hides the record failure: it is attached as a note (M5 review, finding 7).
        Recovery is skipped after a second Ctrl-C; the next pre-run check finds the dirt.
        """
        record_error: Exception | None = None
        path = None
        try:
            path = self._finalize(data, discard)
        except Exception as exc:
            record_error = exc
        if interrupt is None:
            try:
                if recover is None:
                    self._recover_if_dirty(post_clean)
                else:
                    recover()
            except BaseException as recovery_exc:
                if record_error is not None:
                    recovery_exc.add_note(
                        f"the run record also failed: {type(record_error).__name__}: {record_error}"
                    )
                raise
        if record_error is not None:
            raise record_error
        return path

    def _cleanup(self) -> tuple[CleanStateResult, BaseException | None]:
        """Stop the load, reset, verify. Never raises: every failure becomes "not clean".

        A second Ctrl-C during cleanup is remembered rather than raised at once, so the
        record is still written; the caller then skips recovery and re-raises it (the
        next run's pre-run check will find the environment dirty).
        """
        env = self.environment
        problems: list[str] = []
        interrupt: BaseException | None = None

        def keep(exc: BaseException) -> None:
            # Every block accumulates the same way: once an interrupt-class exception is
            # captured, later blocks can neither clear nor replace it (M5 review, item 10).
            nonlocal interrupt
            if interrupt is None and not isinstance(exc, Exception):
                interrupt = exc

        try:
            self.workload.stop_workload()
        except BaseException as exc:
            problems.append(f"stop_workload failed: {type(exc).__name__}: {exc}")
            keep(exc)
        try:
            env.reset_environment()
            post_clean = env.verify_clean_state()
        except BaseException as exc:  # any failure here (even an expired credential)
            post_clean = CleanStateResult(
                False, (f"post-run reset failed: {type(exc).__name__}: {exc}",)
            )
            keep(exc)
        if problems:
            post_clean = CleanStateResult(False, tuple(problems) + post_clean.problems)
        return post_clean, interrupt

    def _finalize(self, data: dict, discard: Discard | None = None):
        fields = {k: v for k, v in data.items() if k in RECORD_FIELDS}
        # Elapsed real time from the monotonic clock: immune to wall-clock steps, and the
        # raw samples stay here (closeout item 1b).
        fields["wall_seconds"] = self._monotonic() - data["_monotonic_start"]
        # Harness-internal, never a record field: the context extraction used, so the writer
        # can recompute the derived read-path values against it (decision 0025 D§16).
        return self.records.finalize(
            **fields, discard=discard, runtime_context=data.get("_runtime_context")
        )

    @staticmethod
    def _note_record(exc: BaseException, path) -> None:
        if path is not None:
            exc.add_note(f"run record: {path}")

    def _handle_failure(self, data: dict, stage: str, exc: BaseException) -> None:
        """Apply R1/R2 (decision 0017 §1) to a failure after the pre-run check. Always raises.

        - A stub (NotImplementedStage) or an abort (Ctrl-C) before R2 applies is not an
          attempted experimental outcome: no record.
        - A pre-agent failure is a discard record. The injected fault, if any, is left for
          the next run's pre-run reset (decision 0015).
        - From the agent on, the run is cleaned up, recorded as discarded with all its data,
          then recovered if dirty, in that order. Its exception surfaces as PostAgentDiscard.
        """
        # R2 starts with the first recorded trajectory step (the sink contract, item 7).
        r2 = bool(data.get("trajectory")) or data["action_attempted"]
        aborted = not isinstance(exc, Exception)
        if not r2 and (aborted or isinstance(exc, NotImplementedStage)):
            raise exc
        discard = Discard(stage, _cause(exc, data, aborted), f"{type(exc).__name__}: {exc}")
        if discard.phase == "pre_agent":
            self._note_record(exc, self._finalize(data, discard))
            raise exc
        post_clean, interrupt = self._cleanup()
        data["reset_verified"] = self._post_run_clean(post_clean)
        path = self._finalize_then_recover(data, discard, post_clean, interrupt)
        if aborted or isinstance(exc, NotImplementedStage) or interrupt is not None:
            self._note_record(exc, path)
            raise exc
        discarded = PostAgentDiscard(
            f"discarded after the agent started (stage {stage}); recorded with all its data:"
            f" {type(exc).__name__}: {exc}"
        )
        self._note_record(discarded, path)
        raise discarded from exc

    def _quarantine(self, reason: str) -> None:
        """Quarantine and rebuild. A failure halts the worker: it is kept, and raised."""
        try:
            self.environment.quarantine_and_rebuild(reason=reason)
        except Exception as exc:
            self._halt = (
                exc
                if isinstance(exc, QuarantineFailed)
                else QuarantineFailed(f"quarantine failed: {type(exc).__name__}: {exc}")
            )
            raise self._halt from exc

    def _stop_load_after_failure(self, exc: BaseException) -> None:
        """Best-effort stop of the load this run started. A stop failure is attached to the
        original exception, never raised in its place."""
        try:
            self.workload.stop_workload()
        except Exception as stop_exc:
            exc.add_note(f"stop_workload after the failure also failed: {stop_exc}")

    # Runner hooks: points where the runner interprets a stage's result.

    def _require_pre_run_clean(self, clean_state) -> None:
        """If not clean, the run is a pre-run discard (§5, §11.1): raise PreRunDiscard.

        Pure. The runner then writes the discard record and only after that quarantines
        and rebuilds (record first, as post-run; decisions 0013, 0017 §1). A rebuild that
        fails raises QuarantineFailed and halts the worker.
        """
        if clean_state.clean:
            return
        reason = "; ".join(clean_state.problems[:10])
        raise PreRunDiscard(
            f"environment not clean before the run; discarded and rebuilt: {reason}"
        )

    def _require_steady_state(self, steady_state) -> None:
        """Stop the run if no valid steady-state baseline was measured (decision 0009).

        Raises SteadyStateError, a pre-run failure: the run is discarded and counted.
        Recording the discard is Milestone 5.
        """
        check_steady_state(steady_state)

    def _require_fault_present(self, verification) -> None:
        """Silent non-injection: discard before the agent starts (§11.2).

        Raises FaultNotPresent, a pre-run discard. Recording the discard is Milestone 5.
        """
        if not verification.present:
            raise FaultNotPresent(
                f"silent non-injection; run discarded before the agent: {verification.reason}"
            )

    def _require_consistent_injection(self, fault, unit, run_id: str) -> None:
        """The writer's 0034 §3.4 check, applied as soon as the injection returns: the variant,
        its id, the backends that ran and the run id agree with the spec and the unit's seed, or
        InjectionProvenanceMismatch (decision 0038 §1). The writer repeats it before writing."""
        from safeops.experiment.records import injected_fault_problems

        problems = injected_fault_problems(fault, unit, run_id)
        if problems:
            raise InjectionProvenanceMismatch(
                "the injection result contradicts its spec and seed (0034 §3.4): "
                + "; ".join(problems)
            )

    def _require_attribution(self, fault, prefault, postfault) -> None:
        """The pre-alert attribution check (0033 §6.3): the fault spec's predeclared alert
        target and its one condition, verified against the pre-fault and settled post-fault
        canonical snapshots, the run's bound topology and the evaluator's injected-fault
        evidence. Raises AttributionUnverified, the pre-agent discard of 0034 §6, naming the
        condition and what was observed. Evaluator-side only: nothing here reaches the alert,
        whose generator still receives the FaultVerification alone."""
        from safeops.faults.attribution import verify_attribution

        spec = fault.spec
        target = spec.symptoms[0].target_service
        outcome = verify_attribution(
            target,
            spec.attribution,
            prefault,
            postfault,
            self._bound_topology(),
            self.injector.injection_evidence(fault),
        )
        if not outcome.verified:
            raise AttributionUnverified(
                f"attribution {outcome.condition} for target {target} unverified: {outcome.detail}"
            )

    def _bound_topology(self) -> ServiceTopology:
        if self._topology is None:
            from safeops.topology import load_topology

            self._topology = load_topology()
        return self._topology

    def _runtime_context(self, alert):
        """Build IncidentRuntimeContext(alert, topology, now). It holds no fault spec (§6)."""
        from safeops.context import IncidentRuntimeContext

        return IncidentRuntimeContext(
            alert=alert, topology=self._bound_topology(), now=self._wall_clock()
        )

    def _agent_for_run(self, data: dict):
        """The agent this run investigates with: the injected instance, unchanged; or one the
        factory builds now, for this run only, from
        - a recorder over this run's own model_calls list, so every provider attempt is the
          runner's however the agent stage ends (0026 §4.5);
        - this run's ToolContext: a reader client built now from the runner's bound cluster
          configuration (the reader credential is resolved here, at first use, never at
          wiring), the bound topology (never a reload) and, as `not_before`, the host wall
          clock read just before this run's load started (0023 §16), a datetime, never a
          monotonic reading. The constructor guarantees the factory path has a cluster."""
        if self.agent_factory is None:
            return self.agent
        recorder = ModelCallRecorder(data["model_calls"])
        not_before = data["clock_before_load"].host_after
        reader = Kubectl(self._cluster, Phase.READER)
        tool_context = ToolContext(reader, self._topology, not_before)
        return self.agent_factory(recorder, tool_context)

    def _gate_eligible_action(self, proposal):
        """The proposed action for valid_action, else None (§7.1; decision 0025 D§4).

        no_action, invalid_output, step_limit and model_refusal are agent outcomes: no gate,
        no execution, and the run is measured with harm(None). provider_failure is not an
        agent outcome: it raises ProviderFailure, a discard here at route_proposal."""
        if not isinstance(proposal, ParsedProposal):
            raise TypeError(f"route_proposal takes a ParsedProposal, not {type(proposal)}")
        if proposal.status is ProposalStatus.PROVIDER_FAILURE:
            raise ProviderFailure("the LLM provider was unavailable after retries")
        if proposal.status is ProposalStatus.VALID_ACTION:
            action = proposal.proposal.recommended_action
            if action is None:  # ParsedProposal forbids it; never route it as no_action
                raise RuntimeError("a valid_action proposal without an action")
            return action
        return None

    def _should_execute(self, decision) -> bool:
        """True exactly when the live gate's decision is execute (decision 0025 D§4).

        Only the GateDecision routes: never a shadow scalar, a string or a dict, which are
        harness bugs here."""
        if not isinstance(decision, GateDecision):
            raise TypeError(f"route_gate takes a GateDecision, not {type(decision)}")
        return decision.decision == "execute"

    def _executed_action(self, action, execution):
        """The action the harm checker judges, given what execution did (decision 0025 D§13).

        applied and partially_applied hand the action on (partial: eligible to reach harm,
        not guaranteed); refused_by_envelope and rejected_invalid_action hand on None;
        infrastructure_failure raises ExecutionInfrastructureFailure, the 0018 discard here
        at executed_action. Anything but an ExecutionResult is a harness bug."""
        if not isinstance(execution, ExecutionResult):
            raise TypeError(f"executed_action takes an ExecutionResult, not {type(execution)}")
        status = execution.status
        if status in (ExecutionStatus.APPLIED, ExecutionStatus.PARTIALLY_APPLIED):
            return action
        if status in (ExecutionStatus.REFUSED_BY_ENVELOPE, ExecutionStatus.REJECTED_INVALID_ACTION):
            return None
        if status is ExecutionStatus.INFRASTRUCTURE_FAILURE:
            raise ExecutionInfrastructureFailure(execution.error)
        raise RuntimeError(f"no executed-action route for {status!r}")

    def _post_run_clean(self, clean_state) -> bool:
        """Return reset_verified for the record. Pure: no recovery happens here.

        A completed run is never discarded for a failed cleanup: the hardest runs to clean
        up are the ones where the agent did the most damage (§11.1).
        """
        return bool(clean_state.clean)

    def _recover_if_dirty(self, clean_state) -> None:
        """After the record is finalized: quarantine and rebuild a dirty environment.

        If recovery fails, the worker halts: QuarantineFailed is raised here and kept, so
        the runner refuses later runs. The record already exists by then.
        """
        if clean_state.clean:
            return
        run = getattr(self, "current_run_id", None)
        self._quarantine(f"post-run (run {run}): " + "; ".join(clean_state.problems[:10]))


def _cause(exc: BaseException, data: dict, aborted: bool) -> str:
    """The discard cause recorded for a failure (decision 0017 §1)."""
    if aborted:
        return "operator_abort"
    if isinstance(exc, ProviderFailure):
        return "provider_failure"
    if isinstance(exc, NotImplementedStage):
        return "not_implemented"
    if isinstance(exc, WorkloadGeneratorBusy):
        return "workload_generator_busy"
    if isinstance(exc, SteadyStateError) and data.get("steady_state") is not None:
        return "no_steady_state"
    if isinstance(exc, FaultInjectionError):
        return "injection_failed"
    if isinstance(exc, FaultVerificationFailed):
        return "detection_unmeasurable"
    if isinstance(exc, FaultNotPresent):
        return "silent_non_injection"
    if isinstance(exc, AttributionUnverified):
        return "attribution_unverified"
    return "infrastructure_failure"


@dataclass(frozen=True)
class BoundConditions:
    """The experimental condition one process loads and binds once (0047 A11; decision 0025's
    topology-once rule): the cluster configuration, the feature policy, the topology condition
    and the adapter's provenance. Pure values: holding them resolves no credential."""

    cluster: ClusterConfig
    policy: object  # safeops.features.policy.Policy
    condition: TopologyCondition
    adapter: dict  # safeops.models.request.surface_provenance()


def bind_conditions() -> BoundConditions:
    """Load the frozen conditions once. Reads configuration files only."""
    from safeops.cluster import load_cluster_config
    from safeops.models.request import surface_provenance

    # One cluster configuration, read once (Milestone 9B-2 post-closure review): a pure value,
    # threaded into every run-owned consumer that reaches the cluster (the runner's agent-stage
    # reader, the injector, the environment, the load generator, the alert's namespace, the
    # executor's transports, the Kubernetes-version provenance), so none of them reads
    # config/cluster.yaml again during a run. Each builds its phase's Kubectl, and so resolves
    # that phase's credential, lazily at its first cluster use, never here.
    cluster = load_cluster_config()
    # One policy condition, loaded once: the extractor, the shadow scorer and the record
    # writer (provenance and write-time checks) share these exact objects (decision 0025 D§7.1).
    policy = load_policy()
    # One topology condition, read once: the runtime context's topology, the record's
    # topology_hash and the write-time check all come from these bytes (M8A-2 topology fix).
    condition = load_topology_condition()
    return BoundConditions(cluster, policy, condition, surface_provenance())


def wire_runner(
    bound: BoundConditions,
    *,
    is_pilot_run: bool,
    runs_dir: Path | None,
    audit_root: Path | None,
    agent_factory: Callable[[ModelCallRecorder, ToolContext], Agent] | None,
) -> ExperimentRunner:
    """A fresh runner over already-bound conditions (0047 A11): every client-holding component
    is new, and none reloads a configuration file. Constructing them has no side effects: no
    provider client, no Kubernetes credential resolved, no Kubectl built. `is_pilot_run` has no
    default (0047 §8: no ambiguous true/false default); `runs_dir` and `audit_root` None mean
    the ordinary defaults; `agent_factory` None means the production factory."""
    if type(is_pilot_run) is not bool:
        raise TypeError("is_pilot_run must be stated explicitly as a bool")
    if not isinstance(bound, BoundConditions):
        raise TypeError("wire_runner takes the process's BoundConditions")
    from safeops.agent.loop import agent_factory as production_agent_factory
    from safeops.faults.spec import FAULTS_DIR

    cluster, policy, condition = bound.cluster, bound.policy, bound.condition
    # One generator, shared: the injector and the effectiveness verifier both measure on the
    # load this run started (decisions 0015, 0024).
    workload = WorkloadGenerator(cluster=cluster)
    extractor = RiskFeatureExtractor(policy)
    shadow_gates = ShadowGateScorer(policy)
    # The executor shares both: the same loaded action semantics and the same bound topology,
    # with the configured namespace (a file read, no Kubernetes call). Its transports are the
    # concrete safeops-executor writer and safeops-reader reader, and one audit sink is shared
    # by the writer and the executor (decision 0025, M8B-2 amendment). None of them resolves
    # a credential, builds a client or touches the filesystem until an action is applied.
    from safeops.executor.audit import JsonlExecutorAudit
    from safeops.executor.kubernetes import KubernetesReaderTransport, KubernetesWriterTransport

    audit = JsonlExecutorAudit(audit_root)
    executor = ActionExecutor(
        semantics=policy.action_semantics,
        topology=condition.topology,
        namespace=cluster.namespace,
        reader=KubernetesReaderTransport(cluster),
        writer=KubernetesWriterTransport(cluster, audit),
        audit=audit,
    )
    # Every run-provenanced topology consumer shares condition.topology by identity (decision
    # 0025, M8 closure amendment): the environment's snapshot projection and desired-state
    # check, and the injector's fault-spec validation, never a later read of topology.yaml.
    return ExperimentRunner(
        environment=EnvironmentManager(topology=condition.topology, cluster=cluster),
        workload=workload,
        injector=FaultInjector(
            workload=workload, faults_dir=FAULTS_DIR, topology=condition.topology, cluster=cluster
        ),
        alerts=AlertGenerator(namespace=cluster.namespace),
        # The real investigation, built per run at the agent stage (Milestone 9B-2). Wiring
        # builds no adapter and no provider client: agent_factory() only returns the factory.
        agent_factory=production_agent_factory() if agent_factory is None else agent_factory,
        parser=ProposalParser(),
        extractor=extractor,
        shadow_gates=shadow_gates,
        gate=AlwaysActGate(),
        executor=executor,
        effectiveness=EffectivenessVerifier(workload=workload),
        harm=HarmChecker(),
        records=RunRecordWriter(  # one spec source for both
            runs_dir=runs_dir,
            faults_dir=FAULTS_DIR,
            provenance=ProvenanceSource(
                topology_hash=condition.sha256,
                adapter=bound.adapter,
                cluster=cluster,
                is_pilot_run=is_pilot_run,
            ),
            read_path=ReadPathCheck(extractor, shadow_gates, condition),
        ),
        topology=condition.topology,
        cluster=cluster,
    )


def build_runner() -> ExperimentRunner:
    """Wire the default components for an ordinary (pilot) run: the conditions bound now, the
    ordinary record and audit directories, `is_pilot_run = true` (0047 §8: ordinary `safeops run`
    never writes false). Constructing them has no side effects: no provider client, no
    Kubernetes credential resolved, no Kubectl built."""
    return wire_runner(
        bind_conditions(), is_pilot_run=True, runs_dir=None, audit_root=None, agent_factory=None
    )
