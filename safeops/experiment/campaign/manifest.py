"""The append-only campaign manifest (decision 0047 §7.1; amendment A3, A4; clarification A15).

The manifest is a log of evidence events, one canonical JSON object per line (JSONL). There is no
hidden mutable database: campaign state is a pure function of the frozen schedule and these
events (state.py). Every event names what happened; nothing here causes a side effect.

**Canonical lines.** Each line is `json.dumps(event, sort_keys=True, separators=(",", ":"),
ensure_ascii=True, allow_nan=False)` plus `\\n`. Loading re-serializes every parsed line and
refuses any byte difference, so a hand-edited, reformatted, truncated or torn manifest never
loads. Every event carries `format`, `format_version`, `seq` (0, 1, 2, ... in file order),
`kind` and `at`, plus exactly its kind's fields.

**Event identity.** An event's `seq` is its stable identity: assigned in file order, never
reused, and immutable because old bytes can never change. A STOP is a `campaign_stopped` event,
and its `seq` is the STOP's identity; an `owner_review` names the one STOP it resolves by that
`seq` (`stop_seq`, A15.2, A15.5). No second identity scheme exists.

**Bounded values.** Every value a state transition reads is a closed enumeration or a checked
integer, identifier or digest. The only free text is a STOP's `detail` and an owner review's
`note`: inert audit metadata that no transition ever reads (A15.2).

**The freeze anchor** (0047 A18.2, A18.7). A final-campaign manifest's `campaign_opened` also
carries `freeze_sha256`: the SHA-256 of the authoritative `freeze.json`'s actual bytes, computed
by the M14B-2 control plane (freeze.py) when it opens the campaign. Its presence is what makes a
manifest a final-campaign manifest; a historical manifest without it keeps exactly its earlier
meaning, and the field is never fabricated into one. It anchors the freeze file only; it is not a
hash chain over the manifest (A18.8).

**Publication.** An append republishes the whole file atomically (temporary file, fsync,
`os.replace`, then a directory fsync). It is refused unless the file on disk is byte for byte
the manifest the caller extended, the new bytes start with the old bytes, and the extended log
still reconstructs. Old events can therefore never be edited, removed or reordered. A failed
directory fsync after the rename is reported as `ManifestDurabilityUncertain`: the new log may
or may not be durable, and nothing further may be appended until it is reloaded.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import get_args

from safeops.experiment.campaign.schedule import Role
from safeops.experiment.schema import CAUSE_STAGE, DiscardCauseV4, stage_phase
from safeops.experiment.unit import InvalidRunUnit, validate_fault_id

MANIFEST_FORMAT = "safeops-m14-campaign-manifest"
MANIFEST_VERSION = 1
MAX_ATTEMPTS = 3  # 0047 §6.3
MAX_DETAIL = 500

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_IDENT = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?")
_MODEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:-]{0,126}[A-Za-z0-9])?")
_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_COST = re.compile(r"(?:0|[1-9]\d{0,5})(?:\.\d{1,12})?")


class ManifestError(ValueError):
    """A manifest (or a proposed event) that isn't a valid, consistent campaign log."""


class ManifestDurabilityUncertain(ManifestError):
    """The new manifest replaced the old one, but its directory could not be synced."""


class EventKind(StrEnum):
    CAMPAIGN_OPENED = "campaign_opened"
    ATTEMPT_RESERVED = "attempt_reserved"
    ADMISSION_ACCEPTED = "admission_accepted"
    ADMISSION_REFUSED = "admission_refused"
    RESERVATION_ABANDONED = "reservation_abandoned"
    ATTEMPT_STARTED = "attempt_started"
    ATTEMPT_OUTCOME = "attempt_outcome"
    ATTEMPT_ACCOUNTED = "attempt_accounted"
    CLUSTER_REBUILT = "cluster_rebuilt"
    CAMPAIGN_STOPPED = "campaign_stopped"
    OWNER_REVIEW = "owner_review"
    CAMPAIGN_CLOSED = "campaign_closed"


class OutcomeStatus(StrEnum):
    COMPLETED = "completed"  # a completed experimental record: canonical if first (§6.1)
    DISCARDED = "discarded"  # a record whose discarded is true
    NO_RECORD = "no_record"  # the attempt ended without a record


class NoRecordReason(StrEnum):
    """Why a started attempt has no record. The first two are 0031 §8.4's R1 class (0047 §6.2):
    legitimate pre-agent no-record failures, which exist only before the agent stage. Every other
    reason stops for owner review, before or after the agent stage."""

    PROVENANCE_CAPTURE_FAILURE = "provenance_capture_failure"
    PREFLIGHT_FAILURE = "preflight_failure"
    OPERATOR_ABORT = "operator_abort"
    STUB_ABORT = "stub_abort"
    WRITER_FAILURE = "writer_failure"
    UNKNOWN = "unknown"


R1_NO_RECORD_REASONS = frozenset(
    {NoRecordReason.PROVENANCE_CAPTURE_FAILURE, NoRecordReason.PREFLIGHT_FAILURE}
)
# The reasons a post-agent no-record attempt (A15.1) can carry: never an R1 reason, which by
# definition arises before the agent stage (0047 §6.2; 0031 §8.4).
POST_AGENT_NO_RECORD_REASONS = frozenset(NoRecordReason) - R1_NO_RECORD_REASONS


class Accounting(StrEnum):
    RECONCILED = "reconciled"
    UNRECONCILED = "unreconciled"
    UNRESOLVED = "unresolved"


class RebuildResult(StrEnum):
    VERIFIED = "verified"
    FAILED = "failed"


class StopReason(StrEnum):
    """0047 §6.5's stop conditions (numbered), the inherited immediate stops, and their
    do-nothing counterparts (§6.7, Reading R4). Campaign-only; never in safeops.enums."""

    ATTEMPTS_EXHAUSTED = "attempts_exhausted"  # 1
    SAME_CAUSE_REPEATED = "same_cause_repeated"  # 2
    DISCARD_THRESHOLD = "discard_threshold"  # 3
    SECOND_REBUILD = "second_rebuild"  # 4
    ADMISSION_OR_BUDGET = "admission_or_budget"  # 5 (signalled by the control plane)
    FREEZE_OR_PROVENANCE_MISMATCH = "freeze_or_provenance_mismatch"  # 6 (signalled)
    POST_AGENT_UNRETRYABLE = "post_agent_unretryable"  # 7 (Reading R1; amendment A4)
    NO_RECORD_OWNER_REVIEW = "no_record_owner_review"  # a non-R1 pre-agent no-record attempt
    STUB_ABORT = "stub_abort"  # inherited immediate stop
    QUARANTINE_REBUILD_FAILED = "quarantine_rebuild_failed"  # inherited immediate stop
    DO_NOTHING_ATTEMPTS_EXHAUSTED = "do_nothing_attempts_exhausted"  # 1, do-nothing
    DO_NOTHING_SAME_CAUSE_REPEATED = "do_nothing_same_cause_repeated"  # 2, do-nothing


STOP_REASON_ORDER = tuple(StopReason)  # a STOP's reasons are listed in this order

# Stops that only the control plane can know; every other reason must already be derivable
# from the log when a campaign_stopped event names it.
SIGNALLED_STOPS = frozenset(
    {StopReason.ADMISSION_OR_BUDGET, StopReason.FREEZE_OR_PROVENANCE_MISMATCH}
)

# A18.2: the optional campaign_opened field that anchors a final-campaign manifest to its freeze.
FREEZE_ANCHOR_FIELD = "freeze_sha256"


class RefusalCode(StrEnum):
    """The M14B-2-aware `admission_refused.check` codes (0047 A18.3, A18.6, A18.7). In a manifest
    anchored to a freeze, every admission refusal carries one of these, and each one requires its
    STOP: condition 5 (§12's budget and capacity gate), condition 6 (a §9 non-budget admission or
    provenance check), or both from one refusal. A manifest without the anchor gives a `check`
    no STOP meaning, as before A18."""

    CONDITION_5 = "c5-admission-or-budget"
    CONDITION_6 = "c6-freeze-or-provenance"
    CONDITIONS_5_AND_6 = "c5-c6-both"


REFUSAL_STOP_REASONS: dict[RefusalCode, tuple[StopReason, ...]] = {
    RefusalCode.CONDITION_5: (StopReason.ADMISSION_OR_BUDGET,),
    RefusalCode.CONDITION_6: (StopReason.FREEZE_OR_PROVENANCE_MISMATCH,),
    RefusalCode.CONDITIONS_5_AND_6: (
        StopReason.ADMISSION_OR_BUDGET,
        StopReason.FREEZE_OR_PROVENANCE_MISMATCH,
    ),
}

# A15.11: the reasons that leave one specific scheduled unit without a canonical record and
# awaiting the owner's unit disposition. Every other reason is campaign-global.
UNIT_STOP_REASONS = frozenset(
    {
        StopReason.ATTEMPTS_EXHAUSTED,
        StopReason.POST_AGENT_UNRETRYABLE,
        StopReason.NO_RECORD_OWNER_REVIEW,
        StopReason.STUB_ABORT,
        StopReason.DO_NOTHING_ATTEMPTS_EXHAUSTED,
    }
)


class ReviewDisposition(StrEnum):
    """A15.2: an owner review's bounded disposition."""

    RESUME = "resume"
    TERMINATE = "terminate"


class UnitDisposition(StrEnum):
    """A15.11: what happens to the unit a unit-specific STOP leaves without a canonical record."""

    LEAVE_MISSING = "leave_missing"
    REATTEMPT_SAME_UNIT = "reattempt_same_unit"


class CloseBasis(StrEnum):
    """A15.7: the only two ways a campaign closes."""

    NORMAL_COMPLETION = "normal_completion"
    OWNER_TERMINATION = "owner_termination"


PHASE_A_DISCARD_CAUSES = frozenset(get_args(DiscardCauseV4))
DISCARD_PHASES = frozenset({"pre_agent", "post_agent"})

# Each Phase-A record discard cause's admissible phases, derived from the record taxonomy
# (safeops/experiment/schema.py), never restated by hand where the schema states it:
# - a cause the validator ties to one stage (CAUSE_STAGE) has that stage's phase (stage_phase);
# - operator_abort and not_implemented are recorded only post-agent, under R2 (the validator's
#   own rule; 0031 §8.3);
# - infrastructure_failure has no fixed stage, so either phase (0031 §8.3).
_R2_POST_AGENT_ONLY = frozenset({"operator_abort", "not_implemented"})
PHASE_A_DISCARD_PHASES: dict[str, frozenset[str]] = {
    **{cause: frozenset({stage_phase(stage)}) for cause, stage in CAUSE_STAGE.items()},
    **dict.fromkeys(_R2_POST_AGENT_ONLY, frozenset({"post_agent"})),
    "infrastructure_failure": DISCARD_PHASES,
}
if set(PHASE_A_DISCARD_PHASES) != PHASE_A_DISCARD_CAUSES:  # never guess an unclassified cause
    raise RuntimeError("a record discard cause has no classified phase")
PHASE_A_DISCARD_PAIRS = frozenset(
    (phase, cause) for cause, phases in PHASE_A_DISCARD_PHASES.items() for phase in phases
)


def phase_a_discard_retryable(phase: str, cause: str) -> bool:
    """0047 §6.2: a pre-agent discard, or post-agent provider_failure, may be re-attempted (the
    same unit only); every other post-agent discard stops for owner review (Reading R1). The
    pair must be one the record taxonomy admits (PHASE_A_DISCARD_PAIRS)."""
    if (phase, cause) not in PHASE_A_DISCARD_PAIRS:
        raise ManifestError(f"{phase}/{cause} is not a record discard reason the schema admits")
    return phase == "pre_agent" or cause == "provider_failure"


_COMMON = ("format", "format_version", "seq", "kind", "at")
FIELDS: dict[EventKind, tuple[str, ...]] = {
    EventKind.CAMPAIGN_OPENED: (
        "campaign_commit",
        "model_id",
        "phase_a_schedule_sha256",
        "do_nothing_schedule_sha256",
        "cluster_instance",
    ),
    EventKind.ATTEMPT_RESERVED: (
        "reservation_id",
        "role",
        "position",
        "fault_id",
        "fault_seed",
        "trial_index",
        "attempt_number",
        "run_id",
        "campaign_commit",
        "model_id",
        "cluster_instance",
    ),
    EventKind.ADMISSION_ACCEPTED: ("reservation_id",),
    EventKind.ADMISSION_REFUSED: ("reservation_id", "check"),
    EventKind.RESERVATION_ABANDONED: ("reservation_id",),
    EventKind.ATTEMPT_STARTED: ("reservation_id",),
    EventKind.ATTEMPT_OUTCOME: (
        "reservation_id",
        "status",
        "record_path",
        "record_sha256",
        "discard",
        "no_record",
        "reset_verified",
        "recovered",
    ),
    EventKind.ATTEMPT_ACCOUNTED: ("reservation_id", "accounting", "cost_usd"),
    EventKind.CLUSTER_REBUILT: ("result", "cluster_instance", "trigger_reservation_id"),
    EventKind.CAMPAIGN_STOPPED: ("reasons", "trigger_seq", "role", "position", "detail"),
    EventKind.OWNER_REVIEW: ("stop_seq", "disposition", "unit_disposition", "note"),
    EventKind.CAMPAIGN_CLOSED: (
        "basis",
        "termination_review_seq",
        "phase_a_canonical",
        "phase_a_terminally_missing",
        "phase_a_unresolved",
        "do_nothing_canonical",
        "do_nothing_terminally_missing",
        "do_nothing_unresolved",
    ),
}


# --- field checks ------------------------------------------------------------------------------


def _fail(seq: object, message: str):
    raise ManifestError(f"manifest event {seq}: {message}")


def _str(e: dict, key: str, pattern: re.Pattern, seq) -> str:
    v = e[key]
    if type(v) is not str or pattern.fullmatch(v) is None:
        _fail(seq, f"{key} {v!r} is malformed")
    return v


def _int(e: dict, key: str, lo: int, hi: int, seq) -> int:
    v = e[key]
    if type(v) is not int or not lo <= v <= hi:
        _fail(seq, f"{key} must be an integer in {lo}..{hi}, got {v!r}")
    return v


def _bool(e: dict, key: str, seq, *, nullable: bool = False) -> bool | None:
    v = e[key]
    if v is None and nullable:
        return None
    if type(v) is not bool:
        _fail(seq, f"{key} must be a boolean, got {v!r}")
    return v


def _enum(e: dict, key: str, enum: type[StrEnum], seq):
    v = e[key]
    if type(v) is not str:
        _fail(seq, f"{key} must be a string, got {v!r}")
    try:
        return enum(v)
    except ValueError:
        _fail(seq, f"unknown {key} {v!r}")


def _record_path(e: dict, seq) -> str | None:
    v = e["record_path"]
    if v is None:
        return None
    if type(v) is not str or not v or len(v) > 256 or "\\" in v or "\x00" in v:
        _fail(seq, f"record_path {v!r} is malformed")
    p = PurePosixPath(v)
    if p.is_absolute() or any(part in ("", ".", "..") for part in v.split("/")):
        _fail(seq, f"record_path {v!r} is not a plain relative path")
    return v


def _positions_list(e: dict, key: str, seq) -> list[int]:
    v = e[key]
    if type(v) is not list or any(type(x) is not int or x < 0 for x in v):
        _fail(seq, f"{key} must be a list of non-negative integers")
    if v != sorted(set(v)):
        _fail(seq, f"{key} must be strictly ascending")
    return v


def _check_discard(e: dict, seq) -> None:
    d = e["discard"]
    if type(d) is not dict or set(d) != {"phase", "cause"}:
        _fail(seq, "discard must be an object with exactly phase and cause")
    if type(d["phase"]) is not str or type(d["cause"]) is not str:
        _fail(seq, "discard phase and cause must be strings")
    if _IDENT.fullmatch(d["phase"]) is None or _IDENT.fullmatch(d["cause"]) is None:
        _fail(seq, "discard phase and cause must be identifiers")


def _check_no_record(e: dict, seq) -> None:
    n = e["no_record"]
    if type(n) is not dict or set(n) != {"reason", "agent_stage_entered"}:
        _fail(seq, "no_record must be an object with exactly reason and agent_stage_entered")
    reason = _enum(n, "reason", NoRecordReason, seq)
    entered = _bool(n, "agent_stage_entered", seq)
    if entered and reason not in POST_AGENT_NO_RECORD_REASONS:
        _fail(seq, f"{reason.value} arises only before the agent stage, never after it")


def _text(e: dict, key: str, seq, *, nullable: bool) -> None:
    v = e[key]
    if v is None and nullable:
        return
    if type(v) is not str or not v or len(v) > MAX_DETAIL:
        _fail(seq, f"{key} must be a non-empty string of at most {MAX_DETAIL} characters")


def _seq_ref(e: dict, key: str, seq, *, nullable: bool) -> int | None:
    v = e[key]
    if v is None and nullable:
        return None
    if type(v) is not int or v < 0:
        _fail(seq, f"{key} must be one event seq (a non-negative integer), got {v!r}")
    return v


def _check_stopped(e: dict, seq) -> None:
    reasons = e["reasons"]
    if type(reasons) is not list or not reasons or any(type(r) is not str for r in reasons):
        _fail(seq, "reasons must be a non-empty list of stop reasons")
    try:
        parsed = [StopReason(r) for r in reasons]
    except ValueError:
        _fail(seq, f"unknown stop reason in {reasons!r}")
    if parsed != sorted(set(parsed), key=STOP_REASON_ORDER.index):
        _fail(seq, "reasons must be unique and in the frozen StopReason order")
    trigger = _seq_ref(e, "trigger_seq", seq, nullable=True)
    if trigger is not None and trigger >= seq:
        _fail(seq, "trigger_seq must name an earlier event")
    if (e["role"] is None) != (e["position"] is None):
        _fail(seq, "role and position are both set (a unit-specific STOP) or both null")
    if e["role"] is not None:
        _enum(e, "role", Role, seq)
        _int(e, "position", 0, 10**6, seq)
    _text(e, "detail", seq, nullable=False)


def _check_review(e: dict, seq) -> None:
    _seq_ref(e, "stop_seq", seq, nullable=False)
    _enum(e, "disposition", ReviewDisposition, seq)
    if e["unit_disposition"] is not None:
        _enum(e, "unit_disposition", UnitDisposition, seq)
    _text(e, "note", seq, nullable=True)


def _check_outcome(e: dict, seq) -> None:
    status = _enum(e, "status", OutcomeStatus, seq)
    path = _record_path(e, seq)
    digest = e["record_sha256"]
    if digest is not None and (type(digest) is not str or _HEX64.fullmatch(digest) is None):
        _fail(seq, "record_sha256 must be 64 lowercase hex characters or null")
    _bool(e, "recovered", seq)
    if status is OutcomeStatus.NO_RECORD:
        if path is not None or digest is not None or e["discard"] is not None:
            _fail(seq, "a no_record outcome has no record_path, record_sha256 or discard")
        if e["reset_verified"] is not None:
            _fail(seq, "a no_record outcome has no reset_verified")
        _check_no_record(e, seq)
        return
    if path is None or digest is None:
        _fail(seq, f"a {status.value} outcome names its record_path and record_sha256")
    if e["no_record"] is not None:
        _fail(seq, f"a {status.value} outcome has no no_record")
    if status is OutcomeStatus.COMPLETED:
        if e["discard"] is not None:
            _fail(seq, "a completed outcome has no discard")
        _bool(e, "reset_verified", seq)
    else:
        _check_discard(e, seq)
        _bool(e, "reset_verified", seq, nullable=True)


def check_event(e: object, seq: int) -> EventKind:
    """The event's own shape (not its consistency with the log; that is state.py's)."""
    if type(e) is not dict:
        _fail(seq, "is not a JSON object")
    kind_value = e.get("kind")
    try:
        kind = EventKind(kind_value)
    except ValueError:
        _fail(seq, f"unknown kind {kind_value!r}")
    expected = set(_COMMON) | set(FIELDS[kind])
    if kind is EventKind.CAMPAIGN_OPENED and FREEZE_ANCHOR_FIELD in e:  # A18.2: optional anchor
        expected.add(FREEZE_ANCHOR_FIELD)
    if set(e) != expected:
        _fail(seq, f"{kind.value} must have exactly the fields {sorted(expected)}")
    if e["format"] != MANIFEST_FORMAT or type(e["format_version"]) is not int:
        _fail(seq, "is not a campaign manifest event")
    if e["format_version"] != MANIFEST_VERSION:
        _fail(seq, f"unknown manifest format_version {e['format_version']!r}")
    if type(e["seq"]) is not int or e["seq"] != seq:
        _fail(seq, f"seq must be {seq}, got {e['seq']!r}")
    at = e["at"]
    if type(at) is not str or _AT.fullmatch(at) is None:
        _fail(seq, f"at {at!r} is not a UTC timestamp (YYYY-MM-DDTHH:MM:SS[.ffffff]Z)")
    try:
        datetime.fromisoformat(at.replace("Z", "+00:00"))
    except ValueError:
        _fail(seq, f"at {at!r} is not a real time")
    if "reservation_id" in FIELDS[kind]:
        _str(e, "reservation_id", _UUID, seq)
    if kind is EventKind.CAMPAIGN_OPENED:
        _str(e, "campaign_commit", _HEX40, seq)
        _str(e, "model_id", _MODEL, seq)
        _str(e, "phase_a_schedule_sha256", _HEX64, seq)
        _str(e, "do_nothing_schedule_sha256", _HEX64, seq)
        _str(e, "cluster_instance", _IDENT, seq)
        if FREEZE_ANCHOR_FIELD in e:
            _str(e, FREEZE_ANCHOR_FIELD, _HEX64, seq)
    elif kind is EventKind.ATTEMPT_RESERVED:
        role = _enum(e, "role", Role, seq)
        _int(e, "position", 0, 10**6, seq)
        try:
            validate_fault_id(e["fault_id"])
        except InvalidRunUnit as exc:
            _fail(seq, str(exc))
        _int(e, "fault_seed", 0, 2**32 - 1, seq)
        if role is Role.DO_NOTHING:
            if e["trial_index"] is not None:
                _fail(seq, "a do-nothing reservation has no trial_index")
        else:
            _int(e, "trial_index", 0, 999, seq)
        _int(e, "attempt_number", 1, MAX_ATTEMPTS, seq)
        _str(e, "run_id", _UUID, seq)
        _str(e, "campaign_commit", _HEX40, seq)
        _str(e, "model_id", _MODEL, seq)
        _str(e, "cluster_instance", _IDENT, seq)
    elif kind is EventKind.ADMISSION_REFUSED:
        _str(e, "check", _IDENT, seq)
    elif kind is EventKind.ATTEMPT_OUTCOME:
        _check_outcome(e, seq)
    elif kind is EventKind.ATTEMPT_ACCOUNTED:
        accounting = _enum(e, "accounting", Accounting, seq)
        cost = e["cost_usd"]
        if cost is None:
            if accounting is Accounting.RECONCILED:
                _fail(seq, "a reconciled attempt records its cost_usd")
        elif type(cost) is not str or _COST.fullmatch(cost) is None:
            _fail(seq, f"cost_usd {cost!r} must be a plain non-negative decimal string")
        else:
            try:
                Decimal(cost)
            except InvalidOperation:
                _fail(seq, f"cost_usd {cost!r} is not a decimal")
    elif kind is EventKind.CLUSTER_REBUILT:
        # A verified rebuild is a new cluster instance (0031's 2026-12-01 amendment §3); a
        # failed one established none, so it names none.
        if _enum(e, "result", RebuildResult, seq) is RebuildResult.VERIFIED:
            _str(e, "cluster_instance", _IDENT, seq)
        elif e["cluster_instance"] is not None:
            _fail(seq, "a failed rebuild establishes no cluster_instance")
        if e["trigger_reservation_id"] is not None:
            _str(e, "trigger_reservation_id", _UUID, seq)
    elif kind is EventKind.CAMPAIGN_STOPPED:
        _check_stopped(e, seq)
    elif kind is EventKind.OWNER_REVIEW:
        _check_review(e, seq)
    elif kind is EventKind.CAMPAIGN_CLOSED:
        _enum(e, "basis", CloseBasis, seq)
        _seq_ref(e, "termination_review_seq", seq, nullable=True)
        for role in ("phase_a", "do_nothing"):
            _int(e, f"{role}_canonical", 0, 10**6, seq)
            _positions_list(e, f"{role}_terminally_missing", seq)
            _positions_list(e, f"{role}_unresolved", seq)
    return kind


# --- bytes -------------------------------------------------------------------------------------


def serialize_event(event: dict) -> bytes:
    return (
        json.dumps(
            event, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("utf-8")
        + b"\n"
    )


def _strict_loads(line: bytes, seq: int) -> object:
    def no_duplicate_keys(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            _fail(seq, "repeats a key")
        return dict(pairs)

    def no_constant(name):
        _fail(seq, f"non-standard JSON constant {name}")

    try:
        return json.loads(
            line.decode("utf-8"), object_pairs_hook=no_duplicate_keys, parse_constant=no_constant
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, ManifestError):
            raise
        _fail(seq, f"is not valid JSON: {exc!s:.200}")


def parse_manifest(raw: bytes) -> tuple[dict, ...]:
    """Every event of `raw`, strictly: complete lines only, each canonical and well formed."""
    if type(raw) is not bytes:
        raise ManifestError("manifest bytes must be bytes")
    if not raw:
        raise ManifestError("the manifest is empty")
    if not raw.endswith(b"\n"):
        raise ManifestError("the manifest's last line is incomplete (truncated or torn)")
    events = []
    for seq, line in enumerate(raw[:-1].split(b"\n")):
        line = line + b"\n"
        event = _strict_loads(line, seq)
        check_event(event, seq)
        if serialize_event(event) != line:
            _fail(seq, "is not in canonical form")
        events.append(event)
    return tuple(events)


def make_event(kind: EventKind, seq: int, at: str, **fields) -> dict:
    event = {
        "format": MANIFEST_FORMAT,
        "format_version": MANIFEST_VERSION,
        "seq": seq,
        "kind": kind.value,
        "at": at,
        **fields,
    }
    check_event(event, seq)
    return event


# --- publication -------------------------------------------------------------------------------


def _read_current(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path: Path, old: bytes | None, new: bytes, validate) -> None:
    """Replace `path`'s bytes `old` (None: the file must not exist) by `new`, atomically.

    Refused, with nothing written, unless the file on disk is exactly `old`, `new` extends
    `old` (old bytes are an exact prefix), and `validate(new)` accepts the extended log."""
    path = Path(path)
    prior = b"" if old is None else old
    if not new.startswith(prior) or len(new) <= len(prior):
        raise ManifestError("an append must keep every earlier manifest byte as its prefix")
    if not path.parent.is_dir():
        raise ManifestError(f"{path.parent} does not exist")
    validate(new)
    if _read_current(path) != old:
        raise ManifestError(f"{path} is not the manifest this append extends; nothing written")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new)
            fh.flush()
            os.fsync(fh.fileno())
        if _read_current(path) != old:  # re-checked immediately before the rename
            raise ManifestError(f"{path} changed during the append; nothing written")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    try:
        _sync_directory(path.parent)
    except OSError as exc:
        raise ManifestDurabilityUncertain(
            f"{path}: published, but its directory fsync failed ({exc}); reload before any"
            " further append"
        ) from exc
