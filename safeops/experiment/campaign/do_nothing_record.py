"""The do-nothing record family (docs/decisions/0048 §3; owner ruling DN-OD-2; decision 0047 §5, A6;
decision 0018 item 2). M14B-4a-2.

**A separate family.** `format: "safeops-m14-do-nothing-record"`, `format_version: 1`, outside the
Phase-A `SCHEMA_VERSIONS` family: it has no `schema_version`, so the V1-V4 run-record grammar never
reads it, and this validator never reads a V1-V4 record. Nothing Gate v1 depends on is changed: the
V4 component models (provenance, steady state, fault, fault verification, alert, windows, clock
readings) are reused read-only for their own rules.

**Stored write-once at `<campaign_dir>/do-nothing/<run_id>.json`**
(`data/campaign/m14/do-nothing/`), never under `runs/`. This module is the evidence core's part
(schema, validator, reader; no cluster, runner or writer import); the writer that installs a record
is the execution layer's (execution/do_nothing.py `DoNothingRecordWriter`).

**The strict validator** (`validate_do_nothing_json`) checks the shape (exactly the declared fields,
strict types, no NaN, no duplicate keys) and then every derived value against the evidence stored
beside it (`record_problems`, CLAUDE.md's evidence-consistency invariant): `effective` and
`time_to_recovery_s` against the recovery windows; `discarded` and the discard reason against the
execution stage (the stage table); the reset claims against the clean-state evidence; the fault,
verification, window and alert relations V4 states; the clock readings; no provider call."""

from __future__ import annotations

import json
import math
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, Field, ValidationError, field_validator, model_validator

from safeops.domain import MAX_DISCARD_ERROR, NonNegInt, Sha256
from safeops.domain import StrictModel as _Strict
from safeops.enums import RunStage
from safeops.experiment.campaign.durable import DurableEvidenceError, read_regular
from safeops.experiment.schema import (
    CAUSE_STAGE,
    AlertV4,
    ClockChange,
    ClockReading,
    DiscardCauseV4,
    FaultV4,
    FaultVerificationV4,
    ProvenanceV4,
    RecoveryWindowRecord,
    Settledness,
    SteadyState,
    WorkloadWindow,
    backends_problems,
    stage_phase,
)
from safeops.experiment.schema import _clock_problems as _v2_clock_problems
from safeops.experiment.unit import MAX_FAULT_SEED, InvalidRunUnit, validate_fault_id

FORMAT = "safeops-m14-do-nothing-record"
FORMAT_VERSION = 1
ROLE = "do_nothing"
RECORDS_DIR = "do-nothing"  # under the campaign directory: never runs/
REJECTED_DIR = "rejected"
MAX_PROBLEMS = 20
MAX_PROBLEM_CHARS = 500
MAX_RECORD_BYTES = 1 << 26

_S = RunStage
# The stages a do-nothing run traverses, in order (0048 §3.2 item 3): the runner's own up to the
# alert, then the observation stages. Never runtime_context or an agent-side stage.
DN_STAGES: tuple[RunStage, ...] = (
    _S.PRE_RUN_CLEAN_STATE,
    _S.CLOCK_BEFORE_LOAD,
    _S.START_WORKLOAD,
    _S.STEADY_STATE,
    _S.STEADY_STATE_BASELINE,
    _S.PREFAULT_SNAPSHOT,
    _S.INJECT,
    _S.VERIFY_FAULT_PRESENT,
    _S.FAULT_PRESENT,
    _S.POSTFAULT_SNAPSHOT,
    _S.ALERT,
    _S.STABILIZATION,
    _S.POSTACTION_SNAPSHOT,
    _S.EFFECTIVENESS,
    _S.CLOCK_AFTER_MEASUREMENTS,
)
# What each stage writes. A discard at stage S means S raised: nothing from S or later is present,
# everything from before it is. `time_to_recovery_s` follows `effective`, and the held window
# follows the verification (a silent non-injection has a verification and no window): checked on
# their own.
STAGE_PRODUCES: dict[RunStage, tuple[str, ...]] = {
    _S.PRE_RUN_CLEAN_STATE: (),
    _S.CLOCK_BEFORE_LOAD: ("clock_before_load",),
    _S.START_WORKLOAD: (),
    _S.STEADY_STATE: ("steady_state",),
    _S.STEADY_STATE_BASELINE: (),
    _S.PREFAULT_SNAPSHOT: ("prefault_snapshot_hash",),
    _S.INJECT: ("fault",),
    _S.VERIFY_FAULT_PRESENT: ("fault_verified", "fault_verification"),
    _S.FAULT_PRESENT: (),
    _S.POSTFAULT_SNAPSHOT: ("postfault_snapshot_hash", "postfault_settledness"),
    _S.ALERT: ("alert",),
    _S.STABILIZATION: ("stabilization_timed_out",),
    _S.POSTACTION_SNAPSHOT: ("post_observation_snapshot_hash",),
    # `effective` is not a stage product here: a completed record has its verdict and a discarded
    # one never does (V4: a discarded run has no outcome), checked in _effective_problems.
    _S.EFFECTIVENESS: ("recovery_windows",),
    _S.CLOCK_AFTER_MEASUREMENTS: ("clock_after_measurements", "clock_change"),
}
# A verifier that raised keeps the windows it measured (decision 0028 §3), or has none.
PARTIAL_AT_OWN_STAGE: dict[RunStage, tuple[str, ...]] = {_S.EFFECTIVENESS: ("recovery_windows",)}
# The causes each stage can record (0048 §4): its own specific cause (CAUSE_STAGE) and, after the
# pre-run check, infrastructure_failure. provider_failure, operator_abort and not_implemented never.
_AGENT_ONLY_CAUSES = frozenset({"provider_failure", "operator_abort", "not_implemented"})
STAGE_CAUSES: dict[RunStage, frozenset[str]] = {
    stage: (
        frozenset({"pre_run_dirty"})
        if stage is _S.PRE_RUN_CLEAN_STATE
        else frozenset(
            {"infrastructure_failure"}
            | {c for c, s in CAUSE_STAGE.items() if s is stage and c not in _AGENT_ONLY_CAUSES}
        )
    )
    for stage in DN_STAGES
}


class DoNothingRecordError(ValueError):
    """A do-nothing record that doesn't match its family's strict schema."""


Problem = Annotated[str, Field(max_length=MAX_PROBLEM_CHARS)]


class CleanStateEvidence(_Strict):
    """One reset-and-verify result: whether it was clean, how many problems, and the first few."""

    clean: bool
    problem_count: NonNegInt
    problems: Annotated[list[Problem], Field(max_length=MAX_PROBLEMS)]

    @model_validator(mode="after")
    def _consistent(self) -> CleanStateEvidence:
        p = []
        if self.clean != (self.problem_count == 0):
            p.append(f"clean is {self.clean} with problem_count {self.problem_count}")
        if len(self.problems) != min(self.problem_count, MAX_PROBLEMS):
            p.append(f"{len(self.problems)} problems kept for problem_count {self.problem_count}")
        if p:
            raise ValueError("clean-state evidence: " + "; ".join(p))
        return self


class DoNothingUnit(_Strict):
    """A frozen do-nothing pair: no trial_index (0047 §5)."""

    fault_id: str
    fault_seed: Annotated[int, Field(ge=0, le=MAX_FAULT_SEED)]

    @field_validator("fault_id")
    @classmethod
    def _fault_id(cls, value: str) -> str:
        try:
            return validate_fault_id(value)
        except InvalidRunUnit as exc:
            raise ValueError(str(exc)) from None


class DoNothingDiscard(_Strict):
    stage: RunStage
    phase: Literal["pre_agent", "post_agent"]
    cause: DiscardCauseV4
    error: Annotated[str, Field(max_length=MAX_DISCARD_ERROR)]


class DoNothingRecord(_Strict):
    format: Literal["safeops-m14-do-nothing-record"]
    format_version: Literal[1]
    run_id: str
    role: Literal["do_nothing"]
    unit: DoNothingUnit
    started_at: AwareDatetime
    finalized_at: AwareDatetime
    provenance: ProvenanceV4
    clean_state_verified: bool
    pre_run_clean_state: CleanStateEvidence
    clock_before_load: ClockReading | None
    steady_state: SteadyState | None
    prefault_snapshot_hash: Sha256 | None
    fault: FaultV4 | None
    fault_verified: bool | None
    fault_verification: FaultVerificationV4 | None
    fault_verification_window: WorkloadWindow | None
    postfault_snapshot_hash: Sha256 | None
    postfault_settledness: Settledness | None
    alert: AlertV4 | None
    stabilization_timed_out: bool | None
    post_observation_snapshot_hash: Sha256 | None
    recovery_windows: list[RecoveryWindowRecord] | None
    effective: bool | None
    time_to_recovery_s: Annotated[float, Field(ge=0.0)] | None
    clock_after_measurements: ClockReading | None
    clock_change: ClockChange | None
    model_calls: Annotated[list[Any], Field(max_length=0)]  # zero provider calls, structurally
    wall_seconds: Annotated[float, Field(ge=0.0)]
    post_run_clean_state: CleanStateEvidence | None
    reset_verified: bool | None
    discarded: bool
    discard_reason: DoNothingDiscard | None


FIELDS: tuple[str, ...] = tuple(DoNothingRecord.model_fields)


# --- the evidence-consistency invariants --------------------------------------------------------


def _passed_baseline(ss: SteadyState | None) -> bool:
    """The stored steady state is one the effectiveness verifier starts from (decision 0024 §1),
    from the stored counts only (V3's rule)."""
    return (
        ss is not None
        and ss.state == "complete"
        and ss.scheduled == ss.size
        and ss.succeeded is not None
        and ss.succeeded >= ss.min_successes
    )


def _identity_problems(r: DoNothingRecord) -> list[str]:
    p = []
    try:
        canonical = str(uuid.UUID(r.run_id, version=4))
    except (ValueError, AttributeError, TypeError):
        canonical = None
    if r.run_id != canonical:
        p.append("run_id is not a canonical lowercase version-4 UUID")
    # No ordering rule for started_at / finalized_at: a run that crossed a wall-clock step is kept
    # and flagged later, never rejected (decision 0017 §6), exactly as the V1-V4 family.
    if r.provenance.is_pilot_run is not False:
        p.append("a do-nothing record carries is_pilot_run = false (0047 A6)")
    return p


def _stage_problems(r: DoNothingRecord) -> list[str]:
    """Invariant 3: discarded / discard reason against the execution stage."""
    p = []
    d = r.discard_reason
    if r.discarded != (d is not None):
        p.append("discarded is true exactly when discard_reason is set")
    if d is not None:
        if d.stage not in DN_STAGES:
            p.append(f"stage {d.stage.value} is not one the do-nothing run traverses")
            return p
        if d.phase != stage_phase(d.stage):
            p.append(f"phase {d.phase} is not stage {d.stage.value}'s phase")
        if d.cause not in STAGE_CAUSES[d.stage]:
            p.append(f"cause {d.cause} can't come from stage {d.stage.value}")
    stop = d.stage if d is not None else None
    reached = True
    for stage in DN_STAGES:
        if stage is stop:
            reached = False
        partial = PARTIAL_AT_OWN_STAGE.get(stage, ()) if stage is stop else ()
        for name in STAGE_PRODUCES[stage]:
            present = getattr(r, name) is not None
            if reached and not present:
                p.append(f"{name} is missing although stage {stage.value} completed")
            elif not reached and present and name not in partial:
                p.append(f"{name} is present although stage {stage.value} never completed")
    return p


def _effective_problems(r: DoNothingRecord) -> list[str]:
    """Invariant 2: effective and time_to_recovery_s against the recovery windows (0024 §6;
    0028 §3, §7), judged by the run's own stored baseline."""
    p = []
    rw, ss = r.recovery_windows, r.steady_state
    baseline = _passed_baseline(ss)
    if rw is not None and not baseline:
        p.append("recovery windows exist, but the stored steady state is not a passed baseline")
    for i, (a, b) in enumerate(zip(rw or [], (rw or [])[1:], strict=False)):
        if b.closed_at_s < a.closed_at_s:
            p.append(f"recovery_windows[{i + 1}] closed before recovery_windows[{i}]")
    if rw and baseline:
        for i, x in enumerate(rw):
            if x.size != ss.size:
                p.append(f"recovery_windows[{i}].size {x.size} != steady_state.size {ss.size}")
        for i, x in enumerate(rw[:-1]):
            if x.state != "complete":
                p.append(f"recovery_windows[{i}] wasn't measured, yet measurement continued")
            elif x.succeeded >= ss.min_successes:
                p.append(f"recovery_windows[{i}] recovered, yet measurement continued")
    if rw and rw[-1].closed_at_s > r.wall_seconds:  # V3: verification is inside the run
        p.append("a recovery window closes after wall_seconds, but verification is inside the run")
    if r.discarded and (r.effective is not None or r.time_to_recovery_s is not None):
        p.append("a discarded record has no effective verdict (unmeasured)")  # V4's discard rule
    if not r.discarded:
        if r.effective is None:
            p.append("a completed record has its effective verdict")
        if ss is not None and not baseline:
            p.append("a completed record must have passed its steady-state baseline")
    if r.effective is None:
        if r.time_to_recovery_s is not None:
            p.append("time_to_recovery_s without an effective verdict")
        return p
    if r.effective != (r.time_to_recovery_s is not None):
        p.append("effective must be true exactly when time_to_recovery_s is set (0024 §6)")
    if not rw:
        p.append("a measured effective verdict needs its recovery windows (0028 §7)")
        return p
    last = rw[-1]
    if baseline:
        if last.state != "complete":
            p.append("a measured effective verdict's last recovery window wasn't measured")
        elif r.effective and last.succeeded < ss.min_successes:
            p.append("effective is true, but no stored recovery window reaches min_successes")
        elif not r.effective and last.succeeded >= ss.min_successes:
            p.append("effective is false, but a stored recovery window reaches min_successes")
    if r.effective and r.time_to_recovery_s != last.closed_at_s:
        p.append("time_to_recovery_s is not the recovering window's closed_at_s")
    return p


def _reset_problems(r: DoNothingRecord) -> list[str]:
    """Invariant 4: the reset claims against the clean-state evidence."""
    p = []
    d = r.discard_reason
    if r.clean_state_verified != r.pre_run_clean_state.clean:
        p.append("clean_state_verified disagrees with pre_run_clean_state")
    pre_run_dirty = d is not None and d.stage is _S.PRE_RUN_CLEAN_STATE
    if pre_run_dirty and r.clean_state_verified:
        p.append("a pre_run_dirty discard follows a pre-run check that was not clean")
    if not pre_run_dirty and not r.clean_state_verified:
        p.append("only a pre_run_dirty discard follows a pre-run check that was not clean")
    cleaned = d is None or d.phase == "post_agent"
    post = r.post_run_clean_state
    if cleaned:
        if post is None or r.reset_verified is None:
            p.append("a completed record or post-agent discard ran the post-run reset")
        elif r.reset_verified != post.clean:
            p.append("reset_verified disagrees with post_run_clean_state")
    elif post is not None or r.reset_verified is not None:
        p.append("a pre-agent discard runs no post-run reset")
    return p


def _fault_problems(r: DoNothingRecord) -> list[str]:
    """Invariant 5: the fault, verification, held window and alert, as V4 relates them."""
    p = []
    pv, f, v, w, ss = (
        r.provenance,
        r.fault,
        r.fault_verification,
        r.fault_verification_window,
        r.steady_state,
    )
    if f is not None and (pv.fault_backends is None or pv.fault_definition_hash is None):
        p.append("a fault was injected but fault_backends or fault_definition_hash is missing")
    if f is not None and pv.fault_backends is not None and pv.fault_backends != f.backends:
        p.append("provenance.fault_backends differs from fault.backends")
    if pv.fault_backends is not None:
        p.extend(f"provenance.fault_backends: {x}" for x in backends_problems(pv.fault_backends))
    if (r.fault_verified is None) != (v is None):
        p.append("fault_verified and fault_verification must be present together")
    if v is not None and r.fault_verified != v.present:
        p.append("fault_verified disagrees with fault_verification.present")
    if (w is not None) != (v is not None and v.present):
        p.append("fault_verification_window is present exactly when the fault held")
    if v is not None and w is not None:
        held = [o for o in v.observations if o.held]
        if len(held) != 1 or held[0].window_id != w.window_id:
            p.append("fault_verification_window is not the held observation's window")
        else:
            o = held[0]
            if w.state != "complete" or w.scheduled != w.size or w.size != o.attempts:
                p.append("fault_verification_window is not the held observation's measurement")
            if w.succeeded != o.succeeded:
                p.append("fault_verification_window.succeeded is not the held observation's")
    if v is not None and ss is not None:
        for o in v.observations:
            if o.attempts != ss.size:
                p.append(f"observation {o.window_id}: attempts {o.attempts} != steady_state.size")
    if r.alert is not None and (v is None or not v.present):
        p.append("an alert exists although the symptom was not verified to hold")
    d = r.discard_reason
    if d is not None and d.cause == "silent_non_injection" and (v is None or v.present):
        p.append("silent_non_injection needs a fault_verification that did not hold")
    if d is None and v is not None and not v.present:
        p.append("a completed record cannot follow silent non-injection")
    # V4 _evidence_problems item 4: the alert traces exactly to the verified symptom and the
    # first held window.
    a = r.alert
    if a is not None and v is not None:
        sym = v.symptom
        if (a.alert_name, a.target_service, a.symptom) != (
            sym.alert_name,
            sym.target_service,
            sym.expression,
        ):
            p.append("the alert's name, target or symptom differs from the verified symptom")
        first = next((o for o in v.observations if o.held), None)
        if first is not None and a.fired_at != first.observed_at:
            p.append("alert.fired_at is not the first held observation's observed_at")
    # V4 _evidence_problems item 5: a settled post-fault state reports no last changes.
    sd = r.postfault_settledness
    if sd is not None and sd.settled and sd.last_changes:
        p.append("a settled post-fault state can't report last changes")
    if d is not None and d.cause == "attribution_unverified" and (v is None or not v.present):
        p.append("attribution_unverified needs a fault verification that held")
    return p


def _clock_problems(r: DoNothingRecord) -> list[str]:
    """Invariant 6: each reading's offset and the change are exactly what the stored timestamps
    give: the V2 rule itself (schema._clock_problems reads only the two readings and the change,
    which this record carries under the same names)."""
    return _v2_clock_problems(r)


def record_problems(r: DoNothingRecord) -> list[str]:
    """Every cross-field rule of the family (0048 §3.2), against the evidence stored beside it."""
    return [
        *_identity_problems(r),
        *_stage_problems(r),
        *_effective_problems(r),
        *_reset_problems(r),
        *_fault_problems(r),
        *_clock_problems(r),
    ]


def _reject_constant(name: str):
    raise ValueError(f"non-standard JSON constant {name}")


def _no_duplicates(pairs: list) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _finite(value) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite(v) for v in value.values())
    if isinstance(value, list):
        return all(_finite(v) for v in value)
    return True


def validate_do_nothing_json(text: str) -> DoNothingRecord:
    """Parse and validate one do-nothing record strictly; any problem is DoNothingRecordError."""
    try:
        raw = json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as exc:
        raise DoNothingRecordError(f"not standard JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise DoNothingRecordError("a do-nothing record is a JSON object")
    if not _finite(raw):
        raise DoNothingRecordError("not standard JSON: a non-finite number")
    if (raw.get("format"), raw.get("format_version")) != (FORMAT, FORMAT_VERSION):
        raise DoNothingRecordError(f"not a {FORMAT} version {FORMAT_VERSION} record")
    try:
        record = DoNothingRecord.model_validate_json(text)
    except ValidationError as exc:
        raise DoNothingRecordError(str(exc)) from None
    problems = record_problems(record)
    if problems:
        raise DoNothingRecordError("; ".join(problems))
    return record


def record_relpath(run_id: str) -> str:
    """The manifest's `attempt_outcome.record_path` for a do-nothing record."""
    return f"{RECORDS_DIR}/{run_id}.json"


def read_do_nothing_record(campaign_dir: Path, run_id: str) -> tuple[bytes, DoNothingRecord]:
    """The stored record of `run_id`: a regular file (never through a symlink), strictly valid, of
    exactly that run. Raises OSError (absent) or DoNothingRecordError."""
    path = Path(campaign_dir) / RECORDS_DIR / f"{run_id}.json"
    try:
        raw = read_regular(path, limit=MAX_RECORD_BYTES)
    except DurableEvidenceError as exc:
        raise DoNothingRecordError(str(exc)) from None
    try:
        record = validate_do_nothing_json(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise DoNothingRecordError(f"{path.name} is not UTF-8") from None
    if record.run_id != run_id:
        raise DoNothingRecordError(f"{path.name} holds run {record.run_id}")
    return raw, record
