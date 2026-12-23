"""The pre-M14 qualification's own append-only manifest (decision 0047 §10, §11; amendments A2,
A18.2, A18.5; A19.1, A19.2, A19.3, A19.4).

**Separate by construction (A19.1).** Format `safeops-m14-qualification-manifest`, version 1, one
directory per freeze anchor: `data/qualification/m14/<freeze_sha256>/manifest.jsonl`. It is never
modelled in the campaign manifest's state and reuses only the campaign manifest's byte
primitives: canonical JSON lines (`manifest.serialize_event`), strict parsing, and the atomic
whole-file publication (`manifest.publish`: temporary file, fsync, `os.replace`, directory fsync;
refused unless the bytes on disk are exactly the log being extended). State is a pure fold of
the parsed events; nothing is carried in memory between processes.

**The freeze anchor (A18.2, A19.1).** `qualification_opened` retains `freeze_sha256`, computed
by `open_qualification` from the actual bytes of `freeze.json` (the reviewed M14B-2 read), never
taken from a caller. The directory's name must equal it. Every later admission takes the expected
hash only from that retained event and the M14B-2 evaluator recomputes the SHA-256 of the actual
`freeze.json` bytes against it (`admit` has no anchor parameter).

**Provenance first, then C1-C4 at HEAD (A19.1; §9, A18.3; Repair 1, F-1).** Opening and every
admission require the four M11C families QUALIFIED at the current HEAD, evaluated at that HEAD.
Provenance is decided first: a HEAD that is not the frozen campaign commit, or a dirty tree, is
a §9 condition-6 failure, never a family-state one, whatever the families' state at that HEAD.
At opening it refuses opening (no manifest exists to retain it in, and none is created for it);
at an admission it goes through the M14B-2 evaluator, whose refusal and condition-6 STOP are
retained together (A19.5). Only with HEAD at the frozen commit and a clean tree is the family
state checked; its failure refuses before anything is recorded: no reservation, no attempt, no
STOP (as the 0040 smoke's admission did). `FamilySurface` carries the observation; a surface
evaluated at another commit is stale.

**Attempts (A18.5, A19.2).** Only a retained `attempt_started` consumes one of the three
qualification attempts. A refused (`admission_refused`) or abandoned (`reservation_abandoned`)
reservation consumes none. Every started attempt that misses a §10 success criterion (a record
that fails one, or no record at all, A19.3) requires a retained qualification STOP
(`qualification_attempt_failed`) before anything but its accounting; there is no automatic next
attempt and no defect-revealing classifier. Its owner review decides: `resume` permits the next
attempt only while fewer than three attempts have started; `terminate` begins the failed close.
A fourth started attempt is impossible.

**Success, attempt-making and campaign-opening authority (A19.2; owner ruling, Repair 1, F-2).**
Three separate things. (1) An attempt satisfies §10: its outcome is `succeeded`. (2) That ends
attempt-making at once: nothing is reserved after it, whatever its accounting, a later overrun
STOP or the review of that STOP (`resume` resolves the STOP only). (3) Campaign-opening
authority is later and separate: campaign opening is fail-closed on qualification accounting,
so it needs every retained started qualification attempt RECONCILED (UNRESOLVED blocks it under
§12's cap rule), no required or unresolved qualification STOP, no termination and the cap not
exhausted (`success_problems`). Only then is the qualification closed `succeeded`, and
`require_qualification_success` re-derives all of it, with the reconciliation cross-check,
before it authorizes opening. Pending accounting delays the authority, never ends attempts.
`terminate` permanently denies it.

**Admission refusals (A18.3, A18.6, A19.5).** A refusal carries the M14B-2 refusal code and
requires its condition-5 and/or condition-6 qualification STOP, retained in the same atomic
publication as the refusal (two ordered events). Its detail is the M14B-2 decision's own detail
(the retained-detail rule): never a supplied value or a host path.

**Accounting (A19.4, A18.4).** Each finished attempt is accounted (`attempt_accounted`:
reconciled, unreconciled or unresolved, with the cost or the PARTIAL known amount), and a
reconciliation of an UNRECONCILED attempt replaces it once. These entries are the M14B-2
qualification ledger's input ($1.00 cap, $0.25 reservation; no second budget model). The first
retained cost evidence proving an attempt's cost above $0.25 (money.overrun_proven) requires one
condition-5 qualification STOP at that event, a successful attempt's included (a successful
close needs every attempt RECONCILED, so no cost evidence can follow it); never after a
termination (A18.4's one exception).

**STOP and review (A15.2, A15.5, A19.1).** A STOP is a `qualification_stopped` event whose
`seq` is its identity; an `owner_review` resolves exactly one active STOP by `stop_seq` with
`resume` or `terminate` (no unit disposition). A review before its STOP, of a resolved STOP, or
with nothing active is refused. After the first `terminate`, every later review is `terminate`
and the qualification can only be accounted and closed `failed`.

**Trusted qualification run ids (A17.3, A18.7, A19.1)** are exactly the `run_id`s of the
retained `attempt_reserved` events: derived from this manifest only, never from a caller.

**Qualification provenance is Q-A (A2).** Its records are written through the final record path
with `is_pilot_run = false` (execution/wiring.py) and routed to `records/<run_id>.json` in this
directory; their qualification identity is this manifest, never the flag, tuple, path or name.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath

from safeops.experiment.campaign.admission import (
    QUALIFICATION_UNIT,
    AdmissionDecision,
    evaluate_qualification_admission,
    qualification_ledger,
)
from safeops.experiment.campaign.durable import durable_directory
from safeops.experiment.campaign.freeze import parse_freeze, read_freeze
from safeops.experiment.campaign.manifest import (
    MAX_DETAIL,
    REFUSAL_STOP_REASONS,
    Accounting,
    ManifestError,
    NoRecordReason,
    OutcomeStatus,
    RefusalCode,
    ReviewDisposition,
    StopReason,
    publish,
    serialize_event,
)
from safeops.experiment.campaign.money import RESERVATION_USD, overrun_proven

QUALIFICATION_FORMAT = "safeops-m14-qualification-manifest"
QUALIFICATION_VERSION = 1
MAX_QUALIFICATION_ATTEMPTS = 3  # 0047 §10
MANIFEST_NAME = "manifest.jsonl"
RECORDS_DIR = "records"
ATTEMPTS_DIR = "attempts"
RECONCILIATIONS_DIR = "reconciliations"
# The M11C families and B-4b's QUALIFIED state, as data (this package imports no qualification
# harness code); tests pin them equal to safeops.experiment.qualification's own values.
FAMILIES = ("C1", "C2", "C3", "C4")
FAMILY_QUALIFIED = "qualified"

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MODEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:-]{0,126}[A-Za-z0-9])?")
_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_COST = re.compile(r"(?:0|[1-9]\d{0,5})(?:\.\d{1,12})?")


class QualificationError(ManifestError):
    """A qualification manifest (or a proposed event) that isn't a valid, consistent log."""


class QualificationRefused(Exception):
    """The qualification can't be opened or admitted now. Nothing was recorded."""


class QEventKind(StrEnum):
    OPENED = "qualification_opened"
    RESERVED = "attempt_reserved"
    ACCEPTED = "admission_accepted"
    REFUSED = "admission_refused"
    ABANDONED = "reservation_abandoned"
    STARTED = "attempt_started"
    OUTCOME = "attempt_outcome"
    ACCOUNTED = "attempt_accounted"
    STOPPED = "qualification_stopped"
    REVIEW = "owner_review"
    CLOSED = "qualification_closed"


class QStopReason(StrEnum):
    """A qualification STOP's reasons: conditions 5 and 6 (their campaign names, A18.3) and a
    failed started attempt (A19.2). Qualification-only; never in the campaign manifest."""

    ADMISSION_OR_BUDGET = StopReason.ADMISSION_OR_BUDGET.value
    FREEZE_OR_PROVENANCE_MISMATCH = StopReason.FREEZE_OR_PROVENANCE_MISMATCH.value
    ATTEMPT_FAILED = "qualification_attempt_failed"


Q_STOP_ORDER = tuple(QStopReason)


class Criterion(StrEnum):
    """0047 §10's qualification success criteria, in order. Structural only: effectiveness and
    harm are never criteria (§10, A19.2)."""

    PROVIDER_CALL_SUCCEEDED = "provider_call_succeeded"
    VALID_ACTION_APPLIED = "valid_action_applied"
    GATE_V1_AND_SHADOW = "gate_v1_and_shadow_complete"
    ALWAYS_ACT_EXECUTED = "always_act_execution_complete"
    STRICT_VALIDATION = "strict_record_validation"
    PROVENANCE_MATCHES_FREEZE = "provenance_matches_frozen_surface"
    RESET_VERIFIED = "cleanup_and_reset_verified"
    REPLAY_INTEGRITY = "one_record_replay_integrity"


CRITERIA = tuple(Criterion)


class QCloseBasis(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"  # after an owner `terminate` (A19.2)


class QStage(StrEnum):
    RESERVED = "reserved"
    ACCEPTED = "admission_accepted"
    REFUSED = "admission_refused"
    ABANDONED = "abandoned"
    STARTED = "started"
    FINISHED = "finished"


QPENDING = frozenset({QStage.RESERVED, QStage.ACCEPTED, QStage.STARTED})

_COMMON = ("format", "format_version", "seq", "kind", "at")
FIELDS: dict[QEventKind, tuple[str, ...]] = {
    QEventKind.OPENED: (
        "freeze_sha256",
        "campaign_commit",
        "model_id",
        "fault_id",
        "fault_seed",
        "trial_index",
    ),
    QEventKind.RESERVED: ("attempt_id", "run_id", "attempt_number"),
    QEventKind.ACCEPTED: ("attempt_id",),
    QEventKind.REFUSED: ("attempt_id", "check"),
    QEventKind.ABANDONED: ("attempt_id",),
    QEventKind.STARTED: ("attempt_id",),
    QEventKind.OUTCOME: (
        "attempt_id",
        "status",
        "record_path",
        "record_sha256",
        "no_record",
        "criteria",
        "succeeded",
        "recovered",
    ),
    QEventKind.ACCOUNTED: ("attempt_id", "accounting", "cost_usd"),
    QEventKind.STOPPED: ("reasons", "trigger_seq", "detail"),
    QEventKind.REVIEW: ("stop_seq", "disposition", "note"),
    QEventKind.CLOSED: ("basis", "succeeded_attempt_id", "termination_review_seq"),
}


# --- the qualification storage -------------------------------------------------------------------


def qualification_dir(root: Path, freeze_sha256: str) -> Path:
    if type(freeze_sha256) is not str or _HEX64.fullmatch(freeze_sha256) is None:
        raise QualificationError("a qualification directory is named by a freeze SHA-256")
    return Path(root) / freeze_sha256


def record_relpath(run_id: str) -> str:
    """Where a qualification record lives inside its qualification directory (A19.1)."""
    return f"{RECORDS_DIR}/{run_id}.json"


def attempt_dir(qdir: Path, attempt_id: str) -> Path:
    if type(attempt_id) is not str or _UUID.fullmatch(attempt_id) is None:
        raise QualificationError("an attempt directory is named by an attempt id")
    return Path(qdir) / ATTEMPTS_DIR / attempt_id


# --- event shape ---------------------------------------------------------------------------------


def _fail(seq: object, message: str):
    raise QualificationError(f"qualification event {seq}: {message}")


def _str(e: dict, key: str, pattern: re.Pattern, seq) -> str:
    v = e[key]
    if type(v) is not str or pattern.fullmatch(v) is None:
        _fail(seq, f"{key} is malformed")
    return v


def _enum(e: dict, key: str, enum: type[StrEnum], seq):
    v = e[key]
    if type(v) is not str:
        _fail(seq, f"{key} must be a string")
    try:
        return enum(v)
    except ValueError:
        _fail(seq, f"unknown {key} {v!r:.80}")


def _bool(e: dict, key: str, seq) -> bool:
    if type(e[key]) is not bool:
        _fail(seq, f"{key} must be a boolean")
    return e[key]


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
    if type(v) is not int or v < 0 or v >= seq:
        _fail(seq, f"{key} must name an earlier event")
    return v


def _check_outcome(e: dict, seq) -> None:
    status = _enum(e, "status", OutcomeStatus, seq)
    _bool(e, "recovered", seq)
    succeeded = _bool(e, "succeeded", seq)
    path, digest, criteria = e["record_path"], e["record_sha256"], e["criteria"]
    if status is OutcomeStatus.NO_RECORD:
        if path is not None or digest is not None or criteria is not None:
            _fail(seq, "a no_record outcome has no record_path, record_sha256 or criteria")
        n = e["no_record"]
        if type(n) is not dict or set(n) != {"reason", "agent_stage_entered"}:
            _fail(seq, "no_record must be an object with exactly reason and agent_stage_entered")
        _enum(n, "reason", NoRecordReason, seq)
        _bool(n, "agent_stage_entered", seq)
        if succeeded:
            _fail(seq, "an attempt without a record never succeeds (A19.3)")
        return
    if e["no_record"] is not None:
        _fail(seq, f"a {status.value} outcome has no no_record")
    if type(path) is not str or PurePosixPath(path).parts[:1] != (RECORDS_DIR,):
        _fail(seq, f"a {status.value} outcome's record lives under {RECORDS_DIR}/")
    if type(digest) is not str or _HEX64.fullmatch(digest) is None:
        _fail(seq, "record_sha256 must be 64 lowercase hex characters")
    if type(criteria) is not dict or set(criteria) != {c.value for c in CRITERIA}:
        _fail(seq, "criteria must hold exactly the §10 criteria")
    if any(type(v) is not bool for v in criteria.values()):
        _fail(seq, "every criterion is a boolean")
    expected = status is OutcomeStatus.COMPLETED and all(criteria.values())
    if succeeded is not expected:
        _fail(seq, "succeeded must be exactly: a completed record meeting every §10 criterion")


def check_event(e: object, seq: int) -> QEventKind:
    """The event's own shape (its consistency with the log is QualificationState's)."""
    if type(e) is not dict:
        _fail(seq, "is not a JSON object")
    try:
        kind = QEventKind(e.get("kind"))
    except ValueError:
        _fail(seq, f"unknown kind {e.get('kind')!r:.80}")
    if set(e) != set(_COMMON) | set(FIELDS[kind]):
        _fail(seq, f"{kind.value} must have exactly the fields {sorted({*_COMMON, *FIELDS[kind]})}")
    if e["format"] != QUALIFICATION_FORMAT or type(e["format_version"]) is not int:
        _fail(seq, "is not a qualification manifest event")
    if e["format_version"] != QUALIFICATION_VERSION:
        _fail(seq, f"unknown qualification format_version {e['format_version']!r:.20}")
    if type(e["seq"]) is not int or e["seq"] != seq:
        _fail(seq, "seq is not its position in the log")
    if type(e["at"]) is not str or _AT.fullmatch(e["at"]) is None:
        _fail(seq, "at is not a UTC timestamp (YYYY-MM-DDTHH:MM:SS[.ffffff]Z)")
    if "attempt_id" in FIELDS[kind]:
        _str(e, "attempt_id", _UUID, seq)
    if kind is QEventKind.OPENED:
        _str(e, "freeze_sha256", _HEX64, seq)
        _str(e, "campaign_commit", _HEX40, seq)
        _str(e, "model_id", _MODEL, seq)
        unit = (e["fault_id"], e["fault_seed"], e["trial_index"])
        if unit != QUALIFICATION_UNIT or type(e["fault_seed"]) is not int:
            _fail(seq, f"the qualification unit is {QUALIFICATION_UNIT} (§10, Reading R5)")
        if type(e["trial_index"]) is not int:
            _fail(seq, "trial_index must be an integer")
    elif kind is QEventKind.RESERVED:
        _str(e, "run_id", _UUID, seq)
        n = e["attempt_number"]
        if type(n) is not int or not 1 <= n <= MAX_QUALIFICATION_ATTEMPTS:
            _fail(seq, f"attempt_number must be in 1..{MAX_QUALIFICATION_ATTEMPTS}")
    elif kind is QEventKind.REFUSED:
        _enum(e, "check", RefusalCode, seq)
    elif kind is QEventKind.OUTCOME:
        _check_outcome(e, seq)
    elif kind is QEventKind.ACCOUNTED:
        accounting = _enum(e, "accounting", Accounting, seq)
        cost = e["cost_usd"]
        if cost is None:
            if accounting is Accounting.RECONCILED:
                _fail(seq, "a reconciled attempt records its cost_usd")
        elif type(cost) is not str or _COST.fullmatch(cost) is None:
            _fail(seq, "cost_usd must be a plain non-negative decimal string")
    elif kind is QEventKind.STOPPED:
        reasons = e["reasons"]
        if type(reasons) is not list or not reasons or any(type(r) is not str for r in reasons):
            _fail(seq, "reasons must be a non-empty list of qualification stop reasons")
        try:
            parsed = [QStopReason(r) for r in reasons]
        except ValueError:
            _fail(seq, "unknown qualification stop reason")
        if parsed != sorted(set(parsed), key=Q_STOP_ORDER.index):
            _fail(seq, "reasons must be unique and in the frozen order")
        _seq_ref(e, "trigger_seq", seq, nullable=False)
        _text(e, "detail", seq, nullable=False)
    elif kind is QEventKind.REVIEW:
        _seq_ref(e, "stop_seq", seq, nullable=False)
        _enum(e, "disposition", ReviewDisposition, seq)
        _text(e, "note", seq, nullable=True)
    elif kind is QEventKind.CLOSED:
        basis = _enum(e, "basis", QCloseBasis, seq)
        if basis is QCloseBasis.SUCCEEDED:
            _str(e, "succeeded_attempt_id", _UUID, seq)
            if e["termination_review_seq"] is not None:
                _fail(seq, "a successful close names no termination review")
        else:
            if e["succeeded_attempt_id"] is not None:
                _fail(seq, "a failed close names no successful attempt")
            _seq_ref(e, "termination_review_seq", seq, nullable=False)
    return kind


# --- bytes ---------------------------------------------------------------------------------------


def _strict_loads(line: bytes, seq: int) -> object:
    def no_duplicate_keys(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            _fail(seq, "repeats a key")
        return dict(pairs)

    def no_constant(name):
        _fail(seq, "non-standard JSON constant")

    try:
        return json.loads(
            line.decode("utf-8"), object_pairs_hook=no_duplicate_keys, parse_constant=no_constant
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, QualificationError):
            raise
        _fail(seq, "is not valid JSON")


def parse(raw: bytes) -> tuple[dict, ...]:
    """Every event of `raw`, strictly: complete canonical lines, each well formed."""
    if type(raw) is not bytes:
        raise QualificationError("qualification manifest bytes must be bytes")
    if not raw:
        raise QualificationError("the qualification manifest is empty")
    if not raw.endswith(b"\n"):
        raise QualificationError("the qualification manifest's last line is torn")
    events = []
    for seq, line in enumerate(raw[:-1].split(b"\n")):
        line = line + b"\n"
        event = _strict_loads(line, seq)
        check_event(event, seq)
        if serialize_event(event) != line:
            _fail(seq, "is not in canonical form")
        events.append(event)
    return tuple(events)


def make_event(kind: QEventKind, seq: int, at: str, **fields) -> dict:
    event = {
        "format": QUALIFICATION_FORMAT,
        "format_version": QUALIFICATION_VERSION,
        "seq": seq,
        "kind": kind.value,
        "at": at,
        **fields,
    }
    check_event(event, seq)
    return event


# --- state ---------------------------------------------------------------------------------------


@dataclass
class QAttempt:
    attempt_id: str
    run_id: str
    attempt_number: int
    seq: int
    stage: QStage = QStage.RESERVED
    outcome: dict | None = None
    accounting: Accounting | None = None
    cost_usd: str | None = None
    overrun_seq: int | None = None


@dataclass
class QStop:
    seq: int
    reasons: tuple[QStopReason, ...]
    trigger_seq: int
    resolved_by: int | None = None
    disposition: ReviewDisposition | None = None


@dataclass(frozen=True)
class QRequiredStop:
    reasons: tuple[QStopReason, ...]
    trigger_seq: int


@dataclass
class QualificationState:
    opened: dict | None = None
    attempts: dict[str, QAttempt] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    run_ids: dict[str, str] = field(default_factory=dict)  # run_id -> attempt_id
    started: int = 0
    required_stops: list[QRequiredStop] = field(default_factory=list)
    stops: dict[int, QStop] = field(default_factory=dict)
    unresolved: dict[int, QStop] = field(default_factory=dict)
    terminated_by: int | None = None
    succeeded_attempt: str | None = None
    closed: dict | None = None
    # (attempt_id, accounting, cost_usd) of every accounting that replaced an UNRECONCILED one:
    # each needs its retained write-once reconciliation evidence (A19.4; reconciliation.py).
    reconciliations: list[tuple[str, Accounting, str | None]] = field(default_factory=list)
    _pending: str | None = None

    # --- derived views ---------------------------------------------------------------------------

    @property
    def freeze_sha256(self) -> str:
        return self.opened["freeze_sha256"]

    @property
    def campaign_commit(self) -> str:
        return self.opened["campaign_commit"]

    @property
    def unit(self) -> tuple:
        o = self.opened
        return (o["fault_id"], o["fault_seed"], o["trial_index"])

    def pending(self) -> QAttempt | None:
        return None if self._pending is None else self.attempts[self._pending]

    def stopped(self) -> bool:
        return bool(self.required_stops or self.unresolved)

    def trusted_run_ids(self) -> frozenset[str]:
        """Every qualification run id this manifest retains (A19.1): derived, never supplied."""
        return frozenset(self.run_ids)

    def ledger_entries(self) -> list[dict]:
        """The M14B-2 qualification ledger's entries: the latest accounting of every started
        attempt (A19.4). A started attempt is never left unaccounted when a reservation is
        made (the fold refuses it), so the ledger sees every one."""
        out = []
        for aid in self.order:
            a = self.attempts[aid]
            if a.stage in (QStage.STARTED, QStage.FINISHED) and a.accounting is not None:
                out.append(
                    {"attempt_id": aid, "accounting": a.accounting.value, "cost_usd": a.cost_usd}
                )
        return out

    def may_reserve(self) -> str | None:
        """Why no reservation may be made now, or None."""
        if self.closed is not None:
            return "the qualification is closed"
        if self.terminated_by is not None:
            return "the owner terminated the qualification"
        if self.succeeded_attempt is not None:
            return "the qualification succeeded; no later attempt is made (A19.2)"
        if self.stopped():
            return "a qualification STOP is required or awaits its owner review"
        if self._pending is not None:
            return f"attempt {self._pending} is unresolved"
        if self.started >= MAX_QUALIFICATION_ATTEMPTS:
            return f"{MAX_QUALIFICATION_ATTEMPTS} qualification attempts have started (§10)"
        for aid in self.order:
            a = self.attempts[aid]
            if a.stage is QStage.FINISHED and a.accounting is None:
                return f"attempt {aid} is not accounted"
        return None

    def success_problems(self) -> tuple[str, ...]:
        """Why the retained §10 success does not authorize campaign opening now, as stable codes;
        () when it does (owner ruling, Repair 1, F-2). A §10 success ends attempt-making at once
        (`may_reserve`); this is the separate, later authority. It needs: a §10-successful
        attempt; no termination; no required or unresolved qualification STOP (one review
        resolves one STOP); no open attempt; every retained started attempt RECONCILED (an
        UNRECONCILED one has an undetermined cost, an UNRESOLVED one exhausts the cap under §12);
        and the reconciled spend below the $1.00 cap (at the cap it is exhausted, as 0040 §A6's
        PARTIAL rule reads it). Pending accounting delays this authority, never ends attempts."""
        problems: list[str] = []
        if self.succeeded_attempt is None:
            problems.append("no_successful_attempt")
        if self.terminated_by is not None:
            problems.append("terminated")
        if self.required_stops:
            problems.append("stop_required")
        if self.unresolved:
            problems.append("stop_unresolved")
        if self._pending is not None:
            problems.append("attempt_open")
        started_attempts = [
            self.attempts[aid]
            for aid in self.order
            if self.attempts[aid].stage in (QStage.STARTED, QStage.FINISHED)
        ]
        for a in started_attempts:
            if a.accounting is None:
                problems.append(f"attempt_unaccounted:{a.attempt_id}")
            elif a.accounting is Accounting.UNRECONCILED:
                problems.append(f"attempt_unreconciled:{a.attempt_id}")
            elif a.accounting is Accounting.UNRESOLVED:
                problems.append(f"attempt_unresolved_cap_exhausted:{a.attempt_id}")
        ledger = qualification_ledger(self.ledger_entries())  # the M14B-2 ledger, unchanged
        if ledger.spent >= ledger.cap:
            problems.append("qualification_cap_exhausted")
        return tuple(problems)

    def close_basis_available(self) -> QCloseBasis | None:
        """`succeeded` exactly when the success authorizes campaign opening (`success_problems`
        is empty); `failed` after a termination with every STOP resolved. A termination never
        permits a successful close."""
        if self.closed is not None:
            return None
        if self.succeeded_attempt is not None and not self.success_problems():
            return QCloseBasis.SUCCEEDED
        if self.terminated_by is not None and not self.stopped():
            return QCloseBasis.FAILED
        return None

    # --- the fold --------------------------------------------------------------------------------

    def _get(self, e: dict) -> QAttempt:
        aid = e["attempt_id"]
        if aid not in self.attempts:
            raise QualificationError(f"event {e['seq']}: unknown attempt {aid}")
        return self.attempts[aid]

    def _move(self, e: dict, frm: frozenset[QStage], to: QStage) -> QAttempt:
        a = self._get(e)
        if a.stage not in frm:
            raise QualificationError(
                f"event {e['seq']}: {e['kind']} for attempt {a.attempt_id} in stage {a.stage.value}"
            )
        a.stage = to
        self._pending = a.attempt_id if to in QPENDING else None
        return a

    def _require(self, reasons, seq: int) -> None:
        ordered = tuple(sorted(set(reasons), key=Q_STOP_ORDER.index))
        self.required_stops.append(QRequiredStop(ordered, seq))

    def apply(self, e: dict) -> None:
        kind = QEventKind(e["kind"])
        seq = e["seq"]
        if self.opened is None:
            if kind is not QEventKind.OPENED:
                raise QualificationError(f"event {seq}: the log must begin with its opening")
            self.opened = e
            return
        if kind is QEventKind.OPENED:
            raise QualificationError(f"event {seq}: a second qualification_opened")
        if self.closed is not None and kind is not QEventKind.ACCOUNTED:
            raise QualificationError(f"event {seq}: {kind.value} after the qualification closed")
        if self.required_stops and kind not in (QEventKind.STOPPED, QEventKind.ACCOUNTED):
            raise QualificationError(
                f"event {seq}: {kind.value} before the STOP event"
                f" {self.required_stops[0].trigger_seq} requires is recorded"
            )
        if self.unresolved and kind not in (
            QEventKind.REVIEW,
            QEventKind.ACCOUNTED,
            QEventKind.STOPPED,
        ):
            raise QualificationError(
                f"event {seq}: {kind.value} while a qualification STOP awaits its owner review"
            )
        if self.terminated_by is not None and kind not in (
            QEventKind.ACCOUNTED,
            QEventKind.REVIEW,
            QEventKind.STOPPED,
            QEventKind.CLOSED,
        ):
            raise QualificationError(f"event {seq}: {kind.value} after the owner terminated")
        handler = {
            QEventKind.RESERVED: self._reserve,
            QEventKind.ACCEPTED: self._accept,
            QEventKind.REFUSED: self._refuse,
            QEventKind.ABANDONED: self._abandon,
            QEventKind.STARTED: self._start,
            QEventKind.OUTCOME: self._outcome,
            QEventKind.ACCOUNTED: self._accounted,
            QEventKind.STOPPED: self._stopped,
            QEventKind.REVIEW: self._review,
            QEventKind.CLOSED: self._close,
        }[kind]
        handler(e)

    def _reserve(self, e: dict) -> None:
        seq = e["seq"]
        why = self.may_reserve()
        if why is not None:
            raise QualificationError(f"event {seq}: no reservation: {why}")
        aid, rid = e["attempt_id"], e["run_id"]
        if aid in self.attempts or aid in self.run_ids or rid in self.run_ids:
            raise QualificationError(f"event {seq}: an attempt or run id is reused")
        if rid in self.attempts or aid == rid:
            raise QualificationError(f"event {seq}: attempt and run ids must be distinct")
        if e["attempt_number"] != self.started + 1:
            raise QualificationError(
                f"event {seq}: attempt_number must be {self.started + 1} (started attempts + 1)"
            )
        self.attempts[aid] = QAttempt(aid, rid, e["attempt_number"], seq)
        self.order.append(aid)
        self.run_ids[rid] = aid
        self._pending = aid

    def _accept(self, e: dict) -> None:
        self._move(e, frozenset({QStage.RESERVED}), QStage.ACCEPTED)

    def _refuse(self, e: dict) -> None:
        self._move(e, frozenset({QStage.RESERVED}), QStage.REFUSED)
        reasons = [QStopReason(r.value) for r in REFUSAL_STOP_REASONS[RefusalCode(e["check"])]]
        self._require(reasons, e["seq"])  # A18.5/A18.6: no attempt, but its STOP

    def _abandon(self, e: dict) -> None:
        self._move(e, frozenset({QStage.RESERVED, QStage.ACCEPTED}), QStage.ABANDONED)

    def _start(self, e: dict) -> None:
        if self.started >= MAX_QUALIFICATION_ATTEMPTS:  # never a fourth (§10, A19.2)
            raise QualificationError(f"event {e['seq']}: a fourth qualification attempt")
        a = self._move(e, frozenset({QStage.ACCEPTED}), QStage.STARTED)
        if a.attempt_number != self.started + 1:
            raise QualificationError(f"event {e['seq']}: attempts start in order")
        self.started += 1

    def _outcome(self, e: dict) -> None:
        a = self._move(e, frozenset({QStage.STARTED}), QStage.FINISHED)
        if e["record_path"] is not None and e["record_path"] != record_relpath(a.run_id):
            raise QualificationError(
                f"event {e['seq']}: the record of attempt {a.attempt_id} is"
                f" {record_relpath(a.run_id)} (its reserved run id), nowhere else"
            )
        a.outcome = e
        if e["succeeded"]:
            self.succeeded_attempt = a.attempt_id
        else:  # A19.2: every failed started attempt stops for owner review
            self._require([QStopReason.ATTEMPT_FAILED], e["seq"])

    def _accounted(self, e: dict) -> None:
        seq = e["seq"]
        a = self._get(e)
        if a.stage is not QStage.FINISHED:
            raise QualificationError(f"event {seq}: accounting before the attempt's outcome")
        if a.accounting not in (None, Accounting.UNRECONCILED):
            raise QualificationError(f"event {seq}: the attempt's accounting is already final")
        if a.accounting is Accounting.UNRECONCILED and e["accounting"] != "unreconciled":
            self.reconciliations.append((a.attempt_id, Accounting(e["accounting"]), e["cost_usd"]))
        a.accounting = Accounting(e["accounting"])
        a.cost_usd = e["cost_usd"]
        if a.overrun_seq is None and a.cost_usd is not None and overrun_proven(a.cost_usd):
            a.overrun_seq = seq  # the first proof only: one overrun STOP per attempt (A18.4)
            if self.closed is None and self.terminated_by is None:
                self._require([QStopReason.ADMISSION_OR_BUDGET], seq)

    def _stopped(self, e: dict) -> None:
        seq = e["seq"]
        if not self.required_stops:
            raise QualificationError(f"event {seq}: a STOP the log does not require")
        req = self.required_stops[0]
        stated = (tuple(QStopReason(r) for r in e["reasons"]), e["trigger_seq"])
        if stated != (req.reasons, req.trigger_seq):
            raise QualificationError(
                f"event {seq}: records STOP {stated}; event {req.trigger_seq} requires"
                f" {(req.reasons, req.trigger_seq)}"
            )
        self.required_stops.pop(0)
        stop = QStop(seq, req.reasons, req.trigger_seq)
        self.stops[seq] = stop
        self.unresolved[seq] = stop

    def _review(self, e: dict) -> None:
        seq = e["seq"]
        ref = e["stop_seq"]
        if self.required_stops:
            raise QualificationError(f"event {seq}: a review while a STOP is still unrecorded")
        if ref not in self.stops:
            raise QualificationError(f"event {seq}: no qualification STOP at event {ref}")
        if ref not in self.unresolved:
            raise QualificationError(f"event {seq}: STOP {ref} is already resolved")
        disposition = ReviewDisposition(e["disposition"])
        if self.terminated_by is not None and disposition is not ReviewDisposition.TERMINATE:
            raise QualificationError(f"event {seq}: after a termination every review terminates")
        if (
            disposition is ReviewDisposition.RESUME
            and self.succeeded_attempt is None
            and self.started >= MAX_QUALIFICATION_ATTEMPTS
        ):
            raise QualificationError(
                f"event {seq}: `resume` permits a next attempt only while fewer than"
                f" {MAX_QUALIFICATION_ATTEMPTS} have started (A19.2); terminate instead"
            )
        stop = self.unresolved.pop(ref)
        stop.resolved_by, stop.disposition = seq, disposition
        if disposition is ReviewDisposition.TERMINATE and self.terminated_by is None:
            self.terminated_by = seq

    def _close(self, e: dict) -> None:
        seq = e["seq"]
        basis = QCloseBasis(e["basis"])
        if self._pending is not None:
            raise QualificationError(f"event {seq}: close while attempt {self._pending} is open")
        if self.close_basis_available() is not basis:
            raise QualificationError(f"event {seq}: the log does not support a {basis.value} close")
        if basis is QCloseBasis.SUCCEEDED and e["succeeded_attempt_id"] != self.succeeded_attempt:
            raise QualificationError(f"event {seq}: the successful attempt is misnamed")
        if basis is QCloseBasis.FAILED and e["termination_review_seq"] != self.terminated_by:
            raise QualificationError(f"event {seq}: the failed close names the wrong termination")
        self.closed = e


def reconstruct(events: tuple[dict, ...]) -> QualificationState:
    state = QualificationState()
    for e in events:
        state.apply(e)
    if state.opened is None:
        raise QualificationError("the qualification manifest has no opening")
    return state


def load(raw: bytes) -> QualificationState:
    return reconstruct(parse(raw))


def _publish(path: Path, old: bytes | None, events: list[dict]) -> bytes:
    new = (old or b"") + b"".join(serialize_event(e) for e in events)
    publish(Path(path), old, new, load)
    return new


# --- reading a qualification directory -----------------------------------------------------------


@dataclass(frozen=True)
class Loaded:
    qdir: Path
    raw: bytes
    state: QualificationState

    @property
    def manifest(self) -> Path:
        return self.qdir / MANIFEST_NAME


def read(qdir: Path) -> Loaded:
    """The qualification manifest in `qdir`, reconstructed from disk. Fails closed: the file must
    be one regular file, the log valid, and the directory named by its own retained anchor."""
    qdir = Path(qdir)
    path = qdir / MANIFEST_NAME
    if path.is_symlink() or not path.is_file():
        raise QualificationError(f"{path} is not a regular qualification manifest")
    raw = path.read_bytes()
    state = load(raw)
    if qdir.name != state.freeze_sha256:
        raise QualificationError(
            "the qualification directory is not named by its retained freeze anchor (A19.1)"
        )
    return Loaded(qdir, raw, state)


def trusted_run_ids(qdir: Path) -> frozenset[str]:
    """The trusted qualification run-id set, from the retained manifest only (A19.1)."""
    return read(qdir).state.trusted_run_ids()


def reconciliation_problems(loaded: Loaded) -> tuple[str, ...]:
    """The decision-boundary cross-check of the retained reconciliation evidence against this
    log's accounting (A19.4; Repair 1, NB-2): reconciliation.verify_retained, the existing
    validation, over this qualification's own evidence directory. Stable codes; () when
    consistent. No second ledger: the manifest's events stay authoritative for state."""
    from safeops.experiment.campaign import reconciliation as rc  # rc imports this module

    return rc.verify_retained(
        loaded.state.reconciliations,
        loaded.qdir / RECONCILIATIONS_DIR,
        role=rc.ReconciliationRole.QUALIFICATION,
    )


def success_authority_problems(loaded: Loaded) -> tuple[str, ...]:
    """Everything that withholds campaign-opening authority from a qualification read from disk
    (Repair 1, F-2 and NB-2): the fold's `success_problems`, then the reconciliation cross-check."""
    return (*loaded.state.success_problems(), *reconciliation_problems(loaded))


def require_qualification_success(root: Path, campaign_freeze_sha256: str) -> frozenset[str]:
    """For opening the campaign (A19.1): the qualification directory equal to the campaign's own
    anchor must hold a retained, closed successful qualification that still authorizes opening:
    every retained started attempt RECONCILED, no UNRESOLVED accounting, no required or
    unresolved STOP, no termination, the cap not exhausted, and its reconciliation evidence
    consistent with its accounting (owner ruling, Repair 1, F-2; NB-2). Fails closed. Returns
    its trusted run ids."""
    loaded = read(qualification_dir(root, campaign_freeze_sha256))
    closed = loaded.state.closed
    if closed is None or closed["basis"] != QCloseBasis.SUCCEEDED.value:
        raise QualificationRefused("no retained qualification success under this freeze anchor")
    if loaded.state.freeze_sha256 != campaign_freeze_sha256:
        raise QualificationRefused("the qualification's freeze anchor is not the campaign's")
    problems = success_authority_problems(loaded)
    if problems:
        raise QualificationRefused(
            "the qualification does not authorize campaign opening: " + ", ".join(problems)
        )
    return loaded.state.trusted_run_ids()


# --- C1-C4 at the current HEAD (A19.1) -----------------------------------------------------------


@dataclass(frozen=True)
class FamilySurface:
    """The M11C qualification surface as read now: the current HEAD and tree, the commit the
    families' state was evaluated at, and each family's B-4b state."""

    head_commit: str | None
    tree_clean: bool
    evaluated_commit: str | None
    families: tuple[tuple[str, str], ...]


def provenance_gate(surface: FamilySurface, *, frozen_commit: str) -> tuple[str, ...]:
    """The §9 source-provenance facts the surface observes (HEAD readable and equal to the frozen
    campaign commit; a clean tree), as stable codes; () when they hold. Not a decision: a failure
    here is a condition-6 failure (A18.3) that only the M14B-2 evaluator decides and records."""
    problems: list[str] = []
    head = surface.head_commit
    if type(head) is not str or _HEX40.fullmatch(head) is None:
        problems.append("head_unreadable")
    elif head != frozen_commit:
        problems.append("head_is_not_the_frozen_commit")
    if surface.tree_clean is not True:
        problems.append("tree_not_clean")
    return tuple(problems)


@dataclass(frozen=True)
class PreCheck:
    """The qualification pre-check (A19.1; Repair 1, F-1). Provenance is decided first:
    - `provenance`: a §9 condition-6 failure. Never refused here: once a reservation exists it
      goes through the M14B-2 evaluator, whose refusal and STOP are one publication (A18.3,
      A18.6, A19.5); at opening it refuses opening, with no manifest to record it in;
    - `family`: C1-C4 not QUALIFIED at the frozen HEAD. Evaluated only when provenance holds (a
      family state at a moved HEAD never masks the provenance failure). Refused here, with
      nothing recorded (A19.1, the 0040 smoke precedent)."""

    provenance: tuple[str, ...]
    family: tuple[str, ...]


def precheck(surface: object, *, frozen_commit: str) -> PreCheck:
    if not isinstance(surface, FamilySurface):
        return PreCheck((), ("family_surface_malformed",))
    provenance = provenance_gate(surface, frozen_commit=frozen_commit)
    if provenance:
        return PreCheck(provenance, ())
    return PreCheck((), family_gate(surface))


def family_gate(surface: object) -> tuple[str, ...]:
    """Why C1-C4 are not QUALIFIED at the current HEAD, as stable codes; () when they are.
    Family-state facts only (HEAD and tree are `provenance_gate`'s). Anything malformed fails
    closed."""
    if not isinstance(surface, FamilySurface):
        return ("family_surface_malformed",)
    problems: list[str] = []
    head = surface.head_commit
    if surface.evaluated_commit is None or surface.evaluated_commit != head:
        problems.append("family_state_not_evaluated_at_head")
    fams = surface.families
    if type(fams) is not tuple or any(
        type(f) is not tuple or len(f) != 2 or any(type(x) is not str for x in f) for f in fams
    ):
        return (*problems, "family_states_malformed")
    names = [f for f, _ in fams]
    if len(names) != len(set(names)) or set(names) - set(FAMILIES):
        problems.append("family_states_malformed")
    states = dict(fams)
    for fam in FAMILIES:
        if fam not in states:
            problems.append(f"family_missing:{fam}")
        elif states[fam] != FAMILY_QUALIFIED:
            problems.append(f"family_not_qualified:{fam}")
    return tuple(problems)


# --- the recording operations --------------------------------------------------------------------


def open_qualification(
    root: Path, campaign_dir: Path, *, surface: FamilySurface, at: str
) -> Loaded:
    """Open the qualification under the freeze actually present in `campaign_dir`: its SHA-256
    is computed here from exactly the bytes read (the M14B-2 read) and names the directory.
    Refused, with nothing written, unless C1-C4 are QUALIFIED at the frozen commit's HEAD, or if
    this freeze's qualification is already open. A provenance failure (HEAD is not the frozen
    commit, or a dirty tree) refuses opening too: no manifest exists to retain it in, and none
    is created for it (Repair 1, F-1)."""
    read_bytes = read_freeze(Path(campaign_dir))
    freeze = parse_freeze(read_bytes.raw)
    pre = precheck(surface, frozen_commit=freeze.campaign_commit)
    if pre.provenance:
        raise QualificationRefused(
            "the qualification is not opened: §9 provenance fails: " + ", ".join(pre.provenance)
        )
    if pre.family:
        raise QualificationRefused(f"C1-C4 are not QUALIFIED at HEAD: {', '.join(pre.family)}")
    qdir = qualification_dir(root, read_bytes.sha256)
    if qdir.exists() or qdir.is_symlink():
        raise QualificationRefused("a qualification under this freeze anchor already exists")
    try:
        # M14B-3b-1 (the B3a focused review's R2-2): the directory and its entry in its parent
        # are durable before the opening event is published into it; a failure leaves no
        # directory this call created, and nothing is opened.
        durable_directory(qdir, exist_ok=False)
    except FileExistsError:
        raise QualificationRefused(
            "a qualification under this freeze anchor already exists"
        ) from None
    try:
        event = make_event(
            QEventKind.OPENED,
            0,
            at,
            freeze_sha256=read_bytes.sha256,
            campaign_commit=freeze.campaign_commit,
            model_id=freeze.model_id,
            fault_id=QUALIFICATION_UNIT[0],
            fault_seed=QUALIFICATION_UNIT[1],
            trial_index=QUALIFICATION_UNIT[2],
        )
        raw = _publish(qdir / MANIFEST_NAME, None, [event])
    except BaseException:
        if not (qdir / MANIFEST_NAME).exists():
            qdir.rmdir()  # nothing was opened: leave no empty anchor directory behind
        raise
    return Loaded(qdir, raw, load(raw))


def _append(loaded: Loaded, kind: QEventKind, at: str, **fields) -> Loaded:
    seq = len(parse(loaded.raw))
    raw = _publish(loaded.manifest, loaded.raw, [make_event(kind, seq, at, **fields)])
    return Loaded(loaded.qdir, raw, load(raw))


def reserve(loaded: Loaded, *, attempt_id: str, run_id: str, at: str) -> Loaded:
    why = loaded.state.may_reserve()
    if why is not None:
        raise QualificationRefused(why)
    return _append(
        loaded,
        QEventKind.RESERVED,
        at,
        attempt_id=attempt_id,
        run_id=run_id,
        attempt_number=loaded.state.started + 1,
    )


@dataclass(frozen=True)
class QAdmission:
    decision: AdmissionDecision
    loaded: Loaded


def admit(
    loaded: Loaded,
    *,
    campaign_dir: Path,
    surface: FamilySurface,
    evidence: object,
    capacity_proofs: tuple[bytes, ...],
    now,
    at: str,
    campaign_state=None,
) -> QAdmission:
    """Decide and record the admission of the pending reservation, through the reviewed M14B-2
    evaluator. The expected freeze hash and the ledger come only from this retained manifest;
    there is no parameter for either. Provenance is decided first (Repair 1, F-1): with HEAD at
    the frozen commit and a clean tree, C1-C4 are checked and a failure refuses with nothing
    recorded; a provenance failure is never refused here but decided by the M14B-2 evaluator,
    whose condition-6 refusal and STOP are one atomic publication."""
    state = loaded.state
    pending = state.pending()
    if pending is None or pending.stage is not QStage.RESERVED:
        raise QualificationRefused("only a fresh reservation is admitted, never an acceptance")
    pre = precheck(surface, frozen_commit=state.campaign_commit)
    if pre.family:
        raise QualificationRefused(f"C1-C4 are not QUALIFIED at HEAD: {', '.join(pre.family)}")
    decision = evaluate_qualification_admission(
        attempt_id=pending.attempt_id,
        unit=state.unit,
        qualification_anchor=state.freeze_sha256,  # retained, read back from disk
        campaign_dir=Path(campaign_dir),
        evidence=evidence,
        capacity_proofs=capacity_proofs,
        ledger_entries=state.ledger_entries(),
        now=now,
        campaign_state=campaign_state,
    )
    if pre.provenance and decision.accepted:
        # The surface observes a provenance failure that the admission evidence does not: two
        # observations of one fact disagree. Fail closed, recording nothing (the evaluator's
        # decision is never overridden, and no condition-6 refusal is fabricated).
        raise QualificationRefused(
            "the qualification surface and the admission evidence disagree on §9 provenance: "
            + ", ".join(pre.provenance)
        )
    seq = len(parse(loaded.raw))
    if decision.accepted:
        event = make_event(QEventKind.ACCEPTED, seq, at, attempt_id=pending.attempt_id)
        raw = _publish(loaded.manifest, loaded.raw, [event])
    else:
        refusal = make_event(
            QEventKind.REFUSED,
            seq,
            at,
            attempt_id=pending.attempt_id,
            check=decision.refusal_code.value,
        )
        reasons = [QStopReason(r.value) for r in decision.reasons]
        stop = make_event(
            QEventKind.STOPPED,
            seq + 1,
            at,
            reasons=[r.value for r in sorted(reasons, key=Q_STOP_ORDER.index)],
            trigger_seq=seq,
            detail=decision.detail(),  # the M14B-2 retained-detail rule
        )
        raw = _publish(loaded.manifest, loaded.raw, [refusal, stop])
    return QAdmission(decision, Loaded(loaded.qdir, raw, load(raw)))


def abandon(loaded: Loaded, *, at: str) -> Loaded:
    pending = loaded.state.pending()
    if pending is None or pending.stage not in (QStage.RESERVED, QStage.ACCEPTED):
        raise QualificationRefused("no reservation to abandon")
    return _append(loaded, QEventKind.ABANDONED, at, attempt_id=pending.attempt_id)


def start(loaded: Loaded, *, at: str) -> Loaded:
    pending = loaded.state.pending()
    if pending is None or pending.stage is not QStage.ACCEPTED:
        raise QualificationRefused("only an accepted admission starts an attempt")
    return _append(loaded, QEventKind.STARTED, at, attempt_id=pending.attempt_id)


def record_outcome(loaded: Loaded, *, at: str, **fields) -> Loaded:
    pending = loaded.state.pending()
    if pending is None or pending.stage is not QStage.STARTED:
        raise QualificationRefused("no started attempt to record an outcome for")
    return _append(loaded, QEventKind.OUTCOME, at, attempt_id=pending.attempt_id, **fields)


def record_accounting(
    loaded: Loaded, *, attempt_id: str, accounting: Accounting, cost_usd: str | None, at: str
) -> Loaded:
    return _append(
        loaded,
        QEventKind.ACCOUNTED,
        at,
        attempt_id=attempt_id,
        accounting=accounting.value,
        cost_usd=cost_usd,
    )


def _stop_detail(state: QualificationState, events: tuple[dict, ...], req: QRequiredStop) -> str:
    """A non-refusal qualification STOP's fixed detail: its reasons and trigger, plus the failed
    criteria's frozen names or the overrun code. Never a supplied value."""
    trigger = events[req.trigger_seq]
    reasons = ",".join(r.value for r in req.reasons)
    text = f"required STOP ({reasons}) at {trigger['kind']} {req.trigger_seq}"
    if trigger["kind"] == QEventKind.OUTCOME.value:
        if trigger["criteria"] is None:
            n = trigger["no_record"]
            text += f": no record ({n['reason']}, agent_stage_entered={n['agent_stage_entered']})"
        else:
            failed = [c.value for c in CRITERIA if not trigger["criteria"][c.value]]
            text += f": {trigger['status']}; criteria not met: {','.join(failed) or 'none'}"
    elif trigger["kind"] == QEventKind.ACCOUNTED.value:
        text += f": cost_overrun expected<={RESERVATION_USD}"
    return text[:MAX_DETAIL]


def record_required_stop(loaded: Loaded, *, at: str) -> Loaded:
    """Record the earliest required qualification STOP that is not an admission refusal's (a
    refusal's STOP is published with the refusal itself)."""
    state = loaded.state
    if not state.required_stops:
        raise QualificationRefused("no qualification STOP is required")
    req = state.required_stops[0]
    events = parse(loaded.raw)
    if events[req.trigger_seq]["kind"] == QEventKind.REFUSED.value:
        raise QualificationRefused("a refusal's STOP is published with the refusal (A19.5)")
    return _append(
        loaded,
        QEventKind.STOPPED,
        at,
        reasons=[r.value for r in req.reasons],
        trigger_seq=req.trigger_seq,
        detail=_stop_detail(state, events, req),
    )


def review(
    loaded: Loaded, *, stop_seq: int, disposition: ReviewDisposition, note: str | None, at: str
) -> Loaded:
    """The owner's review of one active qualification STOP (A15.2, A15.5, A19.1)."""
    if type(stop_seq) is not int or isinstance(stop_seq, bool):
        raise QualificationRefused("a review names one STOP by its event seq")
    if type(disposition) is not ReviewDisposition:
        raise QualificationRefused("a review's disposition is resume or terminate")
    try:
        return _append(
            loaded,
            QEventKind.REVIEW,
            at,
            stop_seq=stop_seq,
            disposition=disposition.value,
            note=note,
        )
    except QualificationError as exc:
        raise QualificationRefused(str(exc)) from None


def close(loaded: Loaded, *, at: str) -> Loaded:
    """Close the qualification on the basis its own log supports: `succeeded` only once the
    success authorizes campaign opening (every retained started attempt RECONCILED, no STOP, no
    termination, the cap not exhausted; Repair 1, F-2) and its reconciliation evidence is
    consistent with its accounting (NB-2); or `failed` after a termination with every STOP
    resolved."""
    state = loaded.state
    basis = state.close_basis_available()
    if basis is None:
        raise QualificationRefused(
            "the qualification log supports no close now: "
            + (", ".join(state.success_problems()) or "nothing to close")
        )
    if basis is QCloseBasis.SUCCEEDED:
        problems = reconciliation_problems(loaded)
        if problems:
            raise QualificationRefused(
                "the reconciliation evidence is inconsistent with the accounting: "
                + ", ".join(problems)
            )
    return _append(
        loaded,
        QEventKind.CLOSED,
        at,
        basis=basis.value,
        succeeded_attempt_id=state.succeeded_attempt if basis is QCloseBasis.SUCCEEDED else None,
        termination_review_seq=state.terminated_by if basis is QCloseBasis.FAILED else None,
    )
