"""Campaign state, reconstructed deterministically from the frozen schedule and the manifest
(decision 0047 §6, §7, §13; amendment A3, A4; clarifications A15, A16, A17). Pure: no I/O
except `append`.

**Lifecycle of one reservation.** `attempt_reserved` -> `admission_accepted` ->
`attempt_started` -> `attempt_outcome` (-> `attempt_accounted`). A reservation refused
(`admission_refused`) or abandoned (`reservation_abandoned`) before `attempt_started` is
permanent audit evidence but **not an experimental attempt** (A3): it consumes none of the unit's
three attempts, no same-cause count, no part of the 25-discard threshold, and neither side of the
discard rate. Only `attempt_started` makes an experimental attempt.

**Outcomes** (Phase A).
- `completed`: the first completed record of a unit is canonical whatever the agent did (§6.1).
  Agent-side outcomes (`invalid_output`, `no_action`, step or response-budget termination,
  `model_refusal`, envelope refusal, a rejected action) are completed records, never discards,
  and are never re-attempted. A completed record followed by `reset_verified = false` stays
  canonical; the cluster then needs a rebuild before anything else runs (§6.4).
- `discarded`: a record whose `discarded` is true, with a phase/cause pair the record taxonomy
  admits (manifest.PHASE_A_DISCARD_PAIRS). Re-attempt eligible (same unit, never another seed)
  when `pre_agent`, or `post_agent` with cause `provider_failure` (§6.2). Any other `post_agent`
  discard stops for owner review (Reading R1, stop condition 7).
- `no_record`: an admitted, started attempt without a record. Before the agent stage, with an
  R1-class reason, it is a discarded attempt and re-attempt eligible (A4). After the agent stage
  it is a distinct **non-discard** attempt (A15.1): an attempt, in the discard-rate denominator,
  never in the numerator, the 25-discard count or a same-cause count, reported separately, an
  immediate owner-review STOP (condition 7) and never re-attempted automatically. Any other
  pre-agent reason (A16.1: outside the R1 class) is likewise a permanent non-discard attempt and
  an immediate unit-specific owner-review STOP; a stub abort's STOP is the inherited immediate
  stop, never a second one.

**Discard accounting** (§6.6, A15.8): `discarded_attempts` = discarded records + R1 no-record
attempts; `attempts` = started attempts. Do-nothing counts are kept separately and never reach
Phase A's thresholds (§6.7, Reading R4). No later event ever changes an attempt's accounting.

**STOPs are events** (A15.2-A15.5). A qualifying event (an outcome or a rebuild) is evaluated
against the full retained cumulative history; every reason it meets is grouped in the one STOP it
requires, a `campaign_stopped` naming exactly those reasons, the triggering event and (for a
unit-specific STOP) the unit. Required STOPs are recorded in the order of their triggering events,
before anything else except accounting and rebuild evidence (A16.3). Conditions 5 and 6, which
only the control plane can know, are signalled the same way with no trigger. The STOP's `seq` is
its identity. Unresolved STOPs form a set: a later triggering event gets its own STOP even while
an earlier one is unresolved (A16.3), and each stays unresolved until exactly one later
`owner_review` resolves it with `resume` or `terminate`; one review resolves one STOP, in any
order, and no review resolves a future, resolved or second STOP. A `resume` resets nothing: the
next qualifying event is evaluated against the same cumulative counts and fires a new STOP if a
threshold is still met (A15.4). No reservation is valid while any STOP is required or unresolved.

**Unit dispositions** (A15.11). A STOP whose reasons include a unit-specific one leaves that unit
awaiting the owner. Its review must carry `leave_missing` (the unit is terminally missing: no
further attempt, no record, no population entry, still auditable) or `reattempt_same_unit`
(`resume` only, fewer than three attempts used; the exact same unit receives its next attempt
number at exactly the place an automatic same-unit re-attempt takes: the unit's own position,
before the schedule advances). A campaign-global STOP takes no unit disposition.

**Close** (A15.7). Normal completion: every planned position canonical or terminally missing, no
STOP required or active, no unit awaiting a disposition, no owner-authorized re-attempt pending.
Owner termination: after a valid `terminate`. Nothing else closes a campaign, and nothing that
implies further execution follows a termination (A17.2): the first `terminate` begins termination
disposition, after which every later review must be `terminate`, every other retained STOP still
needs its own one, and no reservation, outcome, rebuild (verified or failed) or new STOP is valid.
No STOP can be required but unrecorded when that first `terminate` is retained, because an owner
review is refused while any required STOP is unrecorded. A termination close needs no complete
schedule and may leave a rebuild obligation outstanding, truthfully undischarged.

**Rebuilds** (§6.4, §6.5 condition 4; A16.2, A16.3). One cumulative, cause-neutral history of
rebuild necessities, never reset, counted (as §6.5 condition 4 says) from the first Phase-A attempt,
that is the first `attempt_started` (A3): rebuild evidence before it is retained, and a failed one
still leaves its obligation and STOP, but it is never a condition-4 necessity. A retained outcome
with `reset_verified = false` or a retained `pre_agent`/`pre_run_dirty` discard makes a rebuild
necessary at that event: the obligation is outstanding, the necessity is counted, and condition 4 is
evaluated there, in that order. A verified `cluster_rebuilt` discharges an outstanding obligation
and is not counted again. A verified `cluster_rebuilt` with no outstanding obligation (an A8
credential refresh, or a quarantine rebuild whose triggering record could not be written) is itself
the first retained evidence of a necessity: counted once, there, with no obligation and no trigger
fabricated. A failed rebuild discharges nothing and requires the campaign-global halted-worker
owner-review STOP (§6.5); with no outstanding obligation it is itself the first evidence of a
necessity, counted there, whose obligation it leaves outstanding (A17.1). Retrying the rebuild for
the same obligation counts nothing new, and no rebuild, verified or failed, is accepted while a
failed rebuild's STOP is required or unresolved: only its retained `resume` permits another attempt
(A17.1). Otherwise rebuild evidence is accepted while STOPs are required or unresolved; a rebuild
never resolves a STOP and an owner review never discharges an obligation. No reservation (Phase A or
do-nothing) is valid while an obligation is outstanding.

**Final-campaign manifests** (0047 A18.2-A18.7). A manifest whose `campaign_opened` carries
`freeze_sha256` is anchored to the authoritative freeze, and only there do two narrow A18.7
extensions apply; a manifest without it reconstructs exactly as before A18:
- every `admission_refused` carries an M14B-2 refusal code (manifest.RefusalCode), and that
  refusal itself requires its campaign-global condition-5 and/or condition-6 STOP, with the
  refusal as its trigger (A18.6). The refusal is still no attempt (A3), and the STOP is retained
  before any owner review. A do-nothing refusal is condition 6 only (§9, §6.7 Reading R4);
- the first retained Phase-A cost evidence that proves an attempt's cost above the $0.25
  reservation (money.overrun_proven; a PARTIAL amount counts) requires one campaign-global
  condition-5 STOP at that `attempt_accounted` (A18.4, Reading R6); later accounting of the same
  attempt never requires another, and after termination disposition the evidence is retained
  with no STOP. Cost evidence is not retained while a reservation is unresolved, so a required
  STOP can always be recorded.

**Cluster instance** (§7.1). The opening event names the initial cluster instance, every
reservation names the instance it observed before launch, and only a verified `cluster_rebuilt`
changes it, always to a new one. A silent change is refused.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from safeops.experiment.campaign.manifest import (
    FREEZE_ANCHOR_FIELD,
    MAX_ATTEMPTS,
    R1_NO_RECORD_REASONS,
    REFUSAL_STOP_REASONS,
    SIGNALLED_STOPS,
    STOP_REASON_ORDER,
    UNIT_STOP_REASONS,
    Accounting,
    CloseBasis,
    EventKind,
    ManifestError,
    NoRecordReason,
    OutcomeStatus,
    RebuildResult,
    RefusalCode,
    ReviewDisposition,
    StopReason,
    UnitDisposition,
    parse_manifest,
    phase_a_discard_retryable,
    publish,
    serialize_event,
)
from safeops.experiment.campaign.money import overrun_proven
from safeops.experiment.campaign.schedule import (
    Position,
    Role,
    do_nothing_positions,
    phase_a_positions,
    schedule_sha256,
)

DISCARD_THRESHOLD = 25  # 0047 §6.5 condition 3: 10% of the 250 planned Phase-A units
SAME_CAUSE_LIMIT = 3  # condition 2
REBUILD_LIMIT = 2  # condition 4: the second rebuild necessity stops the campaign
# The record discard that itself makes a rebuild necessary (A16.2; 0022 §1; 0031 §8.5).
REBUILD_DISCARD = ("pre_agent", "pre_run_dirty")

# What may follow a STOP that is required but not yet recorded; what may follow while a STOP is
# unresolved; and what may follow an owner termination.
_WHILE_REQUIRED = frozenset(
    {EventKind.ATTEMPT_ACCOUNTED, EventKind.CAMPAIGN_STOPPED, EventKind.CLUSTER_REBUILT}
)
_WHILE_STOPPED = _WHILE_REQUIRED | {EventKind.OWNER_REVIEW}
_AFTER_TERMINATION = frozenset(
    {EventKind.ATTEMPT_ACCOUNTED, EventKind.OWNER_REVIEW, EventKind.CAMPAIGN_CLOSED}
)


class StateError(ManifestError):
    """The log is not a consistent campaign history."""


class Stage(StrEnum):
    RESERVED = "reserved"
    ADMISSION_ACCEPTED = "admission_accepted"
    ADMISSION_REFUSED = "admission_refused"
    ABANDONED = "abandoned"
    STARTED = "started"
    FINISHED = "finished"  # an outcome is recorded


PENDING_STAGES = frozenset({Stage.RESERVED, Stage.ADMISSION_ACCEPTED, Stage.STARTED})


class Disposition(StrEnum):
    """What an attempt's outcome means under the frozen rules."""

    CANONICAL = "canonical"
    RETRYABLE_DISCARD = "retryable_discard"  # counts as discarded; same unit may re-attempt
    STOP_DISCARD = "stop_discard"  # counts as discarded; stops for owner review
    STOP_NO_RECORD = "stop_no_record"  # an attempt, not a discard; stops for owner review


class Authorization(StrEnum):
    """Why a unit may receive its next attempt. The placement is the same for all three."""

    FIRST = "first"  # the unit's first attempt
    AUTOMATIC = "automatic"  # the frozen D4/A4 re-attempt rules (§6.2)
    OWNER_REVIEW = "owner_review"  # a retained resume + reattempt_same_unit (A15.11)


@dataclass
class Reservation:
    reservation_id: str
    seq: int
    role: Role
    position: int
    unit: tuple
    attempt_number: int
    run_id: str
    cluster_instance: str
    stage: Stage = Stage.RESERVED
    outcome: dict | None = None
    disposition: Disposition | None = None
    cause_key: tuple[str, str] | None = None
    accounting: Accounting | None = None
    cost_usd: str | None = None
    authorized_by: int | None = None  # the owner review's seq, for an owner-authorized attempt
    overrun_seq: int | None = None  # the accounting that first proved cost > $0.25 (A18.4)


@dataclass
class RoleCounts:
    attempts: int = 0  # started attempts (A3: never a refused or abandoned reservation)
    discarded_attempts: int = 0  # discarded records + R1 no-record attempts (A4)
    canonical: int = 0
    owner_review_no_record: int = 0  # every non-discard no-record attempt
    post_agent_no_record: int = 0  # of which after the agent stage (A15.1)
    refused_reservations: int = 0
    abandoned_reservations: int = 0
    by_cause: Counter = field(default_factory=Counter)


@dataclass
class Stop:
    """One retained STOP. `seq` (its campaign_stopped event's) is its identity."""

    seq: int
    reasons: tuple[StopReason, ...]
    trigger_seq: int | None
    unit: tuple[Role, int] | None  # a unit-specific STOP's (role, position)
    resolved_by: int | None = None  # the owner review's seq
    disposition: ReviewDisposition | None = None
    unit_disposition: UnitDisposition | None = None


class NecessitySource(StrEnum):
    """A16.3's two exclusive counting paths."""

    RETAINED_TRIGGER = "retained_trigger"  # a retained outcome made the rebuild necessary
    REBUILD_EVIDENCE = "rebuild_evidence"  # a cluster_rebuilt with no outstanding obligation


@dataclass
class RebuildNecessity:
    """One entry of the cumulative rebuild-necessity history, counted once, at `seq`."""

    seq: int  # the event that is its first retained evidence
    number: int  # its place in the cumulative history: 1, 2, ...
    source: NecessitySource
    reservation_id: str | None  # the retained attempt it names, if any (never fabricated)
    rebuilt_by: int | None = None  # the verified cluster_rebuilt that satisfied it
    counted: bool = True  # False: before the first started Phase-A attempt (number 0)


@dataclass(frozen=True)
class RequiredStop:
    """A STOP a qualifying event requires, not yet recorded."""

    reasons: tuple[StopReason, ...]
    trigger_seq: int
    unit: tuple[Role, int] | None


class Action(StrEnum):
    RESOLVE_PENDING = "resolve_pending"
    RECORD_STOP = "record_stop"  # a qualifying event requires a campaign_stopped event
    STOPPED = "stopped"  # a STOP is active: only its owner review proceeds
    REBUILD_REQUIRED = "rebuild_required"
    RESERVE = "reserve"
    CLOSE = "close"
    CLOSED = "closed"


class UnitStatus(StrEnum):
    COMPLETE = "complete"
    NOT_STARTED = "not_started"
    REATTEMPT_ALLOWED = "reattempt_allowed"
    OWNER_REVIEW = "owner_review"  # awaiting the owner's unit disposition
    REATTEMPT_AUTHORIZED = "reattempt_authorized"  # resume + reattempt_same_unit, not yet run
    TERMINALLY_MISSING = "terminally_missing"
    IN_FLIGHT = "in_flight"


@dataclass(frozen=True)
class Next:
    action: Action
    position: Position | None = None
    attempt_number: int | None = None
    reservation_id: str | None = None
    run_id: str | None = None
    stops: tuple[StopReason, ...] = ()
    stop_seq: int | None = None
    authorization: Authorization | None = None


class CampaignState:
    """The reconstruction. Build it with `reconstruct`; never mutate it from outside."""

    def __init__(self, qualification_run_ids: frozenset[str]) -> None:
        self.plan = {Role.PHASE_A: phase_a_positions(), Role.DO_NOTHING: do_nothing_positions()}
        self.qualification_run_ids = qualification_run_ids
        self.opened: dict | None = None
        self.freeze_sha256: str | None = None  # the final-campaign freeze anchor (A18.2)
        self.closed: dict | None = None
        self.reservations: dict[str, Reservation] = {}
        self.order: list[str] = []
        self.run_ids: set[str] = set()
        self.canonical: dict[tuple[Role, int], str] = {}  # (role, position) -> reservation id
        self.started: Counter = Counter()  # (role, position) -> started attempts
        self.last_started: dict[tuple[Role, int], str] = {}  # -> latest started reservation
        self.counts = {Role.PHASE_A: RoleCounts(), Role.DO_NOTHING: RoleCounts()}
        self.rebuild_events: list[tuple[int, RebuildResult]] = []  # every cluster_rebuilt
        self.necessities: list[RebuildNecessity] = []  # cumulative, cause-neutral (A16.3)
        self.uncounted_rebuilds: list[RebuildNecessity] = []  # before condition 4's window
        self.obligation: RebuildNecessity | None = None  # outstanding: no reservation (A16.2)
        self.cluster_instance: str | None = None  # the current verified instance
        self.cluster_instances: list[tuple[int, str]] = []  # (seq, instance), in order
        self.exhausted: set[tuple[Role, int]] = set()  # 3 attempts, none completed
        self.stop_history: list[Stop] = []
        self.stops_by_seq: dict[int, Stop] = {}
        self.required_stops: list[RequiredStop] = []  # in triggering-event order
        self._unresolved_stops: dict[int, Stop] = {}  # seq -> STOP, in seq order
        self.reviews: list[dict] = []
        self.awaiting: set[tuple[Role, int]] = set()  # units awaiting the owner's disposition
        self.authorized: dict[tuple[Role, int], int] = {}  # -> the authorizing review's seq
        self.terminally_missing: dict[tuple[Role, int], int] = {}  # -> the review's seq
        self.terminated_by: int | None = None  # the terminate review's seq
        self._pending_id: str | None = None
        self._next = {Role.PHASE_A: 0, Role.DO_NOTHING: 0}  # resolved positions are a prefix

    # --- queries ---------------------------------------------------------------------------

    @property
    def anchored(self) -> bool:
        """A final-campaign manifest: its campaign_opened carries the freeze anchor (A18.2)."""
        return self.freeze_sha256 is not None

    @property
    def phase_a_attempt_started(self) -> bool:
        """Whether the first Phase-A `attempt_started` is retained (A8, A18.3's boundary)."""
        return self.counts[Role.PHASE_A].attempts > 0

    @property
    def required_stop(self) -> RequiredStop | None:
        """The required STOP to be recorded next (the earliest trigger), or None."""
        return self.required_stops[0] if self.required_stops else None

    @property
    def unresolved_stops(self) -> tuple[Stop, ...]:
        """Every recorded STOP not yet resolved by its owner review, in seq order."""
        return tuple(self._unresolved_stops.values())

    @property
    def stops(self) -> tuple[StopReason, ...]:
        """Every reason of every STOP required or unresolved now (empty if none)."""
        reasons = {x for r in self.required_stops for x in r.reasons}
        reasons |= {x for stop in self._unresolved_stops.values() for x in stop.reasons}
        return tuple(sorted(reasons, key=STOP_REASON_ORDER.index))

    def stopped(self) -> bool:
        return bool(self.required_stops or self._unresolved_stops)

    @property
    def rebuild_required(self) -> bool:
        """A rebuild obligation is outstanding (A16.2)."""
        return self.obligation is not None

    @property
    def rebuild_necessity_count(self) -> int:
        """The cumulative condition-4 count (A16.3): never reset, never cause-specific."""
        return len(self.necessities)

    def pending(self) -> Reservation | None:
        return None if self._pending_id is None else self.reservations[self._pending_id]

    def next_position(self, role: Role) -> Position | None:
        i = self._next[role]
        return self.plan[role][i] if i < len(self.plan[role]) else None

    def phase_a_complete(self) -> bool:
        return self.next_position(Role.PHASE_A) is None

    def canonical_reservation(self, role: Role, position: int) -> Reservation | None:
        rid = self.canonical.get((role, position))
        return None if rid is None else self.reservations[rid]

    def missing(self, role: Role) -> list[int]:
        """Planned positions with no canonical record (terminally missing or unresolved)."""
        return [p.position for p in self.plan[role] if (role, p.position) not in self.canonical]

    def terminally_missing_positions(self, role: Role) -> list[int]:
        return [
            p.position for p in self.plan[role] if (role, p.position) in self.terminally_missing
        ]

    def unresolved(self, role: Role) -> list[int]:
        """Planned positions neither canonical nor terminally missing."""
        return [
            p.position
            for p in self.plan[role]
            if (role, p.position) not in self.canonical
            and (role, p.position) not in self.terminally_missing
        ]

    def _authorization(self, key: tuple[Role, int]) -> Authorization | None:
        """Why the unit at `key` may receive its next attempt, or None if it may not."""
        if key in self.canonical or key in self.terminally_missing or key in self.awaiting:
            return None
        if key in self.authorized:
            return Authorization.OWNER_REVIEW
        if self.started[key] == 0:
            return Authorization.FIRST
        last = self.reservations[self.last_started[key]]
        if last.disposition is Disposition.RETRYABLE_DISCARD and self.started[key] < MAX_ATTEMPTS:
            return Authorization.AUTOMATIC
        return None

    def unit_status(self, role: Role, position: int) -> UnitStatus:
        key = (role, position)
        if key in self.canonical:
            return UnitStatus.COMPLETE
        if key in self.terminally_missing:
            return UnitStatus.TERMINALLY_MISSING
        pending = self.pending()
        if pending is not None and (pending.role, pending.position) == key:
            return UnitStatus.IN_FLIGHT
        source = self._authorization(key)
        if source is Authorization.OWNER_REVIEW:
            return UnitStatus.REATTEMPT_AUTHORIZED
        if source is Authorization.AUTOMATIC:
            return UnitStatus.REATTEMPT_ALLOWED
        if source is Authorization.FIRST:
            return UnitStatus.NOT_STARTED
        return UnitStatus.OWNER_REVIEW

    def next(self) -> Next:
        """What a later orchestrator may do next. It never chooses another unit or seed."""
        if self.closed is not None:
            return Next(Action.CLOSED)
        pending = self.pending()
        if pending is not None:
            return Next(
                Action.RESOLVE_PENDING,
                reservation_id=pending.reservation_id,
                run_id=pending.run_id,
            )
        if self.required_stops:
            return Next(Action.RECORD_STOP, stops=self.required_stops[0].reasons)
        unresolved = self.unresolved_stops
        halted = self._failed_rebuild_under_review() is not None  # its review comes first (A17.1)
        if self.obligation is not None and self.terminated_by is None and not halted:
            return Next(Action.REBUILD_REQUIRED)  # the lifecycle rebuilds before any review
        if unresolved:
            return Next(Action.STOPPED, stops=unresolved[0].reasons, stop_seq=unresolved[0].seq)
        if self.terminated_by is not None:
            return Next(Action.CLOSE)
        if self.obligation is not None:
            return Next(Action.REBUILD_REQUIRED)
        for role in (Role.PHASE_A, Role.DO_NOTHING):
            p = self.next_position(role)
            if p is not None:
                key = (role, p.position)
                return Next(
                    Action.RESERVE,
                    position=p,
                    attempt_number=self.started[key] + 1,
                    authorization=self._authorization(key),
                )
        return Next(Action.CLOSE)

    def discard_report(self, role: Role) -> dict:
        c = self.counts[role]
        return {
            "role": role.value,
            "attempts": c.attempts,
            "discarded_attempts": c.discarded_attempts,
            "discard_rate": None if c.attempts == 0 else c.discarded_attempts / c.attempts,
            "owner_review_no_record_attempts": c.owner_review_no_record,
            "post_agent_no_record_attempts": c.post_agent_no_record,
            "canonical": c.canonical,
            "planned": len(self.plan[role]),
            "missing_positions": self.missing(role),
            "terminally_missing_positions": self.terminally_missing_positions(role),
            "unresolved_positions": self.unresolved(role),
            "units_needing_a_discard": sorted(
                {
                    r.position
                    for r in self.reservations.values()
                    if r.role is role
                    and r.disposition
                    in (
                        Disposition.RETRYABLE_DISCARD,
                        Disposition.STOP_DISCARD,
                    )
                }
            ),
            "by_cause": {f"{k[0]}/{k[1]}": v for k, v in sorted(c.by_cause.items())},
            "refused_reservations_not_attempts": c.refused_reservations,
            "abandoned_reservations_not_attempts": c.abandoned_reservations,
        }

    # --- the fold --------------------------------------------------------------------------

    def _get(self, e: dict) -> Reservation:
        r = self.reservations.get(e["reservation_id"])
        if r is None:
            raise StateError(f"event {e['seq']}: unknown reservation {e['reservation_id']}")
        return r

    def _move(self, e: dict, frm: frozenset[Stage], to: Stage) -> Reservation:
        r = self._get(e)
        if r.stage not in frm:
            raise StateError(
                f"event {e['seq']}: {e['kind']} for reservation {r.reservation_id} in stage"
                f" {r.stage.value}"
            )
        r.stage = to
        if to not in PENDING_STAGES:
            self._pending_id = None
        return r

    def _advance(self, role: Role) -> None:
        """Move past every resolved position: resolved positions are a prefix of the plan."""
        while (p := self.next_position(role)) is not None and (
            (role, p.position) in self.canonical or (role, p.position) in self.terminally_missing
        ):
            self._next[role] += 1

    def _reserve(self, e: dict) -> None:
        seq = e["seq"]  # a required or active STOP is refused before this (apply)
        if self.pending() is not None:
            raise StateError(f"event {seq}: a reservation while another is unresolved")
        if self.obligation is not None:
            raise StateError(
                f"event {seq}: a reservation before the required rebuild (the rebuild obligation"
                f" from event {self.obligation.seq} is outstanding)"
            )
        if (e["campaign_commit"], e["model_id"]) != (
            self.opened["campaign_commit"],
            self.opened["model_id"],
        ):
            raise StateError(f"event {seq}: campaign commit or model differs from campaign_opened")
        if e["cluster_instance"] != self.cluster_instance:
            raise StateError(
                f"event {seq}: observed cluster instance {e['cluster_instance']}, but the log's"
                f" current instance is {self.cluster_instance}: an instance changes only by a"
                " recorded verified rebuild"
            )
        if e["reservation_id"] in self.reservations:
            raise StateError(f"event {seq}: reservation {e['reservation_id']} is reused")
        if e["run_id"] in self.run_ids:
            raise StateError(f"event {seq}: run id {e['run_id']} is reused")
        if e["run_id"] in self.qualification_run_ids:
            raise StateError(f"event {seq}: run id {e['run_id']} is a qualification run")
        role = Role(e["role"])
        if role is Role.DO_NOTHING and not self.phase_a_complete():
            raise StateError(f"event {seq}: a do-nothing reservation before Phase A is complete")
        expected = self.next_position(role)
        if expected is None:
            raise StateError(f"event {seq}: every {role.value} position is already resolved")
        unit = (e["fault_id"], e["fault_seed"], e["trial_index"])
        if e["position"] != expected.position or unit != expected.unit:
            raise StateError(
                f"event {seq}: reserves {role.value} position {e['position']} {unit}; the frozen"
                f" schedule's next unresolved position is {expected.position} {expected.unit}"
            )
        key = (role, expected.position)
        if self._authorization(key) is None:
            raise StateError(
                f"event {seq}: {unit} has no automatic re-attempt and no owner authorization"
            )
        attempt = self.started[key] + 1
        if e["attempt_number"] != attempt:
            raise StateError(
                f"event {seq}: attempt_number {e['attempt_number']}, expected {attempt}"
            )
        r = Reservation(
            e["reservation_id"],
            seq,
            role,
            expected.position,
            unit,
            attempt,
            e["run_id"],
            e["cluster_instance"],
        )
        self.reservations[r.reservation_id] = r
        self.order.append(r.reservation_id)
        self.run_ids.add(r.run_id)
        self._pending_id = r.reservation_id

    def _start(self, e: dict) -> None:
        seq = e["seq"]
        r = self._move(e, frozenset({Stage.ADMISSION_ACCEPTED}), Stage.STARTED)
        key = (r.role, r.position)
        if self.started[key] >= MAX_ATTEMPTS:
            raise StateError(f"event {seq}: a fourth attempt of {r.unit}")
        self.started[key] += 1
        self.last_started[key] = r.reservation_id
        self.counts[r.role].attempts += 1
        if key in self.authorized:  # the owner's authorization is consumed by this attempt
            r.authorized_by = self.authorized.pop(key)

    def _outcome(self, e: dict) -> None:
        seq = e["seq"]
        r = self._move(e, frozenset({Stage.STARTED}), Stage.FINISHED)
        status = OutcomeStatus(e["status"])
        key = (r.role, r.position)
        counts = self.counts[r.role]
        reasons: list[StopReason] = []
        if e["record_path"] is not None:
            if r.role is Role.PHASE_A and e["record_path"] != f"runs/{r.run_id}.json":
                raise StateError(f"event {seq}: a Phase-A record must be runs/{r.run_id}.json")
            if r.role is Role.DO_NOTHING and e["record_path"].split("/")[0] == "runs":
                raise StateError(f"event {seq}: a do-nothing record never lives under runs/")
        if status is OutcomeStatus.COMPLETED:
            if key in self.canonical:
                raise StateError(f"event {seq}: a second canonical result for {r.unit}")
            if self.next_position(r.role).position != r.position:
                raise StateError(f"event {seq}: canonical results must follow the schedule")
            self.canonical[key] = r.reservation_id
            self._next[r.role] += 1
            r.disposition = Disposition.CANONICAL
            counts.canonical += 1
        elif status is OutcomeStatus.DISCARDED:
            phase, cause = e["discard"]["phase"], e["discard"]["cause"]
            if r.role is Role.PHASE_A:
                try:
                    retry = phase_a_discard_retryable(phase, cause)
                except ManifestError as exc:
                    raise StateError(
                        f"event {seq}: {exc}; an agent outcome is a completed result, never a"
                        " discard"
                    ) from exc
                if phase == "pre_agent" and e["reset_verified"] is not None:
                    raise StateError(
                        f"event {seq}: a pre-agent discard runs no post-run reset, so"
                        " reset_verified is null"
                    )
                if phase == "post_agent" and e["reset_verified"] is None:
                    raise StateError(
                        f"event {seq}: a post-agent discard is cleaned up first, so"
                        " reset_verified is set"
                    )
            else:
                retry = True  # 0047 §6.7, amendment A6: only a discardable failure is a discard
            r.cause_key = (phase, cause)
            counts.discarded_attempts += 1
            counts.by_cause[r.cause_key] += 1
            if retry:
                r.disposition = Disposition.RETRYABLE_DISCARD
            else:
                r.disposition = Disposition.STOP_DISCARD
                reasons.append(StopReason.POST_AGENT_UNRETRYABLE)
        else:
            reason = NoRecordReason(e["no_record"]["reason"])
            entered = e["no_record"]["agent_stage_entered"]
            if entered and r.role is Role.DO_NOTHING:
                raise StateError(f"event {seq}: a do-nothing attempt has no agent stage")
            if not entered and reason in R1_NO_RECORD_REASONS:
                r.cause_key = ("no_record", reason.value)
                r.disposition = Disposition.RETRYABLE_DISCARD
                counts.discarded_attempts += 1
                counts.by_cause[r.cause_key] += 1
            else:
                r.disposition = Disposition.STOP_NO_RECORD
                counts.owner_review_no_record += 1
                if entered:
                    counts.post_agent_no_record += 1
                    reasons.append(StopReason.POST_AGENT_UNRETRYABLE)
                if reason is NoRecordReason.STUB_ABORT:
                    reasons.append(StopReason.STUB_ABORT)
                elif not entered:
                    reasons.append(StopReason.NO_RECORD_OWNER_REVIEW)
        if status is not OutcomeStatus.COMPLETED and self.started[key] >= MAX_ATTEMPTS:
            self.exhausted.add(key)
            reasons.append(
                StopReason.ATTEMPTS_EXHAUSTED
                if r.role is Role.PHASE_A
                else StopReason.DO_NOTHING_ATTEMPTS_EXHAUSTED
            )
        if r.cause_key is not None:  # a counted discard: the cumulative thresholds (A15.4)
            if counts.by_cause[r.cause_key] >= SAME_CAUSE_LIMIT:
                reasons.append(
                    StopReason.SAME_CAUSE_REPEATED
                    if r.role is Role.PHASE_A
                    else StopReason.DO_NOTHING_SAME_CAUSE_REPEATED
                )
            if r.role is Role.PHASE_A and counts.discarded_attempts >= DISCARD_THRESHOLD:
                reasons.append(StopReason.DISCARD_THRESHOLD)
        if e["reset_verified"] is False or r.cause_key == REBUILD_DISCARD:
            reasons += self._necessity(
                seq, NecessitySource.RETAINED_TRIGGER, r.reservation_id, outstanding=True
            )
        r.outcome = e
        if reasons:
            unit_specific = any(x in UNIT_STOP_REASONS for x in reasons)
            if unit_specific:
                self.awaiting.add(key)
            self._require(reasons, seq, key if unit_specific else None)

    def _accounted(self, e: dict) -> None:
        seq = e["seq"]
        r = self._get(e)
        if r.role is not Role.PHASE_A:
            raise StateError(f"event {seq}: a do-nothing attempt has no provider accounting")
        if r.stage is not Stage.FINISHED:
            raise StateError(f"event {seq}: accounting before the attempt's outcome")
        if r.accounting not in (None, Accounting.UNRECONCILED):
            raise StateError(f"event {seq}: the attempt's accounting is already final")
        if self.anchored and self.pending() is not None:
            raise StateError(
                f"event {seq}: cost evidence while reservation {self._pending_id} is unresolved;"
                " a final-campaign STOP it may require must be recordable (A18.4)"
            )
        r.accounting = Accounting(e["accounting"])
        r.cost_usd = e["cost_usd"]
        if (
            self.anchored
            and r.overrun_seq is None
            and r.cost_usd is not None
            and overrun_proven(r.cost_usd)
        ):
            r.overrun_seq = seq  # the first proof only: one overrun STOP per attempt (A18.4)
            if self.terminated_by is None:  # after termination: retained, no STOP (A17.2)
                self._require([StopReason.ADMISSION_OR_BUDGET], seq, None)

    def _refusal_stop(self, e: dict, r: Reservation) -> None:
        """A final-campaign refusal's own STOP requirement (A18.6). Never called for a historical
        refusal, which keeps no STOP meaning, retroactively or otherwise (A18.7)."""
        seq = e["seq"]
        try:
            code = RefusalCode(e["check"])
        except ValueError:
            raise StateError(
                f"event {seq}: a final-campaign admission refusal must carry an M14B-2 refusal"
                f" code ({', '.join(c.value for c in RefusalCode)}), not {e['check']!r}"
            ) from None
        reasons = REFUSAL_STOP_REASONS[code]
        if r.role is Role.DO_NOTHING and StopReason.ADMISSION_OR_BUDGET in reasons:
            raise StateError(
                f"event {seq}: a do-nothing admission has no §12 budget gate; only condition 6"
                " applies to it (§9, §6.7 Reading R4)"
            )
        self._require(list(reasons), seq, None)  # campaign-global: the refused unit stays next

    def _require(self, reasons: list[StopReason], seq: int, unit: tuple[Role, int] | None) -> None:
        """The one STOP event `seq` requires, grouping every reason it meets (A16.3)."""
        self.required_stops.append(
            RequiredStop(tuple(sorted(set(reasons), key=STOP_REASON_ORDER.index)), seq, unit)
        )

    def _necessity(
        self, seq: int, source: NecessitySource, reservation_id: str | None, *, outstanding: bool
    ) -> list[StopReason]:
        """A new rebuild necessity at `seq`, in A16.3's order: the obligation (if any) becomes
        outstanding, the necessity enters the cumulative history, then condition 4 is evaluated
        against that history. Returns the condition-4 reason if it fires."""
        counted = self.counts[Role.PHASE_A].attempts > 0  # §6.5 condition 4's window (see below)
        number = len(self.necessities) + 1 if counted else 0
        necessity = RebuildNecessity(seq, number, source, reservation_id, counted=counted)
        if outstanding:
            self.obligation = necessity
        else:
            necessity.rebuilt_by = seq  # the verified rebuild that is its own evidence
        if not counted:
            # §6.5 condition 4 counts "from the first Phase-A attempt through the end of the
            # do-nothing block", an attempt being an admitted, started reservation (A3); A16.3
            # leaves that window unchanged. Rebuild evidence before the first started Phase-A
            # attempt (only a rebuild can precede it) is retained, and a failed one still leaves
            # its obligation and its STOP (A17.1), but it never enters the condition-4 history.
            self.uncounted_rebuilds.append(necessity)
            return []
        self.necessities.append(necessity)
        if self.rebuild_necessity_count >= REBUILD_LIMIT:
            return [StopReason.SECOND_REBUILD]
        return []

    def _failed_rebuild_under_review(self) -> int | None:
        """The failed rebuild whose STOP is still required or unresolved, or None (A17.1). Derived
        from retained evidence only: a STOP belongs to a failed rebuild exactly when that failed
        cluster_rebuilt is its trigger. Every such failed rebuild concerns the outstanding
        obligation: a failed rebuild always leaves one (A16.2, A17.1), and only a verified rebuild,
        refused until that review, discharges it."""
        failed = {s for s, result in self.rebuild_events if result is RebuildResult.FAILED}
        triggers = [x.trigger_seq for x in self.required_stops]
        triggers += [x.trigger_seq for x in self._unresolved_stops.values()]
        return next((t for t in triggers if t in failed), None)

    def _rebuilt(self, e: dict) -> None:
        seq = e["seq"]
        if self.pending() is not None:
            raise StateError(
                f"event {seq}: a rebuild while an attempt or reservation is unresolved"
            )
        failed = self._failed_rebuild_under_review()
        if failed is not None:  # A17.1: a failed rebuild is never retried without owner review
            raise StateError(
                f"event {seq}: a rebuild retry before the owner review of the failed rebuild at"
                f" event {failed}; only a retained resume of its STOP permits another attempt"
            )
        trigger = e["trigger_reservation_id"]
        if trigger is not None:
            if trigger not in self.reservations:
                raise StateError(f"event {seq}: unknown trigger reservation {trigger}")
            for n in self.necessities + self.uncounted_rebuilds:  # never a satisfied necessity
                if n.reservation_id == trigger and n is not self.obligation:
                    raise StateError(
                        f"event {seq}: reservation {trigger}'s rebuild necessity (event {n.seq})"
                        f" was already satisfied by the rebuild at event {n.rebuilt_by}"
                    )
            o = self.obligation
            if o is not None and o.reservation_id not in (None, trigger):
                raise StateError(
                    f"event {seq}: names trigger {trigger}, but the outstanding obligation is"
                    f" reservation {o.reservation_id}'s"
                )
        result = RebuildResult(e["result"])
        self.rebuild_events.append((seq, result))
        reasons: list[StopReason] = []
        if result is RebuildResult.FAILED:
            reasons.append(StopReason.QUARANTINE_REBUILD_FAILED)  # a halted worker (§6.5)
            if self.obligation is None:  # the first retained evidence of a necessity (A16.3)
                reasons += self._necessity(
                    seq, NecessitySource.REBUILD_EVIDENCE, trigger, outstanding=True
                )
            # else: the same obligation, retried; it discharges nothing and is not re-counted
        else:
            if e["cluster_instance"] == self.cluster_instance:
                raise StateError(
                    f"event {seq}: a verified rebuild names the unchanged instance"
                    f" {self.cluster_instance}; a rebuild is a new instance"
                )
            self.cluster_instance = e["cluster_instance"]
            self.cluster_instances.append((seq, self.cluster_instance))
            if self.obligation is not None:  # path 1: discharge, never count again
                self.obligation.rebuilt_by = seq
                self.obligation = None
            else:  # path 2: no outstanding obligation; counted once, here
                reasons += self._necessity(
                    seq, NecessitySource.REBUILD_EVIDENCE, trigger, outstanding=False
                )
        if reasons:
            self._require(reasons, seq, None)

    def _stopped(self, e: dict) -> None:
        seq = e["seq"]
        if self.pending() is not None:
            raise StateError(f"event {seq}: a STOP while a reservation is unresolved")
        reasons = tuple(StopReason(x) for x in e["reasons"])
        unit = None if e["role"] is None else (Role(e["role"]), e["position"])
        stated = (reasons, e["trigger_seq"], unit)
        if self.required_stops:
            req = self.required_stops[0]  # recorded in the order of their triggering events
            if stated != (req.reasons, req.trigger_seq, req.unit):
                raise StateError(
                    f"event {seq}: records STOP {stated}; event {req.trigger_seq} requires"
                    f" {(req.reasons, req.trigger_seq, req.unit)}"
                )
            self.required_stops.pop(0)
        elif (
            not set(reasons) <= SIGNALLED_STOPS or e["trigger_seq"] is not None or unit is not None
        ):
            raise StateError(
                f"event {seq}: records stop {[x.value for x in reasons]}, which the log does not"
                " support"
            )
        stop = Stop(seq, reasons, e["trigger_seq"], unit)
        self.stop_history.append(stop)
        self.stops_by_seq[seq] = stop
        self._unresolved_stops[seq] = stop

    def _review(self, e: dict) -> None:
        seq = e["seq"]
        ref = e["stop_seq"]
        if ref >= seq:
            raise StateError(f"event {seq}: an owner review references future event {ref}")
        if not self._unresolved_stops:
            raise StateError(f"event {seq}: an owner review while no STOP is active")
        stop = self.stops_by_seq.get(ref)
        if stop is None:
            raise StateError(f"event {seq}: an owner review references event {ref}, not a STOP")
        if stop.resolved_by is not None:
            raise StateError(
                f"event {seq}: STOP {ref} is already resolved by owner review {stop.resolved_by}"
            )
        disposition = ReviewDisposition(e["disposition"])
        if self.terminated_by is not None and disposition is not ReviewDisposition.TERMINATE:
            raise StateError(
                f"event {seq}: the owner terminated the campaign at event {self.terminated_by};"
                f" STOP {ref} can only be resolved with terminate"
            )
        ud = e["unit_disposition"]
        ud = None if ud is None else UnitDisposition(ud)
        if stop.unit is None:
            if ud is not None:
                raise StateError(
                    f"event {seq}: STOP {ref} is campaign-global; it takes no unit disposition"
                )
        else:
            if ud is None:
                raise StateError(
                    f"event {seq}: STOP {ref} leaves unit {stop.unit} without a canonical record;"
                    " its review needs a unit disposition"
                )
            if ud is UnitDisposition.REATTEMPT_SAME_UNIT:
                if disposition is ReviewDisposition.TERMINATE:
                    raise StateError(f"event {seq}: terminate cannot authorize reattempt_same_unit")
                if self.started[stop.unit] >= MAX_ATTEMPTS:
                    raise StateError(
                        f"event {seq}: unit {stop.unit} has used all {MAX_ATTEMPTS} attempts;"
                        " only leave_missing is possible"
                    )
        stop.resolved_by = seq
        stop.disposition = disposition
        stop.unit_disposition = ud
        del self._unresolved_stops[ref]  # this one STOP only (A15.5)
        self.reviews.append(e)
        if stop.unit is not None:
            self.awaiting.discard(stop.unit)
            if ud is UnitDisposition.LEAVE_MISSING:
                self.terminally_missing[stop.unit] = seq
                self._advance(stop.unit[0])
            else:
                self.authorized[stop.unit] = seq
        if disposition is ReviewDisposition.TERMINATE and self.terminated_by is None:
            self.terminated_by = seq

    def _close(self, e: dict) -> None:
        seq = e["seq"]
        pending = self.pending()
        if pending is not None:
            raise StateError(
                f"event {seq}: close while reservation {pending.reservation_id} is unresolved"
            )
        if self.terminated_by is not None:  # a required or active STOP is refused in apply
            basis = CloseBasis.OWNER_TERMINATION
        else:
            basis = CloseBasis.NORMAL_COMPLETION
            if self.obligation is not None:
                raise StateError(
                    f"event {seq}: close while the rebuild obligation from event"
                    f" {self.obligation.seq} is outstanding"
                )
            if self.authorized:
                raise StateError(
                    f"event {seq}: close while a reattempt_same_unit authorization is pending"
                    f" for {sorted(self.authorized.values())}"
                )
            open_positions = {role.value: self.unresolved(role) for role in Role}
            if any(open_positions.values()):
                raise StateError(
                    f"event {seq}: close of an incomplete schedule ({open_positions} unresolved);"
                    " a campaign closes only by normal completion or after an owner termination"
                )
        expected = {"basis": basis.value, "termination_review_seq": self.terminated_by}
        for role, name in ((Role.PHASE_A, "phase_a"), (Role.DO_NOTHING, "do_nothing")):
            expected[f"{name}_canonical"] = self.counts[role].canonical
            expected[f"{name}_terminally_missing"] = self.terminally_missing_positions(role)
            expected[f"{name}_unresolved"] = self.unresolved(role)
        stated = {k: e[k] for k in expected}
        if stated != expected:
            raise StateError(f"event {seq}: close states {stated}, the log shows {expected}")
        self.closed = e

    def apply(self, e: dict) -> None:
        kind = EventKind(e["kind"])
        seq = e["seq"]
        if self.closed is not None:
            raise StateError(f"event {seq}: {kind.value} after campaign_closed")
        if self.opened is None:
            if kind is not EventKind.CAMPAIGN_OPENED:
                raise StateError(f"event {seq}: the manifest must begin with campaign_opened")
            for role, name in (
                (Role.PHASE_A, "phase_a_schedule_sha256"),
                (Role.DO_NOTHING, "do_nothing_schedule_sha256"),
            ):
                if e[name] != schedule_sha256(role):
                    raise StateError(f"event {seq}: {name} is not the frozen schedule's hash")
            self.opened = e
            self.freeze_sha256 = e.get(FREEZE_ANCHOR_FIELD)
            self.cluster_instance = e["cluster_instance"]
            self.cluster_instances.append((seq, self.cluster_instance))
            return
        if kind is EventKind.CAMPAIGN_OPENED:
            raise StateError(f"event {seq}: a second campaign_opened")
        if self.terminated_by is not None and (
            kind not in _AFTER_TERMINATION
            or (kind is EventKind.OWNER_REVIEW and not self._unresolved_stops)
        ):
            raise StateError(
                f"event {seq}: {kind.value} after the owner terminated the campaign at"
                f" event {self.terminated_by}"
            )
        if self.required_stops and kind not in _WHILE_REQUIRED:
            raise StateError(
                f"event {seq}: {kind.value} before the STOP event"
                f" {self.required_stops[0].trigger_seq} requires is recorded"
            )
        if self._unresolved_stops and kind not in _WHILE_STOPPED:
            seqs = ", ".join(str(x) for x in self._unresolved_stops)
            raise StateError(f"event {seq}: {kind.value} while STOP {seqs} awaits its owner review")
        if kind is EventKind.ATTEMPT_RESERVED:
            self._reserve(e)
        elif kind is EventKind.ADMISSION_ACCEPTED:
            self._move(e, frozenset({Stage.RESERVED}), Stage.ADMISSION_ACCEPTED)
        elif kind is EventKind.ADMISSION_REFUSED:
            r = self._move(e, frozenset({Stage.RESERVED}), Stage.ADMISSION_REFUSED)
            self.counts[r.role].refused_reservations += 1
            if self.anchored:  # A3: still no attempt; A18.6: but a required STOP
                self._refusal_stop(e, r)
        elif kind is EventKind.RESERVATION_ABANDONED:
            r = self._move(
                e, frozenset({Stage.RESERVED, Stage.ADMISSION_ACCEPTED}), Stage.ABANDONED
            )
            self.counts[r.role].abandoned_reservations += 1
        elif kind is EventKind.ATTEMPT_STARTED:
            self._start(e)
        elif kind is EventKind.ATTEMPT_OUTCOME:
            self._outcome(e)
        elif kind is EventKind.ATTEMPT_ACCOUNTED:
            self._accounted(e)
        elif kind is EventKind.CLUSTER_REBUILT:
            self._rebuilt(e)
        elif kind is EventKind.CAMPAIGN_STOPPED:
            self._stopped(e)
        elif kind is EventKind.OWNER_REVIEW:
            self._review(e)
        elif kind is EventKind.CAMPAIGN_CLOSED:
            self._close(e)


def reconstruct(
    events: tuple[dict, ...], *, qualification_run_ids: frozenset[str]
) -> CampaignState:
    """The campaign state after `events` (already parsed by manifest.parse_manifest).
    `qualification_run_ids` is the explicit qualification evidence (0047 §11): no reservation may
    carry one of those run ids."""
    if type(qualification_run_ids) is not frozenset:
        raise StateError("qualification_run_ids must be an explicit frozenset")
    state = CampaignState(qualification_run_ids)
    for e in events:
        state.apply(e)
    if state.opened is None:
        raise StateError("the manifest has no campaign_opened")
    return state


def load(raw: bytes, *, qualification_run_ids: frozenset[str]) -> CampaignState:
    return reconstruct(parse_manifest(raw), qualification_run_ids=qualification_run_ids)


def append(
    path: Path, old: bytes | None, event: dict, *, qualification_run_ids: frozenset[str]
) -> bytes:
    """Append one event (built with manifest.make_event, seq = the next index) to the manifest
    whose current bytes are `old` (None: a new manifest). Returns the new bytes."""
    new = (old or b"") + serialize_event(event)
    publish(
        Path(path),
        old,
        new,
        lambda raw: load(raw, qualification_run_ids=qualification_run_ids),
    )
    return new
