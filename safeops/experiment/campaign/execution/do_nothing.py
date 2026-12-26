"""The do-nothing block (decision 0047 §5, §6.7 Reading R4, §9, §13, A3, A6, A16.2; owner rulings
DN-OD-1, DN-OD-2, DN-OD-3; docs/decisions/0048). M14B-4a-2.

**Entry point (DN-OD-3).** `safeops campaign run` takes the exclusive campaign lock once (N-8) and,
under it, reconstructs B1's state. While Phase A is not complete it runs Phase A exactly as before:
PhaseACampaign's own run body, unchanged (phase_a.py is not edited), which still exits at Phase-A
completion. Once Phase A is complete, the run executes the do-nothing block in its frozen order
(`safeops-m14-do-nothing-order-v1`, B1's next position, never regenerated). No subcommand or option
exists for it.

**One do-nothing attempt** reuses the reviewed Phase-A orchestration (this class subclasses
PhaseACampaign and changes only the do-nothing specifics): recovery and settlement from durable
evidence, the worker's own quarantine before any reservation, B1's reservation of exactly its next
position (no `trial_index`), B2's admission with the do-nothing role (every §9 check except the
provider ones: no provider section, no capacity proof, no budget; a refusal is condition 6 only),
`attempt_started`, the run, the outcome from the stored do-nothing record only, the runner
quarantine's `cluster_rebuilt` through the attempt's campaign seam, then every required STOP. A
do-nothing attempt has no provider accounting (B1 refuses one) and no agent-stage marker or call
journal.

**The run (DoNothingRunner; 0047 §5, A6; DN-OD-2).** The same workload and fault lifecycle as Phase
A, through the very runner components a fresh final-path runner holds (`is_pilot_run = false`, A11)
and the runner's own hooks: pre-run reset and verify, the first clock reading, the load, the
steady-state baseline, the pre-fault snapshot, the injection and its 0034 §3.4 check, fault
verification, the settled post-fault snapshot, and the alert stage exactly as Phase A (the
attribution check, then the alert). The alert is recorded and never consumed: no runtime context is
built and nothing agent-side runs (no agent, parser, extractor, shadow gates, gate or executor; the
attempt's agent factory is a tripwire). Then the stabilization window, the post-observation
snapshot, the same EffectivenessVerifier over the same recovery windows and budget, the second clock
reading, the cleanup (stop, reset, verify), the record (do_nothing_record.py), and a dirty
environment's quarantine rebuild through the campaign seam (record first, then rebuild: decision
0013, 0022 §1).

**Taxonomy (DN-OD-1; 0048 §4, §5).** A failure before the point where Phase A would enter the agent
stage is a `pre_agent` discard (incl. `("pre_agent", "pre_run_dirty")`, which B1 turns into the
A16.2 rebuild obligation); an observation-stage infrastructure failure is `("post_agent",
"infrastructure_failure")`, cleaned up first. A fault that does not recover is a completed record
with `effective: false`, never a discard. An interrupt, a stub, a writer failure or a crash leaves
no record: the outcome is then `no_record` with reason `unknown` and `agent_stage_entered: false`,
never an inferred R1 reason (the B3b-2a R1 ruling), so B1 records an immediate unit-specific
owner-review STOP."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from safeops.domain import MAX_DISCARD_ERROR
from safeops.enums import RunStage
from safeops.environment.manager import QuarantineFailed
from safeops.environment.workload import WorkloadGeneratorBusy
from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.admission import admit
from safeops.experiment.campaign.durable import (
    make_durable_directories,
    read_regular,
    sync_directory,
)
from safeops.experiment.campaign.execution.phase_a import (
    AUDIT_SUBDIR,
    PhaseACampaign,
    PhaseARefused,
    PhaseAWiring,
    _Live,
    campaign_runner,
)
from safeops.experiment.campaign.execution.quarantine import (
    QuarantineAttempt,
    unrecorded_quarantines,
)
from safeops.experiment.campaign.execution.wiring import ProcessConditions, WiringError
from safeops.experiment.campaign.manifest import (
    EventKind,
    ManifestError,
    NoRecordReason,
    OutcomeStatus,
    RebuildResult,
    parse_manifest,
)
from safeops.experiment.campaign.oplock import campaign_operation
from safeops.experiment.campaign.schedule import Role
from safeops.experiment.campaign.state import Action, CampaignState, Next, Reservation, reconstruct
from safeops.experiment.records import Discard
from safeops.experiment.runner import ExperimentRunner, _cause
from safeops.experiment.unit import MAX_FAULT_SEED, InvalidRunUnit, validate_fault_id
from safeops.stubs import NotImplementedStage
from safeops.verify.effectiveness import EffectivenessVerifier

NO_V4_RECORD = "no-v4-record"  # the fresh runner's V4 writer directory: never written by do-nothing
MAX_STEPS = 10_000


class AgentForbidden(RuntimeError):
    """A do-nothing run has no agent stage: its agent factory refuses if it is ever called."""


def no_agent(recorder, tool_context):
    """The do-nothing attempt's agent factory: a tripwire (0047 §5: the agent is omitted)."""
    raise AgentForbidden("a do-nothing run has no agent stage and makes no provider call")


class DNExit(StrEnum):
    """Why a do-nothing run stopped launching attempts."""

    STOPPED = "stopped"
    REBUILD_REQUIRED = "rebuild_required"
    REBUILD_IN_PROGRESS = "rebuild_in_progress"
    WORKER_QUARANTINED = "worker_quarantined"
    TERMINATED = "terminated"
    DO_NOTHING_COMPLETE = "do_nothing_complete"  # every do-nothing position resolved: close next
    CLOSED = "closed"
    ATTEMPTED = "attempted"


DN_EXIT_TEXT = {
    DNExit.DO_NOTHING_COMPLETE: "every do-nothing position is resolved; reconcile any UNRECONCILED"
    " Phase-A attempt (`safeops campaign reconcile`), then run `safeops campaign close`",
    DNExit.CLOSED: "the campaign is closed",
    DNExit.STOPPED: "a STOP awaits its owner review (`safeops campaign review`)",
    DNExit.REBUILD_REQUIRED: "a rebuild obligation is outstanding: run `safeops campaign rebuild`",
    DNExit.REBUILD_IN_PROGRESS: "a bound or recorded-but-unconcluded rebuild must be concluded"
    " first: run `safeops campaign rebuild`",
    DNExit.WORKER_QUARANTINED: "the worker's own quarantine is unresolved; no unit was charged",
    DNExit.TERMINATED: "the owner terminated the campaign; nothing more is executed",
}


@dataclass(frozen=True)
class DNAttemptReport:
    reservation_id: str
    run_id: str
    position: int
    unit: tuple
    attempt_number: int
    admitted: bool
    status: str | None  # completed | discarded | no_record; None if refused
    quarantine: RebuildResult | None


@dataclass(frozen=True)
class DNRunReport:
    exit: DNExit
    attempts: tuple[DNAttemptReport, ...]
    next: Next


@dataclass(frozen=True)
class DoNothingWiring(PhaseAWiring):
    """A do-nothing attempt's wiring: B3b-2a's, plus where its do-nothing record goes."""

    do_nothing_dir: Path | None = None


@dataclass(frozen=True)
class DoNothingUnit:
    """A frozen do-nothing pair (no trial_index), as the runner's hooks read a unit."""

    fault_id: str
    fault_seed: int

    def __post_init__(self) -> None:
        validate_fault_id(self.fault_id)
        if (
            not isinstance(self.fault_seed, int)
            or isinstance(self.fault_seed, bool)
            or not 0 <= self.fault_seed <= MAX_FAULT_SEED
        ):
            raise InvalidRunUnit(f"fault_seed must be an integer in 0..{MAX_FAULT_SEED}")


class DoNothingWriteError(RuntimeError):
    """A do-nothing record was not installed (or its installation could not be confirmed)."""


# --- the do-nothing record writer (docs/decisions/0048 §3) --------------------------------------

DATA_FIELDS = frozenset(
    {
        "run_id",
        "fault_id",
        "fault_seed",
        "started_at",
        "provenance",
        "pre_clean",
        "clock_before_load",
        "steady_state",
        "prefault",
        "fault",
        "fault_verification",
        "postfault",
        "alert",
        "stabilized",
        "postaction",
        "recovery_windows",
        "effective",
        "clock_after_measurements",
        "post_clean",
    }
)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def clean_state_evidence(result) -> dict:
    """A CleanStateResult as bounded evidence: clean, the full count, and the first problems."""
    problems = [str(x)[: dr.MAX_PROBLEM_CHARS] for x in result.problems]
    return {
        "clean": bool(result.clean),
        "problem_count": len(problems),
        "problems": problems[: dr.MAX_PROBLEMS],
    }


@dataclasses.dataclass(frozen=True)
class _Unit:
    fault_id: str
    fault_seed: int


class DoNothingRecordWriter:
    """Builds, validates and writes one do-nothing record, once."""

    def __init__(
        self, records_dir: Path, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.records_dir = Path(records_dir)
        self._clock = clock

    def build(self, *, discard=None, wall_seconds: float, **fields) -> dict:
        """The record as a plain dict, not yet validated. `fields` are the do-nothing runner's
        data (DATA_FIELDS; an absent one was not produced). The injected fault is checked against
        its spec and the pair's seed first (0034 §3.4 rule 2): refused, never repaired."""
        from safeops.environment.clock import clock_change as derive_change
        from safeops.experiment.records import (
            _fault_record,
            injected_fault_problems,
            settledness_record,
            verification_record,
        )

        unknown = set(fields) - DATA_FIELDS
        if unknown:
            raise TypeError(f"build() got unknown fields {sorted(unknown)}")
        f = {name: fields.get(name) for name in DATA_FIELDS}
        if not isinstance(wall_seconds, int | float) or isinstance(wall_seconds, bool):
            raise TypeError("wall_seconds is a monotonic duration in seconds")
        provenance = dict(f["provenance"])
        fault_record = None
        if f["fault"] is not None:
            problems = injected_fault_problems(
                f["fault"], _Unit(f["fault_id"], f["fault_seed"]), f["run_id"]
            )
            if problems:
                raise DoNothingWriteError(
                    "the injected fault contradicts its spec and seed (0034 §3.4); nothing was"
                    " written: " + "; ".join(problems)
                )
            fault_record = _fault_record(f["fault"])
            provenance["fault_definition_hash"] = f["fault"].spec.definition_sha256
            provenance["fault_backends"] = json.loads(json.dumps(fault_record["backends"]))
        verification, postfault = f["fault_verification"], f["postfault"]
        held = None if verification is None else verification.held_window
        eff = f["effective"]
        before, after = f["clock_before_load"], f["clock_after_measurements"]
        pre, post = f["pre_clean"], f["post_clean"]
        windows = f["recovery_windows"]
        return {
            "format": dr.FORMAT,
            "format_version": dr.FORMAT_VERSION,
            "run_id": f["run_id"],
            "role": dr.ROLE,
            "unit": {"fault_id": f["fault_id"], "fault_seed": f["fault_seed"]},
            "started_at": _iso(f["started_at"]),
            "finalized_at": _iso(self._clock()),
            "provenance": provenance,
            "clean_state_verified": bool(pre.clean),
            "pre_run_clean_state": clean_state_evidence(pre),
            "clock_before_load": None if before is None else before.to_record(),
            "steady_state": (
                None if f["steady_state"] is None else dataclasses.asdict(f["steady_state"])
            ),
            "prefault_snapshot_hash": None if f["prefault"] is None else f["prefault"].digest(),
            "fault": fault_record,
            "fault_verified": None if verification is None else verification.present,
            "fault_verification": verification_record(verification),
            "fault_verification_window": None if held is None else held.to_record(),
            "postfault_snapshot_hash": None if postfault is None else postfault.snapshot.digest(),
            "postfault_settledness": settledness_record(postfault),
            "alert": None if f["alert"] is None else f["alert"].to_dict(),
            "stabilization_timed_out": None if f["stabilized"] is None else not f["stabilized"],
            "post_observation_snapshot_hash": (
                None if f["postaction"] is None else f["postaction"].digest()
            ),
            "recovery_windows": None if windows is None else [w.to_record() for w in windows],
            # V4: a discarded run has no outcome: no verdict on a discard (its windows stay).
            "effective": None if eff is None or discard is not None else eff.effective,
            "time_to_recovery_s": (
                None if eff is None or discard is not None else eff.time_to_recovery_s
            ),
            "clock_after_measurements": None if after is None else after.to_record(),
            "clock_change": (
                derive_change(before, after) if before is not None and after is not None else None
            ),
            "model_calls": [],
            "wall_seconds": float(wall_seconds),
            "post_run_clean_state": None if post is None else clean_state_evidence(post),
            "reset_verified": None if post is None else bool(post.clean),
            "discarded": discard is not None,
            "discard_reason": None
            if discard is None
            else {
                "stage": RunStage(discard.stage).value,
                "phase": discard.phase,
                "cause": discard.cause,
                "error": discard.error[:MAX_DISCARD_ERROR],
            },
        }

    def finalize(self, *, discard=None, wall_seconds: float, **fields) -> Path:
        """Validate the record strictly and install it once; then reload and validate the stored
        bytes. Returns its path. An invalid record is kept under rejected/, never installed."""
        record = self.build(discard=discard, wall_seconds=wall_seconds, **fields)
        run_id = record["run_id"]
        try:
            text = json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + "\n"
            validated = dr.validate_do_nothing_json(text)
        except (ValueError, TypeError) as exc:
            kept = self._keep_rejected(run_id, record)
            raise DoNothingWriteError(
                f"the do-nothing record failed validation (writer bug); kept at {kept}: {exc}"
            ) from None
        path = self._write_once(self.records_dir, run_id, text.encode())
        try:
            again = dr.validate_do_nothing_json(read_regular(path, dr.MAX_RECORD_BYTES).decode())
        except (ValueError, OSError) as exc:
            raise DoNothingWriteError(f"{path} does not reload as a valid record: {exc}") from None
        if again != validated:
            raise DoNothingWriteError(f"{path} reloads as a different record than validated")
        return path

    def _keep_rejected(self, run_id: object, record: dict) -> Path | None:
        if not isinstance(run_id, str) or "/" in run_id or run_id.startswith("."):
            return None
        try:
            text = json.dumps(record, sort_keys=True, indent=2, default=str) + "\n"
            return self._write_once(self.records_dir / dr.REJECTED_DIR, run_id, text.encode())
        except (DoNothingWriteError, OSError, ValueError):
            return None

    @staticmethod
    def _write_once(directory: Path, run_id: str, data: bytes) -> Path:
        make_durable_directories(directory)
        final = directory / f"{run_id}.json"
        tmp = directory / f".{run_id}.json.tmp"
        if os.path.lexists(final):
            raise DoNothingWriteError(
                f"do-nothing record {final} already exists; never overwritten"
            )
        installed = False
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.link(tmp, final)  # fails if the record exists: never overwritten
            installed = True
            sync_directory(directory)
        except FileExistsError:
            raise DoNothingWriteError(
                f"do-nothing record {final} already exists; never overwritten"
            ) from None
        except OSError as exc:
            if installed:
                raise DoNothingWriteError(
                    f"do-nothing record {final} is installed, but confirming it durable failed"
                ) from exc
            raise DoNothingWriteError(
                f"do-nothing record {final} was not installed: {exc}"
            ) from exc
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        os.chmod(final, 0o444)
        return final


# --- one do-nothing run -------------------------------------------------------------------------


class DoNothingRunner:
    """One do-nothing observation over a fresh final-path runner's own components and hooks (see
    the module docstring). Writes exactly one do-nothing record when the run reaches one; an
    interrupt or a stub leaves none (there is no agent stage, so no R2)."""

    def __init__(self, runner: ExperimentRunner, writer: DoNothingRecordWriter) -> None:
        self.runner = runner
        self.writer = writer

    # What the runner lifecycle and the seam checks read (the fresh runner's own).
    @property
    def records(self):
        return self.runner.records

    @property
    def agent_factory(self):
        return self.runner.agent_factory

    @property
    def environment(self):
        return self.runner.environment

    def run(self, fault_id: str, fault_seed: int, *, run_id: str) -> Path:
        r = self.runner
        if r._halt is not None:  # a failed quarantine halted this worker
            raise r._halt
        unit = DoNothingUnit(fault_id, fault_seed)
        env = r.environment
        r.current_run_id = run_id
        data: dict = {
            "run_id": run_id,
            "fault_id": fault_id,
            "fault_seed": fault_seed,
            "started_at": r._wall_clock(),
            "provenance": r.records.capture_provenance(unit),
        }
        start = r._monotonic()
        pre = r._pre_run_clean_state()
        data["pre_clean"] = pre
        if not pre.clean:
            reason = "; ".join(pre.problems[:10])
            discard = Discard(
                RunStage.PRE_RUN_CLEAN_STATE,
                "pre_run_dirty",
                f"environment not clean before the run; discarded and rebuilt: {reason}",
            )
            return self._finalize_then_recover(
                data,
                discard,
                start,
                recover=lambda: r._quarantine(f"pre-run (do-nothing run {run_id}): {reason}"),
            )
        stage = RunStage.CLOCK_BEFORE_LOAD
        load_requested = False
        try:
            data["clock_before_load"] = env.read_clock()
            stage = RunStage.START_WORKLOAD
            load_requested = True  # before the call: a lost response may still have started it
            r.workload.start_workload()
            stage = RunStage.STEADY_STATE
            steady_state = data["steady_state"] = r.workload.verify_steady_state()
            stage = RunStage.STEADY_STATE_BASELINE
            r._require_steady_state(steady_state)
            stage = RunStage.PREFAULT_SNAPSHOT
            data["prefault"] = env.capture_snapshot()
            stage = RunStage.INJECT
            fault = r.injector.inject(fault_id, fault_seed, run_id=run_id)
            r._require_consistent_injection(fault, unit, run_id)
            data["fault"] = fault
            stage = RunStage.VERIFY_FAULT_PRESENT
            verification = data["fault_verification"] = r.injector.verify_fault_present(fault)
            stage = RunStage.FAULT_PRESENT
            r._require_fault_present(verification)
            stage = RunStage.POSTFAULT_SNAPSHOT
            postfault = data["postfault"] = env.capture_settled_snapshot()
            # The alert stage exactly as Phase A (DN-OD-2): the attribution check, then the alert.
            # It is recorded and never consumed: nothing agent-side follows.
            stage = RunStage.ALERT
            r._require_attribution(fault, data["prefault"], postfault.snapshot)
            data["alert"] = r.alerts.build_alert(verification)
            stage = RunStage.STABILIZATION
            data["stabilized"] = env.wait_stabilization_window()
            stage = RunStage.POSTACTION_SNAPSHOT
            data["postaction"] = env.capture_snapshot()
            stage = RunStage.EFFECTIVENESS
            if (
                isinstance(r.effectiveness, EffectivenessVerifier)
                and r.effectiveness.workload is not r.workload
            ):
                raise RuntimeError("the effectiveness verifier measures another workload")
            windows = data["recovery_windows"] = []
            data["effective"] = r.effectiveness.verify(
                steady_state, timeout_s=r.workload.settings.recovery_timeout_s, windows=windows
            )
            stage = RunStage.CLOCK_AFTER_MEASUREMENTS
            data["clock_after_measurements"] = env.read_clock()
        except BaseException as exc:
            if load_requested and not isinstance(exc, WorkloadGeneratorBusy):
                r._stop_load_after_failure(exc)
            self._handle_failure(data, stage, exc, start)
            raise  # _handle_failure always raises
        post, interrupt = r._cleanup()
        data["post_clean"] = post
        path = self._finalize_then_recover(data, None, start, post=post, interrupt=interrupt)
        if interrupt is not None:
            raise interrupt
        return path

    def _handle_failure(self, data: dict, stage: RunStage, exc: BaseException, start) -> None:
        """A failure after the pre-run check. Always raises. An interrupt or a stub leaves no
        record. A pre-agent failure is a discard record; the injected fault is left for the next
        run's pre-run reset (decision 0015). An observation-stage failure is cleaned up, recorded,
        then a dirty environment is rebuilt, in that order."""
        aborted = not isinstance(exc, Exception)
        if aborted or isinstance(exc, NotImplementedStage):
            raise exc
        discard = Discard(stage, _cause(exc, data, aborted), f"{type(exc).__name__}: {exc}")
        if discard.phase == "pre_agent":
            self._finalize(data, discard, start)
            raise exc
        post, interrupt = self.runner._cleanup()
        data["post_clean"] = post
        self._finalize_then_recover(data, discard, start, post=post, interrupt=interrupt)
        if interrupt is not None:
            raise interrupt
        raise exc

    def _finalize(self, data: dict, discard: Discard | None, start) -> Path:
        fields = {k: v for k, v in data.items() if k in DATA_FIELDS}
        wall = self.runner._monotonic() - start
        return self.writer.finalize(**fields, discard=discard, wall_seconds=wall)

    def _finalize_then_recover(
        self, data, discard, start, *, post=None, interrupt=None, recover=None
    ):
        """The record first, then recovery: a record failure never skips the rebuild, and a failed
        rebuild never hides the record failure (the runner's own order)."""
        record_error: Exception | None = None
        path = None
        try:
            path = self._finalize(data, discard, start)
        except Exception as exc:
            record_error = exc
        if interrupt is None:
            try:
                if recover is not None:
                    recover()
                elif post is not None:
                    self.runner._recover_if_dirty(post)
            except BaseException as recovery_exc:
                if record_error is not None:
                    recovery_exc.add_note(
                        f"the do-nothing record also failed: {type(record_error).__name__}:"
                        f" {record_error}"
                    )
                raise
        if record_error is not None:
            raise record_error
        return path


def do_nothing_runner(conditions: ProcessConditions, wiring: DoNothingWiring) -> DoNothingRunner:
    """The production runner of one do-nothing attempt: B3b-2a's `campaign_runner` (a fresh
    final-path runner over the once-bound conditions, `is_pilot_run = false`, its environment
    carrying the attempt's campaign quarantine seam, identity-checked), with the tripwire agent
    factory, wrapped by the do-nothing runner and its record writer."""
    if wiring.agent_factory is not no_agent:
        raise WiringError("a do-nothing attempt's agent factory is the tripwire")
    if wiring.do_nothing_dir is None:
        raise WiringError("a do-nothing attempt names where its record goes")
    runner = campaign_runner(conditions, wiring)
    return DoNothingRunner(runner, DoNothingRecordWriter(wiring.do_nothing_dir))


# --- the orchestration ---------------------------------------------------------------------------


class DoNothingCampaign(PhaseACampaign):
    """The do-nothing block over B1's committed fold (see the module docstring). Only the
    do-nothing specifics differ from the reviewed Phase-A orchestration it extends."""

    def __init__(self, *, runner_factory: Callable | None = None, **kwargs) -> None:
        super().__init__(
            runner_factory=runner_factory
            or (lambda wiring: do_nothing_runner(self.conditions, wiring)),
            **kwargs,
        )

    # --- operations (the exclusive campaign lock, N-8) ----------------------------------------

    @campaign_operation
    def run(self) -> DNRunReport:
        """Run do-nothing attempts in B1's order until a STOP, a rebuild the operator must run, the
        worker's quarantine, termination or the block's completion. Resuming is running it again."""
        return self._run_unlocked()

    @campaign_operation
    def step(self) -> DNRunReport:
        """At most one do-nothing attempt (or one admission refusal), after recovery and
        settlement."""
        exit_, report, nxt = self._step()
        return DNRunReport(exit_, () if report is None else (report,), nxt)

    def _run_unlocked(self) -> DNRunReport:
        """The run body; its caller holds the campaign lock (run(), or the dispatcher's)."""
        reports: list[DNAttemptReport] = []
        for _ in range(MAX_STEPS):
            exit_, report, nxt = self._step()
            if report is not None:
                reports.append(report)
            if exit_ is not DNExit.ATTEMPTED:
                return DNRunReport(exit_, tuple(reports), nxt)
        raise PhaseARefused("the run did not reach an exit condition within its step bound")

    # --- one step -------------------------------------------------------------------------------

    def _step(self) -> tuple[DNExit, DNAttemptReport | None, Next]:
        self.refusal_detail = None
        _raw, before, _trusted = self._load()
        if not before.phase_a_complete():
            raise PhaseARefused(
                "the do-nothing block runs only after Phase A is complete (DN-OD-3); nothing"
                " written"
            )
        raw = self._recover()
        raw, state, trusted = self._load(raw)
        nxt = state.next()
        if nxt.action is Action.CLOSED:
            return DNExit.CLOSED, None, nxt
        if rb.check_bindings(rb.read_bindings(self.campaign_dir), raw) is not None:
            return DNExit.REBUILD_IN_PROGRESS, None, nxt
        if state.terminated_by is not None:
            return DNExit.TERMINATED, None, nxt
        if nxt.action is Action.STOPPED:
            return DNExit.STOPPED, None, nxt
        if nxt.action is Action.REBUILD_REQUIRED:
            return DNExit.REBUILD_REQUIRED, None, nxt
        if nxt.action is Action.RECORD_STOP:
            raise PhaseARefused("a required STOP could not be retained")
        if nxt.action is Action.CLOSE:
            return DNExit.DO_NOTHING_COMPLETE, None, nxt
        if nxt.action is not Action.RESERVE or nxt.position.role is not Role.DO_NOTHING:
            raise PhaseARefused(f"unexpected next action {nxt.action} for the do-nothing block")
        if unrecorded_quarantines(self.campaign_dir, raw):  # A19.6: recovery first
            return DNExit.REBUILD_IN_PROGRESS, None, nxt
        detail = self._worker_quarantine(raw, state)  # before any reservation (Repair 2)
        if detail is not None:
            self.refusal_detail = detail
            return DNExit.WORKER_QUARANTINED, None, nxt
        return DNExit.ATTEMPTED, self._attempt(raw, state, trusted, nxt), nxt

    def _attempt(
        self, raw: bytes, state: CampaignState, trusted: frozenset, nxt: Next
    ) -> DNAttemptReport:
        position = nxt.position  # B1's own: the frozen do-nothing schedule's next position
        reservation_id, run_id = self._new_id(), self._new_id()
        try:
            raw = self._append(
                raw,
                EventKind.ATTEMPT_RESERVED,
                trusted,
                reservation_id=reservation_id,
                role=Role.DO_NOTHING.value,
                position=position.position,
                fault_id=position.fault_id,
                fault_seed=position.fault_seed,
                trial_index=None,
                attempt_number=nxt.attempt_number,
                run_id=run_id,
                campaign_commit=state.opened["campaign_commit"],
                model_id=state.opened["model_id"],
                cluster_instance=self._instance(),
            )
        except ManifestError as exc:
            raise PhaseARefused(f"the reservation is refused: {exc}") from None
        self._checkpoint("reserved")
        evidence = dict(self._evidence())
        evidence["provider"] = None  # no provider identity, capacity or budget (§9, A18.3)
        admission = admit(
            self.manifest_path,
            raw,
            reservation_id,
            campaign_dir=self.campaign_dir,
            evidence=evidence,
            capacity_proofs=(),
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
        if not admission.decision.accepted:  # the refusal and its condition-6 STOP: one publication
            return DNAttemptReport(**report, admitted=False, status=None, quarantine=None)
        self._checkpoint("admitted")
        state = reconstruct(parse_manifest(raw), qualification_run_ids=trusted)
        r = state.reservations[reservation_id]
        runner, live = self._dn_runner(state, r)  # built and checked before the start
        raw = self._append(raw, EventKind.ATTEMPT_STARTED, trusted, reservation_id=reservation_id)
        self._checkpoint("started")
        live.quarantine_failed = self._dn_run(runner, r)
        self._checkpoint("executed")
        raw = self._finish(reservation_id, live=live, recovered=False)
        _raw, state, _ = self._load(raw)
        r = state.reservations[reservation_id]
        return DNAttemptReport(
            **report,
            admitted=True,
            status=r.outcome["status"],
            quarantine=self._quarantine_result(raw, reservation_id),
        )

    def _dn_runner(self, state: CampaignState, r: Reservation) -> tuple[DoNothingRunner, _Live]:
        adir = self._attempt_dir(r.reservation_id)
        quarantine = QuarantineAttempt(
            self.verifier, reservation_id=r.reservation_id, state=state, physical=self._physical
        )
        wiring = DoNothingWiring(
            run_id=r.run_id,
            records_dir=adir / NO_V4_RECORD,
            audit_root=adir / AUDIT_SUBDIR,
            agent_factory=no_agent,
            quarantine=quarantine,
            do_nothing_dir=self.campaign_dir / dr.RECORDS_DIR,
        )
        runner = self.lifecycle.runner_for(wiring)
        if not isinstance(runner, DoNothingRunner):
            raise WiringError("a do-nothing attempt runs through the do-nothing runner")
        if Path(runner.writer.records_dir) != wiring.do_nothing_dir:
            raise WiringError("the do-nothing record would not go to the campaign's do-nothing/")
        # ENV-N1 and N-4(a), as Phase A: the seam's environment is the runner's, and the runner's
        # quarantine rebuild goes through this attempt's campaign seam.
        if not quarantine.bound_to(runner.environment):
            raise WiringError("the campaign quarantine seam is not the runner's environment")
        if getattr(runner.environment, "_rebuild", None) != quarantine.rebuild:
            raise WiringError("the runner's quarantine does not go through the campaign seam")
        return runner, _Live(quarantine)

    def _dn_run(self, runner: DoNothingRunner, r: Reservation) -> bool:
        """Run the attempt; True when its quarantine failed (the halted worker). Every other outcome
        is judged from durable evidence only, never from the error."""
        fault_id, fault_seed, _trial = r.unit
        try:
            runner.run(fault_id, fault_seed, run_id=r.run_id)
        except QuarantineFailed:
            return True
        except Exception:
            return False
        return False

    def _outcome_fields(self, r: Reservation, *, recovered: bool) -> dict:
        """A do-nothing outcome from durable evidence only: a strictly valid do-nothing record at
        the reserved path, of the reserved run and pair, on the final path, supplies it (completed,
        or discarded with the record's own phase and cause); otherwise a no-record attempt with
        reason `unknown` and no agent stage. A Phase-A reservation keeps Phase A's rule."""
        if r.role is not Role.DO_NOTHING:
            return super()._outcome_fields(r, recovered=recovered)
        try:
            raw, record = dr.read_do_nothing_record(self.campaign_dir, r.run_id)
        except (OSError, dr.DoNothingRecordError):
            raw, record = None, None
        if record is not None and (
            (record.unit.fault_id, record.unit.fault_seed) != tuple(r.unit[:2])
            or record.provenance.is_pilot_run is not False
        ):
            raw, record = None, None
        if record is None:
            return {
                "status": OutcomeStatus.NO_RECORD.value,
                "record_path": None,
                "record_sha256": None,
                "discard": None,
                "no_record": {"reason": NoRecordReason.UNKNOWN.value, "agent_stage_entered": False},
                "reset_verified": None,
                "recovered": recovered,
            }
        fields = {
            "record_path": dr.record_relpath(r.run_id),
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


# --- `safeops campaign run`: the dispatch under one campaign lock (DN-OD-3, N-8) ----------------


class Branch(StrEnum):
    PHASE_A = "phase_a"
    DO_NOTHING = "do_nothing"


# PhaseACampaign's own run body, undecorated: the dispatcher already holds the one campaign lock,
# and no lock is re-entrant (oplock.py), so the reviewed body runs unchanged under it.
PHASE_A_RUN_BODY = PhaseACampaign.run.__wrapped__


@dataclass(frozen=True)
class CampaignRun:
    branch: Branch
    service: PhaseACampaign
    report: object  # phase_a.RunReport for Phase A, DNRunReport for the do-nothing block


class _Dispatch:
    def __init__(self, phase_a: PhaseACampaign, do_nothing: Callable[[], DoNothingCampaign]):
        self.phase_a = phase_a
        self.do_nothing = do_nothing
        self.campaign_dir = phase_a.campaign_dir

    @campaign_operation
    def run(self) -> CampaignRun:
        _raw, state, _trusted = self.phase_a._load()  # the authoritative read, under the lock
        if not state.phase_a_complete():
            return CampaignRun(Branch.PHASE_A, self.phase_a, PHASE_A_RUN_BODY(self.phase_a))
        svc = self.do_nothing()
        if Path(svc.campaign_dir) != Path(self.campaign_dir):
            raise WiringError("the do-nothing service names another campaign directory")
        return CampaignRun(Branch.DO_NOTHING, svc, svc._run_unlocked())


def run_campaign(prod) -> CampaignRun:
    """`safeops campaign run`: Phase A until it is complete; afterwards, the do-nothing block. One
    campaign lock is held from the authoritative reconstruction through the last write."""
    return _Dispatch(prod.phase_a(), lambda: prod.do_nothing()).run()
