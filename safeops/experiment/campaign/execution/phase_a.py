"""The Phase-A library orchestration (decision 0047 §6, §7, §8, §9, §12, §13, §16; A3, A4, A11,
A15, A16, A17, A18, A19). M14B-3b-2a. No command reaches it yet: the `safeops campaign` CLI that
wires its live inputs is M14B-3b-2b's.

**Authority comes from retained evidence only.** Every operation reconstructs the campaign from
the manifest on disk (B1's fold), its trusted qualification run ids from the retained
qualification manifest (A19.1: `require_qualification_success` under the campaign's own anchor),
and the B3b-1 rebuild bindings from `rebuilds/`. Nothing here accepts a fault, seed, trial,
schedule position, run id, freeze hash, qualification run-id list, provenance flag or override:
the next actionable position is B1's `CampaignState.next()` over the committed
`safeops-m14-primary-order-v1` schedule (never regenerated, resorted or reconstructed here), and B1
refuses any reservation that is not exactly that position, unit and attempt number.

**One attempt, in this order** (the qualification service's reviewed pattern, A11, A19):
1. recover whatever an interrupted process left: a stale reservation or acceptance is abandoned
   (A3: an acceptance is never reused), a started attempt is finished from durable evidence;
2. settle retained evidence: accounting for an outcome without it, the runner's quarantine rebuild
   (execution/quarantine.py) as one `cluster_rebuilt`, then every required STOP (B2's builder);
3. B1's next action. Anything but a Phase-A reservation ends the run: a STOP awaiting its owner
   review, a rebuild the operator must run (`campaign rebuild`, B3b-1), an unconcluded B3b-1
   binding, termination, or Phase-A completion (the do-nothing block is M14B-4's);
4. reserve exactly B1's position with fresh reservation and run ids and the cluster instance the
   live reader observes now (B1 refuses a silently changed instance), then B2's `admit` (the only
   admission authority: freeze, provenance, credentials with A18's first-Phase-A 24-hour rule,
   schedule and unit, topology and configuration, provider identity, capacity, budget and the
   $0.25 reservation); a refusal and its condition-5/6 STOP are one publication (A19.5);
5. a fresh final-path runner (`is_pilot_run = false`, A11) is built and checked before the start is
   retained: its record goes to `<campaign_dir>/runs/<run_id>.json` (B1's frozen path, §7), its
   agent stage is behind this attempt's durable marker and call journal (A19.3, A19.4), and its
   quarantine runs through the campaign seam (N-4(a));
6. `attempt_started` (the one event that consumes an attempt), then the run;
7. the outcome from durable evidence only: a strictly valid record at the reserved path, of the
   reserved run and unit, on the final path, supplies it (completed, or discarded with the
   record's own phase and cause); otherwise a no-record attempt with reason `unknown`, after the
   agent stage iff the marker exists or can't be read (A19.3, exactly as the qualification). B1
   classifies it: canonical, automatic same-unit re-attempt (a pre-agent discard, post-agent
   provider_failure), or a STOP (post-agent unretryable, A15.1 post-agent no-record, A16.1 non-R1
   pre-agent no-record, attempts exhausted, thresholds, pre_run_dirty's rebuild obligation and
   condition 4);
8. the accounting from the durable journal (A19.4), B1's A18.4 overrun STOP at the first proof;
9. the runner's quarantine rebuild, if one was invoked; then every required STOP.

**Owner rulings for B3b-2a (they do not amend Decision 0047).** R1: a started attempt that ends
with no record and no retained evidence proving an R1 cause is A16 (attempt and denominator +1,
not a discard, immediate STOP, owner review); automatic R1 retry applies only where retained
structured evidence proves R1, so step 7 never infers R1 from a missing record, a missing agent
marker, zero cost or an exception. Environment: the freshly wired runner's environment is
replaced, before any execution, by an EnvironmentManager built from the same once-bound topology
and cluster configuration objects and carrying the attempt's quarantine seam (`campaign_runner`;
runner.py unchanged), and the seam must be bound to exactly that environment object (ENV-N1).

**Runner-quarantine rebuilds after a crash (A19.6; Repair 1, CW-1).** The seam's durable binding
(execution/quarantine.py) is the one recovery record. Settlement recovers every binding without a
`cluster_rebuilt` of its own by repeating the verification, never the rebuild, and no reservation
is made while one remains; campaign `rebuild` consults the same record first.

**The worker's own quarantine before any reservation (A19.6, §6.4; Repair 2, CWN2-SC-1).** A crash
inside `EnvironmentManager.quarantine_and_rebuild` can leave the environment's quarantine marker
after the rebuild was recovered and verified; reset would refuse the next attempt, and that attempt
(an innocent later unit) would be charged an A16 no-record. Prior-unit quarantine residue is
therefore resolved, or blocks, before the next reservation, never inside an attempt. After every
other check and immediately before B1's reservation, `_worker_quarantine` looks at the marker of an
EnvironmentManager built from exactly the once-bound topology and cluster configuration. A marker
the campaign can attribute through the durable runner-quarantine binding (execution/quarantine.py
`attributed_binding`: the byte-exact marker its seam ran under, a verified own rebuild that is the
latest) is lifted only after a fresh clean verification (`clean_problems`), recorded in the
campaign's worker-quarantine ledger before the removal. Any other marker, a failed verification or
a failed removal ends the run (`Exit.WORKER_QUARANTINED`): nothing is reserved, started, counted or
charged, and it is never an A16 attempt. A marker the campaign observed that disappeared by any
other means (an operator's `safeops quarantine-clear`, never campaign authority) is re-verified
clean before the next reservation; its absence alone proves nothing. The campaign never invokes
`safeops quarantine-clear`. Lifting the marker is not a scientific event: no manifest event.

**Owner operations.** `review` appends one `owner_review` for one STOP (B1 enforces A15.2-A15.11 and
A17.2: no resolve-all, no force, no counter reset); it executes nothing, and a `resume` +
`reattempt_same_unit` only makes that exact unit B1's next position. `reconcile` is B3a's
`reconcile_campaign` (write-once evidence, then `attempt_accounted`, then its overrun STOP).
Every mutating operation holds the exclusive campaign operation lock (oplock.py, N-8).
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from safeops.environment.manager import EnvironmentManager, QuarantineFailed
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.admission import admit
from safeops.experiment.campaign.durable import (
    AgentStageMarker,
    CallJournal,
    DurableEvidenceError,
    MarkerState,
    read_journal,
    read_regular,
)
from safeops.experiment.campaign.evidence import read_capacity_proofs
from safeops.experiment.campaign.execution.identity import current_provider_section
from safeops.experiment.campaign.execution.pricing import Priced, price_rows
from safeops.experiment.campaign.execution.provider import guarded_agent_factory
from safeops.experiment.campaign.execution.quarantine import (
    ATTRIBUTED_RECOVERY,
    REVERIFIED_AFTER_REMOVAL,
    QuarantineAttempt,
    QuarantineBindingError,
    Verifier,
    WorkerQuarantineError,
    attributed_binding,
    clean_problems,
    marker_bytes,
    marker_sha256,
    own_record,
    read_worker_ledger,
    record_cleared,
    record_observed,
    remove_marker,
    unrecorded_quarantines,
)
from safeops.experiment.campaign.execution.wiring import (
    AttemptWiring,
    ProcessConditions,
    RunnerLifecycle,
    WiringError,
    final_runner,
)
from safeops.experiment.campaign.manifest import (
    FREEZE_ANCHOR_FIELD,
    Accounting,
    EventKind,
    ManifestError,
    NoRecordReason,
    OutcomeStatus,
    RebuildResult,
    ReviewDisposition,
    UnitDisposition,
    make_event,
    parse_manifest,
)
from safeops.experiment.campaign.oplock import campaign_operation
from safeops.experiment.campaign.schedule import Role
from safeops.experiment.campaign.state import (
    Action,
    CampaignState,
    Next,
    Reservation,
    Stage,
    append,
    reconstruct,
)
from safeops.experiment.unit import RunUnit

MANIFEST_NAME = "manifest.jsonl"
RECORDS_DIR = "runs"  # B1: a Phase-A record is runs/<run_id>.json under the campaign directory
ATTEMPTS_DIR = "attempts"  # attempts/<reservation_id>/: the marker, the journal, the audit
AUDIT_SUBDIR = "executor-audit"
MAX_RECORD_BYTES = 1 << 26
MAX_STEPS = 10_000  # a bound on one run's loop; the schedule itself ends it far earlier


class PhaseARefused(Exception):
    """The operation can't proceed now; nothing (more) was written by this call."""


class Exit(StrEnum):
    """Why a Phase-A run stopped launching attempts (A19.9)."""

    STOPPED = "stopped"  # a STOP awaits its owner review
    REBUILD_REQUIRED = "rebuild_required"  # an outstanding obligation: `campaign rebuild`
    REBUILD_IN_PROGRESS = "rebuild_in_progress"  # an unconcluded B3b-1 binding
    WORKER_QUARANTINED = "worker_quarantined"  # the worker's own quarantine is unresolved
    TERMINATED = "terminated"  # the owner terminated: no further execution (A17.2)
    PHASE_A_COMPLETE = "phase_a_complete"  # every Phase-A position resolved
    CLOSED = "closed"
    ATTEMPTED = "attempted"  # step(): one attempt (or refusal) was made


@dataclass(frozen=True)
class AttemptReport:
    reservation_id: str
    run_id: str
    position: int
    unit: tuple
    attempt_number: int
    admitted: bool
    status: str | None  # completed | discarded | no_record; None if refused
    accounting: Accounting | None
    cost_usd: str | None
    quarantine: RebuildResult | None


@dataclass(frozen=True)
class RunReport:
    exit: Exit
    attempts: tuple[AttemptReport, ...]
    next: Next


@dataclass(frozen=True)
class PhaseAWiring(AttemptWiring):
    """A Phase-A attempt's wiring: B3a's, plus the attempt's campaign quarantine seam."""

    quarantine: QuarantineAttempt | None = None


def bound_worker_environment(conditions: ProcessConditions) -> EnvironmentManager:
    """The campaign-side EnvironmentManager of the worker's own quarantine marker and clean-state
    check (Repair 2): built from exactly the once-bound topology and cluster configuration objects,
    as every attempt environment is, so its marker is the one every attempt's quarantine writes."""
    bound = conditions.bound()
    return EnvironmentManager(topology=bound.condition.topology, cluster=bound.cluster)


def campaign_runner(conditions: ProcessConditions, wiring: PhaseAWiring):
    """The production runner for one Phase-A attempt: B3a's final-path runner (runner.wire_runner
    over the once-bound conditions, `is_pilot_run = false`) whose environment is built from the
    same bound topology and cluster configuration with the attempt's quarantine seam (N-4(a);
    the owner's environment ruling for B3b-2a). Both environments must hold exactly the once-bound
    objects (identity, never equality): no reload, no second configuration."""
    runner = final_runner(conditions, wiring)
    original = runner.environment
    runner.environment = wiring.quarantine.environment(conditions.bound())
    bound = conditions.bound()
    for env in (original, runner.environment):
        if (
            getattr(env, "_cfg", None) is not bound.cluster
            or getattr(env, "_topology", None) is not bound.condition.topology
        ):
            raise WiringError("an attempt environment is not built from the once-bound conditions")
    return runner


@dataclass
class _Live:
    """What this process knows about an attempt it ran (never available after a restart)."""

    quarantine: QuarantineAttempt
    quarantine_failed: bool = False


def _at(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class PhaseACampaign:
    def __init__(
        self,
        *,
        campaign_dir: Path,
        qualification_root: Path,
        conditions: ProcessConditions,
        evidence: Callable[[], dict],
        rate_rows: Callable[[], tuple],
        instance: Callable[[], str],
        verifier: Verifier,
        runner_factory: Callable[[PhaseAWiring], object] | None = None,
        worker_environment: Callable[[], EnvironmentManager] | None = None,
        agent_factory: Callable[[AgentStageMarker, CallJournal], Callable] = guarded_agent_factory,
        physical: Callable | None = None,
        environ: Mapping[str, str] = os.environ,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
        checkpoint: Callable[[str], None] = lambda name: None,
    ) -> None:
        self.campaign_dir = Path(campaign_dir)
        self.qualification_root = Path(qualification_root)
        self.conditions = conditions
        self._evidence = evidence
        self._rate_rows = rate_rows
        self._instance = instance
        self.verifier = verifier
        self._agent_factory = agent_factory
        self._physical = physical
        self._environ = environ
        self._clock = clock
        self._new_id = new_id
        self._checkpoint = checkpoint  # a test seam: named points a crash can be injected at
        self.lifecycle = RunnerLifecycle(
            runner_factory or (lambda wiring: campaign_runner(self.conditions, wiring))
        )
        # A test seam only (never a command option): the default is the once-bound environment.
        self._worker_environment = worker_environment or (
            lambda: bound_worker_environment(self.conditions)
        )
        self.refusal_detail: str | None = None  # why the last step ended WORKER_QUARANTINED
        self._parsed: tuple[bytes, tuple[dict, ...]] | None = None  # PERF-N1: see _events

    # --- reading -------------------------------------------------------------------------------

    @property
    def manifest_path(self) -> Path:
        return self.campaign_dir / MANIFEST_NAME

    def _now(self) -> tuple[datetime, str]:
        t = self._clock()
        return t, _at(t)

    def _raw(self) -> bytes:
        path = self.manifest_path
        if path.is_symlink() or not path.is_file():
            raise PhaseARefused("no regular campaign manifest: open the campaign first")
        return path.read_bytes()

    def _events(self, raw: bytes) -> tuple[dict, ...]:
        """B1's strict `parse_manifest(raw)`, parsed at most once per distinct manifest content
        (PERF-N1, a semantics-preserving optimization). The one memoized result is reused only for
        bytes equal, compared in full, to the bytes that produced it: parse_manifest is a pure
        function of its bytes, so a reuse is exactly the value a fresh parse returns. An append
        always extends the bytes, and every read, re-read, recovery, operation and lock boundary
        still obtains its bytes as before, so changed content is always parsed afresh. Nothing is
        read from disk here; a refusal (or a non-bytes argument) is never memoized and raises
        exactly as parse_manifest does."""
        memo = self._parsed
        if memo is not None and type(raw) is bytes and memo[0] == raw:
            return memo[1]
        events = parse_manifest(raw)
        self._parsed = (raw, events)
        return events

    def trusted_run_ids(self, raw: bytes) -> frozenset[str]:
        """The qualification's trusted run ids, from its retained manifest under the campaign's
        own anchor (A19.1, A17.3); never a caller's list."""
        events = self._events(raw)
        anchor = events[0].get(FREEZE_ANCHOR_FIELD)
        if anchor is None:
            raise PhaseARefused("not a final-campaign manifest: no freeze anchor")
        try:
            return q.require_qualification_success(self.qualification_root, anchor)
        except (q.QualificationRefused, q.QualificationError) as exc:
            raise PhaseARefused(f"no qualification authority: {exc}") from None

    def _load(self, raw: bytes | None = None) -> tuple[bytes, CampaignState, frozenset]:
        raw = self._raw() if raw is None else raw
        trusted = self.trusted_run_ids(raw)
        return raw, reconstruct(self._events(raw), qualification_run_ids=trusted), trusted

    def _append(self, raw: bytes, kind: EventKind, trusted: frozenset, **fields) -> bytes:
        event = make_event(kind, len(self._events(raw)), self._now()[1], **fields)
        return append(self.manifest_path, raw, event, qualification_run_ids=trusted)

    def _attempt_dir(self, reservation_id: str) -> Path:
        return self.campaign_dir / ATTEMPTS_DIR / reservation_id

    def _marker(self, r: Reservation) -> AgentStageMarker:
        return AgentStageMarker(
            self._attempt_dir(r.reservation_id),
            attempt_id=r.reservation_id,
            run_id=r.run_id,
            clock=lambda: self._now()[1],
        )

    # --- read-only status ----------------------------------------------------------------------

    def status(self) -> dict:
        """Read-only: nothing is created, locked or written."""
        raw, state, _trusted = self._load()
        nxt = state.next()
        bindings = rb.read_bindings(self.campaign_dir)
        unconcluded = rb.check_bindings(bindings, raw)
        return {
            "next": nxt.action.value,
            "next_position": None if nxt.position is None else nxt.position.position,
            "pending": None if state.pending() is None else state.pending().reservation_id,
            "unresolved_stops": [s.seq for s in state.unresolved_stops],
            "required_stops": [r.trigger_seq for r in state.required_stops],
            "rebuild_obligation": None if state.obligation is None else state.obligation.seq,
            "rebuild_necessities": state.rebuild_necessity_count,
            "unconcluded_binding": None if unconcluded is None else unconcluded.stem,
            "unrecorded_runner_quarantines": [
                b.reservation_id for b in unrecorded_quarantines(self.campaign_dir, raw)
            ],
            "consumed_stops": sorted(rb.consumed_stops(bindings)),
            "refreshed_stops": sorted(rb.refreshed_stops(state)),
            "terminated_by": state.terminated_by,
            "reattempts_authorized": sorted(p for (_role, p) in state.authorized),
            "terminally_missing": state.terminally_missing_positions(Role.PHASE_A),
            "phase_a": state.discard_report(Role.PHASE_A),
            "reconciliation_problems": list(
                rc.verify_retained(
                    rc.campaign_reconciliations(raw),
                    self.campaign_dir / rc.CAMPAIGN_RECONCILIATIONS,
                    role=rc.ReconciliationRole.PHASE_A,
                )
            ),
        }

    # --- mutating operations (the exclusive campaign lock, N-8) --------------------------------

    @campaign_operation
    def run(self) -> RunReport:
        """Run Phase-A attempts in B1's order until a STOP, a rebuild the operator must run,
        termination or Phase-A completion (A19.9). Resuming is running it again."""
        reports: list[AttemptReport] = []
        for _ in range(MAX_STEPS):
            exit_, report, nxt = self._step()
            if report is not None:
                reports.append(report)
            if exit_ is not Exit.ATTEMPTED:
                return RunReport(exit_, tuple(reports), nxt)
        raise PhaseARefused("the run did not reach an exit condition within its step bound")

    @campaign_operation
    def step(self) -> RunReport:
        """At most one attempt (or one admission refusal), after recovery and settlement."""
        exit_, report, nxt = self._step()
        return RunReport(exit_, () if report is None else (report,), nxt)

    @campaign_operation
    def recover(self) -> CampaignState:
        """Finish whatever an interrupted process left and settle retained evidence; launches
        nothing."""
        self._recover()
        return self._load()[1]

    @campaign_operation
    def review(
        self,
        *,
        stop_seq: int,
        disposition: ReviewDisposition,
        unit_disposition: UnitDisposition | None,
        note: str | None,
    ) -> CampaignState:
        """One owner review of one retained STOP (A15.2-A15.11, A17.2). It changes authority
        only: nothing is executed, reserved, rebuilt or retried here."""
        if type(disposition) is not ReviewDisposition:
            raise PhaseARefused("the disposition is resume or terminate")
        if unit_disposition is not None and type(unit_disposition) is not UnitDisposition:
            raise PhaseARefused("the unit disposition is leave_missing or reattempt_same_unit")
        raw, _state, trusted = self._load()
        raw = rb.record_stops(  # every required STOP is retained before any review (A15.2)
            self.manifest_path, raw, at=self._now()[1], qualification_run_ids=trusted
        )
        try:
            raw = self._append(
                raw,
                EventKind.OWNER_REVIEW,
                trusted,
                stop_seq=stop_seq,
                disposition=disposition.value,
                unit_disposition=None if unit_disposition is None else unit_disposition.value,
                note=note,
            )
        except ManifestError as exc:
            raise PhaseARefused(f"the review is refused: {exc}") from None
        return self._load(raw)[1]

    @campaign_operation
    def reconcile(self, rec: rc.Reconciliation) -> CampaignState:
        """One provider-side reconciliation of one UNRECONCILED Phase-A attempt (A19.4):
        write-once evidence, its `attempt_accounted`, then the overrun STOP it requires (A18.4)."""
        raw, _state, trusted = self._load()
        try:
            raw = rc.reconcile_campaign(
                self.manifest_path,
                raw,
                rec,
                campaign_dir=self.campaign_dir,
                qualification_run_ids=trusted,
            )
        except (rc.ReconciliationError, ManifestError) as exc:
            raise PhaseARefused(f"the reconciliation is refused: {exc}") from None
        raw = rb.record_stops(
            self.manifest_path, raw, at=self._now()[1], qualification_run_ids=trusted
        )
        return self._load(raw)[1]

    # --- one step ------------------------------------------------------------------------------

    def _step(self) -> tuple[Exit, AttemptReport | None, Next]:
        self.refusal_detail = None
        raw = self._recover()
        raw, state, trusted = self._load(raw)
        nxt = state.next()
        if nxt.action is Action.CLOSED:
            return Exit.CLOSED, None, nxt
        if rb.check_bindings(rb.read_bindings(self.campaign_dir), raw) is not None:
            return Exit.REBUILD_IN_PROGRESS, None, nxt  # never launch beside a bound rebuild
        if state.terminated_by is not None:
            return Exit.TERMINATED, None, nxt
        if nxt.action is Action.STOPPED:
            return Exit.STOPPED, None, nxt
        if nxt.action is Action.REBUILD_REQUIRED:
            return Exit.REBUILD_REQUIRED, None, nxt
        if nxt.action is Action.RECORD_STOP:
            raise PhaseARefused("a required STOP could not be retained")
        if nxt.action is Action.CLOSE or nxt.position.role is not Role.PHASE_A:
            return Exit.PHASE_A_COMPLETE, None, nxt
        if nxt.action is not Action.RESERVE:  # pragma: no cover - B1's closed list
            raise PhaseARefused(f"unexpected next action {nxt.action}")
        if unrecorded_quarantines(self.campaign_dir, raw):  # A19.6: recovery first (CW-1)
            return Exit.REBUILD_IN_PROGRESS, None, nxt
        detail = self._worker_quarantine(raw, state)  # CWN2-SC-1: before any reservation
        if detail is not None:
            self.refusal_detail = detail
            return Exit.WORKER_QUARANTINED, None, nxt
        return Exit.ATTEMPTED, self._attempt(raw, state, trusted, nxt), nxt

    def _worker(self) -> EnvironmentManager:
        env = self._worker_environment()
        bound = self.conditions.bound()
        if (
            getattr(env, "_cfg", None) is not bound.cluster
            or getattr(env, "_topology", None) is not bound.condition.topology
        ):
            raise WiringError("the worker environment is not built from the once-bound conditions")
        return env

    def _worker_quarantine(self, raw: bytes, state: CampaignState) -> str | None:
        """Resolve the worker's own quarantine before a reservation (Repair 2). None when the next
        reservation may proceed; otherwise why it may not (nothing is reserved; never an attempt).
        Writes only the campaign's worker-quarantine ledger and, after clean verification, removes
        an attributed marker; never a manifest event."""
        env = self._worker()
        at = self._now()[1]
        try:
            data = marker_bytes(env)
            if data is not None:
                digest = marker_sha256(data)
                record_observed(self.campaign_dir, digest, at=at)
                self._checkpoint("marker_observed")
                owner = attributed_binding(self.campaign_dir, raw, digest)
                if owner is None:
                    return (
                        "the worker quarantine marker is not attributable to a verified"
                        " runner-quarantine recovery of this campaign"
                    )
                problems = clean_problems(env, self.verifier, state)
                if problems:
                    return "the worker is not verified clean: " + ", ".join(problems)
                record_cleared(
                    self.campaign_dir,
                    digest,
                    basis=ATTRIBUTED_RECOVERY,
                    reservation_id=owner.reservation_id,
                    at=at,
                )
                self._checkpoint("marker_clear_recorded")
                remove_marker(env, digest)
                self._checkpoint("marker_cleared")
            unresolved = read_worker_ledger(self.campaign_dir).unresolved()
            if unresolved:  # removed by other means: absence alone is no clean verification
                problems = clean_problems(env, self.verifier, state)
                if problems:
                    return (
                        "an observed worker quarantine marker was removed without the"
                        " campaign's clean verification, and re-verification failed: "
                        + ", ".join(problems)
                    )
                for digest in unresolved:
                    record_cleared(
                        self.campaign_dir,
                        digest,
                        basis=REVERIFIED_AFTER_REMOVAL,
                        reservation_id=None,
                        at=at,
                    )
        except (
            WorkerQuarantineError,
            QuarantineBindingError,
            DurableEvidenceError,
            OSError,
        ) as exc:
            return f"the worker quarantine can't be resolved: {exc}"
        return None

    def _attempt(
        self, raw: bytes, state: CampaignState, trusted: frozenset, nxt: Next
    ) -> AttemptReport:
        position = nxt.position  # B1's own: the committed schedule's next unresolved position
        reservation_id, run_id = self._new_id(), self._new_id()
        try:
            raw = self._append(
                raw,
                EventKind.ATTEMPT_RESERVED,
                trusted,
                reservation_id=reservation_id,
                role=Role.PHASE_A.value,
                position=position.position,
                fault_id=position.fault_id,
                fault_seed=position.fault_seed,
                trial_index=position.trial_index,
                attempt_number=nxt.attempt_number,
                run_id=run_id,
                campaign_commit=state.opened["campaign_commit"],
                model_id=state.opened["model_id"],
                cluster_instance=self._instance(),
            )
        except ManifestError as exc:
            raise PhaseARefused(f"the reservation is refused: {exc}") from None
        self._checkpoint("reserved")
        evidence, proofs = self._admission_inputs()
        admission = admit(
            self.manifest_path,
            raw,
            reservation_id,
            campaign_dir=self.campaign_dir,
            evidence=evidence,
            capacity_proofs=proofs,
            now=self._now()[0],
            qualification_run_ids=trusted,
        )
        raw = admission.raw
        report = dict(
            reservation_id=reservation_id,
            run_id=run_id,
            position=position.position,
            unit=position.unit,
            attempt_number=nxt.attempt_number,
        )
        if not admission.decision.accepted:  # the refusal and its STOP: one publication
            return AttemptReport(
                **report,
                admitted=False,
                status=None,
                accounting=None,
                cost_usd=None,
                quarantine=None,
            )
        self._checkpoint("admitted")
        state = reconstruct(self._events(raw), qualification_run_ids=trusted)
        r = state.reservations[reservation_id]
        runner, live = self._runner(state, r)  # built and checked before the start is retained
        raw = self._append(raw, EventKind.ATTEMPT_STARTED, trusted, reservation_id=reservation_id)
        self._checkpoint("started")
        live.quarantine_failed = self._run(runner, r)
        self._checkpoint("executed")
        raw = self._finish(reservation_id, live=live, recovered=False)
        _raw, state, _ = self._load(raw)
        r = state.reservations[reservation_id]
        quarantine = self._quarantine_result(raw, reservation_id)
        return AttemptReport(
            **report,
            admitted=True,
            status=r.outcome["status"],
            accounting=r.accounting,
            cost_usd=r.cost_usd,
            quarantine=quarantine,
        )

    def _admission_inputs(self) -> tuple[dict, tuple[bytes, ...]]:
        proofs = read_capacity_proofs(self.campaign_dir)
        evidence = dict(self._evidence())
        evidence["provider"] = current_provider_section(proofs, self._environ)  # A19.7
        return evidence, proofs

    def _runner(self, state: CampaignState, r: Reservation):
        adir = self._attempt_dir(r.reservation_id)
        marker = self._marker(r)
        journal = CallJournal(
            adir, attempt_id=r.reservation_id, run_id=r.run_id, clock=lambda: self._now()[1]
        )
        factory = self._agent_factory(marker, journal)
        if (
            getattr(factory, "marker", None) is not marker
            or getattr(factory, "journal", None) is not journal
        ):
            raise PhaseARefused("the agent stage is not behind this attempt's marker and journal")
        quarantine = QuarantineAttempt(
            self.verifier, reservation_id=r.reservation_id, state=state, physical=self._physical
        )
        wiring = PhaseAWiring(
            run_id=r.run_id,
            records_dir=self.campaign_dir / RECORDS_DIR,
            audit_root=adir / AUDIT_SUBDIR,
            agent_factory=factory,
            quarantine=quarantine,
        )
        runner = self.lifecycle.runner_for(wiring)
        # ENV-N1: the seam's own EnvironmentManager (where its physical rebuild runs) is exactly
        # the runner's (object identity; callable equality alone proves nothing about that).
        if not quarantine.bound_to(runner.environment):
            raise WiringError("the campaign quarantine seam is not the runner's environment")
        # N-4(a): the runner's own quarantine rebuild must go through this attempt's campaign
        # seam (the environment's rebuild injection point), never around it.
        if getattr(runner.environment, "_rebuild", None) != quarantine.rebuild:
            raise WiringError("the runner's quarantine does not go through the campaign seam")
        return runner, _Live(quarantine)

    def _run(self, runner, r: Reservation) -> bool:
        """Run the attempt; True when its quarantine failed (the halted worker). Every other
        outcome is judged from durable evidence only, never from the error."""
        fault_id, fault_seed, trial_index = r.unit
        try:
            runner.run(RunUnit(fault_id, fault_seed, trial_index), run_id=r.run_id)
        except QuarantineFailed:
            return True
        except Exception:
            return False
        return False

    # --- outcome, accounting, quarantine and STOPs from durable evidence ----------------------

    def _record(self, r: Reservation) -> tuple[bytes | None, object | None]:
        from safeops.experiment.schema import RecordValidationError, validate_record_json

        path = self.campaign_dir / RECORDS_DIR / f"{r.run_id}.json"
        try:
            raw = read_regular(path, limit=MAX_RECORD_BYTES)
        except (OSError, DurableEvidenceError):
            return None, None  # absent, unreadable or not a regular file: no record
        try:
            record = validate_record_json(raw.decode("utf-8"))
        except (UnicodeDecodeError, RecordValidationError, RecursionError, ValueError):
            return None, None
        unit = (record.unit.fault_id, record.unit.fault_seed, record.unit.trial_index)
        if (
            record.run_id != r.run_id
            or unit != tuple(r.unit)
            or record.provenance.is_pilot_run is not False  # only the final path's record
        ):
            return None, None
        return raw, record

    def _outcome_fields(self, r: Reservation, *, recovered: bool) -> dict:
        raw, record = self._record(r)
        if record is None:  # A19.3, exactly as the qualification: from durable evidence only
            return {
                "status": OutcomeStatus.NO_RECORD.value,
                "record_path": None,
                "record_sha256": None,
                "discard": None,
                "no_record": {
                    "reason": NoRecordReason.UNKNOWN.value,
                    "agent_stage_entered": self._marker(r).agent_stage_entered(),
                },
                "reset_verified": None,
                "recovered": recovered,
            }
        fields = {
            "record_path": f"{RECORDS_DIR}/{r.run_id}.json",
            "record_sha256": hashlib.sha256(raw).hexdigest(),
            "no_record": None,
            "reset_verified": record.reset_verified,
            "recovered": recovered,
        }
        if record.discarded:
            d = record.discard_reason
            return {
                **fields,
                "status": OutcomeStatus.DISCARDED.value,
                "discard": {"phase": d.phase, "cause": d.cause},
            }
        return {**fields, "status": OutcomeStatus.COMPLETED.value, "discard": None}

    def _price(self, r: Reservation) -> Priced:
        """A19.3/A19.4, as the qualification: the durable journal only. No record: $0 only when
        the marker is provably absent and the journal empty; otherwise UNRECONCILED with the
        PARTIAL known amount. A record whose ledger differs from the journal: UNRECONCILED."""
        adir = self._attempt_dir(r.reservation_id)
        try:
            rows = read_journal(adir, attempt_id=r.reservation_id, run_id=r.run_id)
        except DurableEvidenceError:
            return Priced(Accounting.UNRECONCILED, None, 0)
        adapter = self.conditions.bound().adapter
        _raw, record = self._record(r) if r.outcome["record_path"] is not None else (None, None)
        if record is None:
            if self._marker(r).state() is MarkerState.ABSENT:
                if rows:
                    return Priced(Accounting.UNRECONCILED, None, len(rows))
                return Priced(Accounting.RECONCILED, "0", 0)
            known = price_rows(
                rows, adapter=adapter, started_at=self._started_at(r), rate_rows=self._rate_rows
            )
            return Priced(Accounting.UNRECONCILED, known.cost_usd, len(rows))
        if [c.model_dump() for c in record.model_calls or []] != list(rows):
            return Priced(Accounting.UNRECONCILED, None, len(rows))
        return price_rows(
            rows, adapter=adapter, started_at=record.started_at, rate_rows=self._rate_rows
        )

    def _started_at(self, r: Reservation) -> datetime:
        for e in self._events(self._raw()):
            if (
                e["kind"] == EventKind.ATTEMPT_STARTED.value
                and e["reservation_id"] == r.reservation_id
            ):
                return datetime.fromisoformat(e["at"].replace("Z", "+00:00"))
        raise PhaseARefused("the attempt has no retained start")

    def _finish(self, reservation_id: str, *, live: _Live | None, recovered: bool) -> bytes:
        raw, state, trusted = self._load()
        r = state.reservations[reservation_id]
        if r.stage is Stage.STARTED:
            raw = self._append(
                raw,
                EventKind.ATTEMPT_OUTCOME,
                trusted,
                reservation_id=reservation_id,
                **self._outcome_fields(r, recovered=recovered),
            )
            self._checkpoint("outcome")
        return self._settle(raw, trusted, live={reservation_id: live} if live else {})

    def _settle(self, raw: bytes, trusted: frozenset, *, live: dict) -> bytes:
        """Retain what durable evidence already decides: accounting for every outcome without
        it, every runner quarantine not yet recorded, then every required STOP."""
        state = reconstruct(self._events(raw), qualification_run_ids=trusted)
        if state.pending() is not None:
            return raw
        for rid in state.order:
            r = state.reservations[rid]
            if r.role is Role.PHASE_A and r.stage is Stage.FINISHED and r.accounting is None:
                priced = self._price(r)
                raw = self._append(
                    raw,
                    EventKind.ATTEMPT_ACCOUNTED,
                    trusted,
                    reservation_id=rid,
                    accounting=priced.accounting.value,
                    cost_usd=priced.cost_usd,
                )
                self._checkpoint("accounted")
        for binding in unrecorded_quarantines(self.campaign_dir, raw):  # the one record (CW-1)
            rid = binding.reservation_id
            raw = self._record_quarantine(raw, trusted, rid, live.get(rid))
        return rb.record_stops(
            self.manifest_path, raw, at=self._now()[1], qualification_run_ids=trusted
        )

    def _quarantine_result(self, raw: bytes, reservation_id: str) -> RebuildResult | None:
        """The runner quarantine's own recorded result (never a B3b-1 binding's rebuild)."""
        own = own_record(self._events(raw), rb.read_bindings(self.campaign_dir), reservation_id)
        return None if own is None else own[1]

    def _record_quarantine(
        self, raw: bytes, trusted: frozenset, reservation_id: str, live: _Live | None
    ) -> bytes:
        """One `cluster_rebuilt` for the attempt's runner quarantine, whose durable binding
        `unrecorded_quarantines` found without a record of its own. Verified only when this
        process's seam verified it and the quarantine completed; after a restart the verification
        is repeated first, never the rebuild (A19.6). Never after termination (A17.2) and never
        beside an unconcluded B3b-1 binding."""
        state = reconstruct(self._events(raw), qualification_run_ids=trusted)
        if state.terminated_by is not None or state.pending() is not None:
            return raw
        if rb.check_bindings(rb.read_bindings(self.campaign_dir), raw) is not None:
            return raw
        if live is not None and live.quarantine.invoked:
            verified = not live.quarantine_failed and live.quarantine.problems == ()
            instance = live.quarantine.instance if verified else None
        else:
            problems, instance = self.verifier.verify_rebuild(state)
            verified = not problems
        self._checkpoint("quarantine_reverified")
        raw = self._append(
            raw,
            EventKind.CLUSTER_REBUILT,
            trusted,
            result=(RebuildResult.VERIFIED if verified else RebuildResult.FAILED).value,
            cluster_instance=instance if verified else None,
            trigger_reservation_id=reservation_id,
        )
        self._checkpoint("quarantine_recorded")
        return raw

    # --- restart ---------------------------------------------------------------------------------

    def _recover(self) -> bytes:
        raw, state, trusted = self._load()
        unrecorded_quarantines(self.campaign_dir, raw)  # a foreign binding fails before any write
        pending = state.pending()
        if pending is not None and pending.stage in (Stage.RESERVED, Stage.ADMISSION_ACCEPTED):
            # A3: a reservation or acceptance retained before a restart is stale, never reused.
            raw = self._append(
                raw, EventKind.RESERVATION_ABANDONED, trusted, reservation_id=pending.reservation_id
            )
        elif pending is not None and pending.stage is Stage.STARTED:
            return self._finish(pending.reservation_id, live=None, recovered=True)
        return self._settle(raw, trusted, live={})
