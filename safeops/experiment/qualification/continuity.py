"""C4 §12's dependency orders evidence, the pure part (decision 0041 and its 2026-12-05
owner-confirmation amendment A1-A16).

No process, no clock, no I/O: every decision the collector (collector.py) takes over records it
has already captured lives here, so it is reviewable, testable and mutable without a child process.

- Records. A `kubectl logs --timestamps` record is `<RFC 3339 timestamp> <text>`, framed on
  `\\n` only and decoded UTF-8 with errors="replace" (decision 0023). Its identity is the exact
  timestamp text plus the text. Multiplicity is kept: the testbed can write the same line twice
  in one instant, and those are two records.
- Two reads of the same container instance see each record once each. Merging reads of one
  instance therefore takes, per record identity, the larger count (a multiset union), never the
  sum: one record met twice by overlapping reads stays one, two genuine records stay two.
- Continuity (A4). Over not_before -> decision_read_time, the retained (retrospective) view must
  reach back to the follower's first captured record, unless the follower captured nothing; and
  every retained record must be in the follower capture. A missing record is a gap: the
  evidence is incomplete. A retrospectively found record is never merged into the scientific
  evidence.
- Classification (0041 §8, §13, A9), over complete evidence only:
  network delayed  = ready endpoints >= 1, a gateway timeout line, zero qualifying database
                     failures at or after WorkloadDegradation.fired_at, through the read;
  upstream unavailable = ready endpoints == 0, one or more qualifying failures over
                     not_before -> decision_read_time (no alert partition).
  fired_at is an event boundary; there is no numeric scientific grace duration. The collector's
  operational bounds (bytes, the finalization drain) only ever make the evidence incomplete.
- Follower coverage (0041 A1, A4; the 2026-12-06 clarification). Every required container
  instance needs at least one follower attachment. An empty retrospective read alone never
  proves an instance was quiet: "quiet while followed" is complete, "never followed" is not.
- Clocks (0041 §14, A12 and its 2026-12-06 clarification). Lifecycle times come from the
  harness host clock, record timestamps from the kubelet. Their comparability is an
  assumption, not something verified here. The one gating ordering check is a qualifying
  failure timestamped before the injection. The newest record's time minus the host
  finalization time is stored as an observation only: a positive value can arise under busy
  traffic from the two clock domains and never makes the evidence incomplete.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from safeops.domain import NonNegInt
from safeops.domain import StrictModel as _Strict
from safeops.experiment.qualification import protocol as P
from safeops.tools.kube import line_level
from safeops.tools.reader import parse_time

BYTE_BOUND = 20_000_000  # per container-instance stream (0041 §9, A7): a resource bound only
MAX_EXAMPLES = 20  # per failure partition (0039 §2): a verdict never depends on the examples
CATEGORIES = ("error", "warn", "info", "debug", "unleveled")
FAILURE_KINDS = P.DATABASE_FAILURE_MESSAGES
DRAIN_RESULTS = ("not_needed", "completed", "expired", "ended")

Text = Annotated[str, Field(max_length=4000)]

# The fixed wording of every incompleteness reason, so the bundle validator can re-derive them.
BOUND_HIT = "the follower passed the 20,000,000-byte bound"
AUDIT_BOUND_HIT = "the retained-log read passed the 20,000,000-byte bound"
NO_AUDIT = "the retained log wasn't read"
RETENTION_SHORT = "the retained log begins after the follower's first record (rotation or loss)"
DRAIN_EXPIRED = "the finalization drain's operational bound expired"
FAILURE_BEFORE_INJECTION = "a database failure is timestamped before the injection"
NO_FOLLOWER = "required container instance had no continuous follower coverage"


# --- records -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    stamp: str  # the kubelet's timestamp text, as written: part of the identity
    ts: datetime  # parsed, aware UTC (sub-microsecond digits dropped)
    text: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.stamp, self.text)


def parse_records(data: bytes) -> tuple[list[Record], int, bytes]:
    """Complete records from raw `kubectl logs --timestamps` bytes. Returns (records, malformed,
    tail): `malformed` counts complete lines without a valid timestamp prefix; `tail` is the
    unterminated last line, still in flight (never a record)."""
    parts = data.split(b"\n")
    tail = parts.pop()
    records: list[Record] = []
    malformed = 0
    for raw in parts:
        line = raw.decode("utf-8", errors="replace")
        stamp, sep, text = line.partition(" ")
        try:
            if not sep:
                raise ValueError("no timestamp separator")
            ts = parse_time(stamp)
        except ValueError:
            malformed += 1
            continue
        records.append(Record(stamp, ts, text))
    return records, malformed, tail


def through(records: Iterable[Record], cutoff: datetime) -> list[Record]:
    """The records at or before the decision cutoff: the seed's scientific interval."""
    return [r for r in records if r.ts <= cutoff]


def multiset(records: Iterable[Record]) -> Counter:
    return Counter(r.key for r in records)


def merge_reads(reads: Iterable[Iterable[Record]]) -> Counter:
    """One instance's capture from its follower attachments: the per-record maximum."""
    out: Counter = Counter()
    for read in reads:
        out |= multiset(read)
    return out


def missing(retained: Counter, captured: Counter) -> Counter:
    """Retained records (with multiplicity) the follower capture doesn't contain."""
    return retained - captured


def retention_covers(first_captured: datetime | None, oldest_retained: datetime | None) -> bool:
    """A4: the retained view reaches back to the follower's first captured record. With nothing
    captured there is nothing to reach back to; the full match then decides."""
    if first_captured is None:
        return True
    return oldest_retained is not None and oldest_retained <= first_captured


def drain_needed(gap: Counter) -> bool:
    """A5: retained records not yet delivered by the follower may be in flight."""
    return sum(gap.values()) > 0


# --- failures, categories ------------------------------------------------------------------------


def failure_kind(text: str) -> str | None:
    """The testbed's own database-failure message (0033 §12), or None."""
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    msg = obj.get("msg") if isinstance(obj, dict) else None
    return msg if msg in FAILURE_KINDS else None


def category(text: str) -> str:
    level = line_level(text)
    return "unleveled" if level is None else level


@dataclass(frozen=True)
class Failure:
    kind: str
    ts: datetime
    pod: str
    container_id: str | None


def partition(failures: Iterable[Failure], fired_at: datetime) -> tuple[list, list]:
    """(pre-alert, post-alert): post-alert means at or after fired_at (0041 §8)."""
    pre = [f for f in failures if f.ts < fired_at]
    post = [f for f in failures if f.ts >= fired_at]
    return pre, post


def is_delayed(complete: bool, endpoints: int | None, gateway_timeouts: int, post: int) -> bool:
    return (
        complete
        and isinstance(endpoints, int)
        and endpoints >= 1
        and gateway_timeouts > 0
        and post == 0
    )


def is_unavailable(complete: bool, endpoints: int | None, whole: int) -> bool:
    return complete and endpoints == 0 and whole > 0


def ordering_problems(first_failure: datetime | None, injected_at: datetime) -> list[str]:
    """The gating gross contradiction (A12, as clarified 2026-12-06): a qualifying database
    failure timestamped before the injection. Never a proof the clocks agree."""
    p = []
    if first_failure is not None and first_failure < injected_at:
        p.append(FAILURE_BEFORE_INJECTION)
    return p


def finalization_delta_s(newest_record: datetime | None, finalized_at: datetime) -> float | None:
    """The newest record's kubelet time minus the host finalization time, in seconds: an
    observed cross-clock delta for review, never gating and never a skew measurement. None
    when no record was seen."""
    if newest_record is None:
        return None
    return (newest_record - finalized_at).total_seconds()


def _newest(instances) -> datetime | None:
    return max(
        (
            t
            for i in instances
            for t in (i.newest_follower_ts_after_drain, i.newest_retained_ts)
            if t is not None
        ),
        default=None,
    )


# --- the stored evidence ---------------------------------------------------------------------


class PodState(_Strict):
    """One orders pod's container, as the reader saw it at collector start or finalization."""

    pod: Text
    uid: Text
    container: Text
    container_id: Text | None
    restart_count: NonNegInt
    previous_container_id: Text | None


class InstanceEvidence(_Strict):
    pod: Text
    pod_uid: Text
    container: Text
    instance: Literal["current", "previous"]
    container_id: Text | None
    transition: Literal["none", "restart", "new_pod", "pod_gone"]
    attachments: NonNegInt  # follower processes that captured this instance
    since_time: Text
    follower_started_at: datetime | None
    follower_ended_at: datetime | None
    follower_ended_unexpectedly: bool
    follower_bytes: NonNegInt
    follower_records: NonNegInt
    follower_bound_hit: bool
    follower_error: Text | None
    malformed_records: NonNegInt
    first_follower_ts: datetime | None
    newest_follower_ts_before_drain: datetime | None
    newest_follower_ts_after_drain: datetime | None
    audit_performed: bool
    audit_previous: bool  # the retained read used --previous
    audit_bytes: NonNegInt
    audit_bound_hit: bool
    audit_error: Text | None
    oldest_retained_ts: datetime | None
    newest_retained_ts: datetime | None
    retained_records: NonNegInt  # at or before decision_read_time
    retention_covers: bool
    missing_records: NonNegInt
    full_match: bool
    gap: bool
    complete: bool

    @model_validator(mode="after")
    def _consistent(self) -> InstanceEvidence:
        p = []
        if self.retention_covers != retention_covers(
            self.first_follower_ts, self.oldest_retained_ts
        ):
            p.append("retention_covers contradicts the first captured and oldest retained times")
        if self.full_match != (self.missing_records == 0) or self.gap != (self.missing_records > 0):
            p.append("full_match and gap follow the missing-record count")
        if (self.retained_records == 0) != (self.oldest_retained_ts is None):
            p.append("an oldest retained time exactly when records were retained")
        if self.complete != (not instance_problems(self)):
            p.append("complete contradicts the instance's evidence")
        if p:
            raise ValueError("; ".join(p))
        return self


def instance_problems(i) -> list[str]:
    """Why one instance's evidence is incomplete, in fixed wording (re-derivable)."""
    where = f"{i.pod}/{i.instance}"
    p = []
    if i.attachments == 0:  # whatever its transition: never followed is never proven quiet
        p.append(f"{where}: {NO_FOLLOWER}")
    if not i.audit_performed:
        p.append(f"{where}: {NO_AUDIT}" + (f" ({i.audit_error})" if i.audit_error else ""))
    elif i.audit_error:
        p.append(f"{where}: the retained-log read failed ({i.audit_error})")
    if i.follower_bound_hit:
        p.append(f"{where}: {BOUND_HIT}")
    if i.audit_bound_hit:
        p.append(f"{where}: {AUDIT_BOUND_HIT}")
    if i.malformed_records:
        p.append(f"{where}: {i.malformed_records} records without a valid timestamp")
    if not i.retention_covers:
        p.append(f"{where}: {RETENTION_SHORT}")
    if i.missing_records:
        p.append(f"{where}: {i.missing_records} retained records never reached the follower")
    return p


class FailureExample(_Strict):
    kind: Literal["database error", "database connection pool exhausted"]
    at: datetime
    pod: Text
    container_id: Text | None
    partition: Literal["pre_alert", "post_alert"]


class FailureEvidence(_Strict):
    pre_alert_count: NonNegInt
    post_alert_count: NonNegInt
    whole_interval_count: NonNegInt
    pre_alert_first: datetime | None
    pre_alert_last: datetime | None
    post_alert_first: datetime | None
    post_alert_last: datetime | None
    examples: list[FailureExample]


class DependencyEvidence(_Strict):
    """0041 §12 and A13: everything needed to recompute the collector's completeness, the network
    pre/post-alert partition, the upstream presence and both classes, without the pod logs."""

    fault_id: Literal["network-latency", "upstream-dependency-failure"]
    not_before: datetime
    collector_started_at: datetime
    workload_started_at: datetime | None
    injected_at: datetime
    fired_at: datetime
    decision_read_time: datetime
    collector_finalized_at: datetime
    window_s: float
    absence_window_s: float
    since_time: Text
    drain_bound_s: float
    drain_attempted: bool
    drain_result: Literal["not_needed", "completed", "expired", "ended"]
    initial_topology: list[PodState]
    final_topology: list[PodState]
    topology_changed: bool
    reattachments: NonNegInt
    instances: Annotated[list[InstanceEvidence], Field(min_length=1)]
    line_counts: dict[str, NonNegInt]
    failures: FailureEvidence
    ordering_problems: list[Text]
    record_finalization_delta_s: float | None  # observation only (2026-12-06 clarification)
    incomplete_reasons: list[Text]
    complete: bool
    postgres_ready_endpoints: int | None
    gateway_timeout_lines: NonNegInt
    gateway_complete: bool
    delayed: bool
    unavailable: bool

    @model_validator(mode="after")
    def _consistent(self) -> DependencyEvidence:
        p = evidence_problems(self)
        if p:
            raise ValueError("; ".join(p))
        return self


def _topology_key(states: Iterable[PodState]) -> set:
    return {(s.uid, s.container_id, s.restart_count) for s in states}


def evidence_reasons(e) -> list[str]:
    """Every reason the dependency evidence is incomplete, re-derived from what is stored."""
    out = [r for i in e.instances for r in instance_problems(i)]
    out += list(e.ordering_problems)
    if e.drain_result == "expired":
        out.append(DRAIN_EXPIRED)
    return out


def evidence_problems(e: DependencyEvidence) -> list[str]:
    p = []
    order = [e.not_before, e.collector_started_at]
    if e.workload_started_at is not None:
        order.append(e.workload_started_at)
    order += [e.injected_at, e.fired_at, e.decision_read_time, e.collector_finalized_at]
    if any(a > b for a, b in zip(order, order[1:], strict=False)):
        p.append(
            "the lifecycle is not ordered not_before <= collector start <= workload start <="
            " injection <= fired_at <= decision read <= finalization"
        )
    if abs(e.window_s - (e.decision_read_time - e.not_before).total_seconds()) > 1e-6:
        p.append("window_s is not decision_read_time - not_before")
    if abs(e.absence_window_s - (e.decision_read_time - e.fired_at).total_seconds()) > 1e-6:
        p.append("absence_window_s is not decision_read_time - fired_at")
    if e.topology_changed != (_topology_key(e.initial_topology) != _topology_key(e.final_topology)):
        p.append("topology_changed contradicts the initial and final topology")
    if e.drain_attempted != (e.drain_result != "not_needed"):
        p.append("a drain result exactly when a drain was attempted")
    if set(e.line_counts) != set(CATEGORIES):
        p.append(f"line_counts are exactly {list(CATEGORIES)}")
    f = e.failures
    if f.whole_interval_count != f.pre_alert_count + f.post_alert_count:
        p.append("the whole-interval failure count is pre-alert plus post-alert")
    for name, count, first, last in (
        ("pre_alert", f.pre_alert_count, f.pre_alert_first, f.pre_alert_last),
        ("post_alert", f.post_alert_count, f.post_alert_first, f.post_alert_last),
    ):
        examples = [x for x in f.examples if x.partition == name]
        if (count == 0) != (first is None) or (first is None) != (last is None):
            p.append(f"{name}: first and last exactly when failures were counted")
        if len(examples) > min(count, MAX_EXAMPLES):
            p.append(f"{name}: more examples than failures (or than {MAX_EXAMPLES})")
        if first is not None and last is not None:
            if first > last or any(not (first <= x.at <= last) for x in examples):
                p.append(f"{name}: examples outside the partition's first and last")
    if f.pre_alert_last is not None and f.pre_alert_last >= e.fired_at:
        p.append("a pre-alert failure at or after fired_at")
    if f.post_alert_first is not None and f.post_alert_first < e.fired_at:
        p.append("a post-alert failure before fired_at")
    for x in f.examples:
        if not (e.not_before <= x.at <= e.decision_read_time):
            p.append("a failure example outside not_before -> decision_read_time")
            break
    first_failure = f.pre_alert_first or f.post_alert_first
    if e.ordering_problems != ordering_problems(first_failure, e.injected_at):
        p.append("ordering_problems contradict the stored timestamps")
    want_delta = finalization_delta_s(_newest(e.instances), e.collector_finalized_at)
    if (want_delta is None) != (e.record_finalization_delta_s is None) or (
        want_delta is not None and abs(e.record_finalization_delta_s - want_delta) > 1e-6
    ):
        p.append("record_finalization_delta_s contradicts the stored timestamps")
    if e.incomplete_reasons != evidence_reasons(e):
        p.append("incomplete_reasons contradict the stored evidence")
    if e.complete != (not e.incomplete_reasons):
        p.append("complete exactly when nothing is incomplete")
    if e.delayed != is_delayed(
        e.complete, e.postgres_ready_endpoints, e.gateway_timeout_lines, f.post_alert_count
    ):
        p.append("delayed contradicts the stored evidence")
    if e.unavailable != is_unavailable(
        e.complete, e.postgres_ready_endpoints, f.whole_interval_count
    ):
        p.append("unavailable contradicts the stored evidence")
    return p


# --- assembling the evidence from what the collector captured -----------------------------------


@dataclass
class AuditRead:
    """One bounded retrospective read of one instance (A4): a completeness audit only."""

    records: list[Record]
    bytes: int
    bound_hit: bool
    error: str | None
    previous: bool
    malformed: int = 0


@dataclass
class InstanceRun:
    """What the collector holds for one container instance at finalization."""

    pod: str
    uid: str
    container: str
    instance: Literal["current", "previous"]
    container_id: str | None
    transition: Literal["none", "restart", "new_pod", "pod_gone"]
    since_time: str
    reads: list[list[Record]] = field(default_factory=list)  # one per follower attachment
    follower_bytes: int = 0
    follower_bound_hit: bool = False
    follower_error: str | None = None
    follower_started_at: datetime | None = None
    follower_ended_at: datetime | None = None
    ended_unexpectedly: bool = False
    malformed: int = 0
    newest_before_drain: datetime | None = None
    audit: AuditRead | None = None
    audit_error: str | None = None  # why no audit could run (pod gone, older instance)

    def captured(self) -> list[Record]:
        """The capture's records, one per identity-and-multiplicity (merge_reads)."""
        merged = merge_reads(self.reads)
        out: list[Record] = []
        seen: Counter = Counter()
        for read in self.reads:
            for r in read:
                if seen[r.key] < merged[r.key]:
                    seen[r.key] += 1
                    out.append(r)
        return sorted(out, key=lambda r: r.ts)

    def gap(self, cutoff: datetime) -> Counter:
        if self.audit is None:
            return Counter()
        return missing(
            multiset(through(self.audit.records, cutoff)),
            multiset(through(self.captured(), cutoff)),
        )


def instance_evidence(run: InstanceRun, cutoff: datetime) -> InstanceEvidence:
    captured = run.captured()
    window = through(captured, cutoff)
    audit = run.audit
    retained = through(audit.records, cutoff) if audit else []
    first = window[0].ts if window else None
    oldest = min((r.ts for r in retained), default=None)
    gap = run.gap(cutoff)
    newest_after = max((r.ts for r in captured), default=None)
    data = {
        "pod": run.pod,
        "pod_uid": run.uid,
        "container": run.container,
        "instance": run.instance,
        "container_id": run.container_id,
        "transition": run.transition,
        "attachments": len(run.reads),
        "since_time": run.since_time,
        "follower_started_at": run.follower_started_at,
        "follower_ended_at": run.follower_ended_at,
        "follower_ended_unexpectedly": run.ended_unexpectedly,
        "follower_bytes": run.follower_bytes,
        "follower_records": len(captured),
        "follower_bound_hit": run.follower_bound_hit,
        "follower_error": run.follower_error,
        "malformed_records": run.malformed + (audit.malformed if audit else 0),
        "first_follower_ts": first,
        "newest_follower_ts_before_drain": run.newest_before_drain,
        "newest_follower_ts_after_drain": newest_after,
        "audit_performed": audit is not None,
        "audit_previous": bool(audit and audit.previous),
        "audit_bytes": audit.bytes if audit else 0,
        "audit_bound_hit": bool(audit and audit.bound_hit),
        "audit_error": (audit.error if audit else run.audit_error),
        "oldest_retained_ts": oldest,
        "newest_retained_ts": max((r.ts for r in retained), default=None),
        "retained_records": len(retained),
        "retention_covers": retention_covers(first, oldest),
        "missing_records": sum(gap.values()),
        "full_match": not gap,
        "gap": bool(gap),
        "complete": False,
    }
    probe = InstanceEvidence.model_construct(**data)
    data["complete"] = not instance_problems(probe)
    return InstanceEvidence(**data)


def dependency_evidence(
    *,
    fault_id: str,
    runs: list[InstanceRun],
    not_before: datetime,
    collector_started_at: datetime,
    workload_started_at: datetime | None,
    injected_at: datetime,
    fired_at: datetime,
    decision_read_time: datetime,
    finalized_at: datetime,
    since_time: str,
    drain_bound_s: float,
    drain_result: str,
    initial_topology: list[PodState],
    final_topology: list[PodState],
    reattachments: int,
    postgres_ready_endpoints: int | None,
    gateway_timeout_lines: int,
    gateway_complete: bool,
) -> DependencyEvidence:
    """The stored evidence, every derived value computed by the same functions the validator
    re-applies."""
    instances = [instance_evidence(r, decision_read_time) for r in runs]
    counts = dict.fromkeys(CATEGORIES, 0)
    failures: list[Failure] = []
    for r in runs:
        for rec in r.captured():
            if not (not_before <= rec.ts <= decision_read_time):
                continue
            counts[category(rec.text)] += 1
            kind = failure_kind(rec.text)
            if kind is not None:
                failures.append(Failure(kind, rec.ts, r.pod, r.container_id))
    failures.sort(key=lambda x: x.ts)
    pre, post = partition(failures, fired_at)

    def ex(fs, name):
        return [
            {
                "kind": x.kind,
                "at": x.ts,
                "pod": x.pod,
                "container_id": x.container_id,
                "partition": name,
            }
            for x in fs[:MAX_EXAMPLES]
        ]

    failure_data = {
        "pre_alert_count": len(pre),
        "post_alert_count": len(post),
        "whole_interval_count": len(failures),
        "pre_alert_first": pre[0].ts if pre else None,
        "pre_alert_last": pre[-1].ts if pre else None,
        "post_alert_first": post[0].ts if post else None,
        "post_alert_last": post[-1].ts if post else None,
        "examples": ex(pre, "pre_alert") + ex(post, "post_alert"),
    }
    order = ordering_problems(failures[0].ts if failures else None, injected_at)
    data = {
        "fault_id": fault_id,
        "not_before": not_before,
        "collector_started_at": collector_started_at,
        "workload_started_at": workload_started_at,
        "injected_at": injected_at,
        "fired_at": fired_at,
        "decision_read_time": decision_read_time,
        "collector_finalized_at": finalized_at,
        "window_s": (decision_read_time - not_before).total_seconds(),
        "absence_window_s": (decision_read_time - fired_at).total_seconds(),
        "since_time": since_time,
        "drain_bound_s": drain_bound_s,
        "drain_attempted": drain_result != "not_needed",
        "drain_result": drain_result,
        "initial_topology": initial_topology,
        "final_topology": final_topology,
        "topology_changed": _topology_key(initial_topology) != _topology_key(final_topology),
        "reattachments": reattachments,
        "instances": instances,
        "line_counts": counts,
        "failures": failure_data,
        "ordering_problems": order,
        "record_finalization_delta_s": finalization_delta_s(_newest(instances), finalized_at),
        "postgres_ready_endpoints": postgres_ready_endpoints,
        "gateway_timeout_lines": gateway_timeout_lines,
        "gateway_complete": gateway_complete,
    }
    probe = DependencyEvidence.model_construct(**{**data, "instances": instances})
    reasons = evidence_reasons(probe)
    complete = not reasons
    data.update(
        incomplete_reasons=reasons,
        complete=complete,
        delayed=is_delayed(complete, postgres_ready_endpoints, gateway_timeout_lines, len(post)),
        unavailable=is_unavailable(complete, postgres_ready_endpoints, len(failures)),
    )
    return DependencyEvidence.model_validate(data)
