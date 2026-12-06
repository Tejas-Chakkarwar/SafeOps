"""C4 §12's dependency orders collector: the process supervision (decision 0041 A1-A7).

One continuous, bounded, qualification-only acquisition session per network-latency or
upstream-dependency-failure seed, through the safeops-reader identity and the guarded
`Kubectl.stream_logs` seam only (never an agent tool; `safeops/tools` is untouched):

1. `start()`, right after the harness fixes `not_before` and before `start_workload()`: one
   `kubectl logs -f --timestamps --since-time=<not_before>` follower per orders container,
   confirmed running. `--since-time` recovers what was logged between not_before and attach.
2. The followers run through the workload, injection, verification and the alert. A follower
   that ends (a restart, a dropped stream) is re-attached to the pod's current instance, at most
   MAX_REATTACH times; records already consumed stay.
3. `finalize()`, at the existing post-alert distinctness point, with the harness's immutable
   decision_read_time: the final topology; one bounded retrospective read per instance (the
   completeness audit, never a second sample); a bounded drain of the same followers for
   records still in flight; the evidence, assembled by continuity.py. Nothing found only by the
   audit ever enters the scientific evidence.
4. `close()` terminates and reaps every process it started, on every path.

Every decision is in continuity.py. The bounds below are operational, resource-only: each one's
expiry or failure only makes the evidence incomplete (an ENVIRONMENT_STOP), never decides
presence, absence, delayed, unavailable, PASS or FAULT_FAILURE. None is tuned to C4's outcomes.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from safeops.experiment.qualification import continuity as C
from safeops.experiment.qualification.inspect import InspectionUnavailable

CONTAINER = "orders"
SERVICE_LABEL = "app=orders"
# Operational bounds (0041 A5, A6). Each is recorded where it matters and only ever stops a seed.
DRAIN_BOUND_S = 30.0  # finalization drain: a follower trails the log by delivery latency, far
#                       below a second normally; 30 s caps the extra time one seed can spend
AUDIT_TIMEOUT_S = 120.0  # one retrospective read: the same ceiling as a one-shot Kubectl.read
TERMINATE_GRACE_S = 5.0  # terminate -> kill, then reap: process cleanup only
MAX_REATTACH = 2  # follower re-attachments per pod after it ended: bounds process churn
CHUNK = 65536
MAX_STDERR = 4000


def since_arg(not_before: datetime) -> str:
    """kubectl's --since-time is honoured to the second (a metav1.Time): floor not_before, so the
    read starts no later than it (decision 0023's get_logs does the same)."""
    return not_before.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Stream:
    """One kubectl logs process and the thread that reads its stdout: raw bytes, counted before
    any decoding, never more than bound + 1."""

    def __init__(self, proc, bound: int, cond: threading.Condition, clock, grace_s: float):
        self.proc = proc
        self.bound = bound
        self.cond = cond
        self.clock = clock
        self.grace_s = grace_s
        self.buf = bytearray()
        self.bytes = 0
        self.bound_hit = False
        self.eos = False
        self.ended_at: datetime | None = None
        self.returncode: int | None = None
        self.stderr = ""
        # stderr is drained continuously so a chatty child can't block on a full pipe; only
        # its last MAX_STDERR bytes are kept, as a diagnostic. Never evidence, never bounded
        # by (or counted against) the stdout byte bound.
        self.err = bytearray()
        self.err_bytes = 0
        self.read_error: str | None = None
        self.on_eos: Callable[[_Stream], None] | None = None
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.err_thread = threading.Thread(target=self._drain_err, daemon=True)

    def start(self) -> None:
        self.err_thread.start()
        self.thread.start()

    def _drain_err(self) -> None:
        pipe = self.proc.stderr
        if pipe is None:
            return
        try:
            reader = pipe.read1 if hasattr(pipe, "read1") else pipe.read
            while chunk := reader(CHUNK):
                self.err_bytes += len(chunk)
                self.err.extend(chunk)
                if len(self.err) > MAX_STDERR:
                    del self.err[:-MAX_STDERR]
        except (OSError, ValueError):
            pass

    def _read(self) -> None:
        try:
            out = self.proc.stdout
            reader = out.read1 if hasattr(out, "read1") else out.read
            while self.bytes <= self.bound:
                chunk = reader(min(CHUNK, self.bound + 1 - self.bytes))
                if not chunk:
                    break
                with self.cond:
                    self.buf.extend(chunk)
                    self.bytes += len(chunk)
                    self.cond.notify_all()
        except (OSError, ValueError) as exc:
            self.read_error = f"{type(exc).__name__}: {exc}"[:MAX_STDERR]
        finally:
            if self.bytes > self.bound:
                self.bound_hit = True
                _terminate(self.proc, self.grace_s)
            try:
                self.returncode = self.proc.wait(timeout=self.grace_s)
            except Exception:  # noqa: BLE001 - a process that won't report is recorded as such
                self.returncode = self.proc.poll()
            self.err_thread.join(timeout=self.grace_s)
            self.stderr = _text(bytes(self.err))
            with self.cond:
                self.eos = True
                self.ended_at = self.clock()
                self.cond.notify_all()
            if self.on_eos is not None:
                self.on_eos(self)

    def snapshot(self) -> bytes:
        with self.cond:
            return bytes(self.buf[: self.bound])

    def error(self) -> str | None:
        if self.read_error:
            return self.read_error
        if self.returncode not in (None, 0) and not self.bound_hit:
            last = self.stderr.strip().splitlines()[-1:] or [f"exit {self.returncode}"]
            return last[0][:MAX_STDERR]
        return None


def _text(data) -> str:
    if isinstance(data, str):
        return data
    return bytes(data or b"").decode("utf-8", errors="replace")


def _terminate(proc, grace_s: float) -> None:
    """terminate, then kill if it hasn't exited within grace_s; never raises."""
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace_s)
            except Exception:  # noqa: BLE001
                proc.kill()
                proc.wait(timeout=grace_s)
    except Exception:  # noqa: BLE001 - cleanup is best effort; close() records nothing more
        pass


@dataclass
class _Attachment:
    pod: str
    uid: str
    container_id: str | None
    stream: _Stream
    started_at: datetime


@dataclass
class _Plan:
    run: C.InstanceRun
    attachments: list[_Attachment] = field(default_factory=list)
    audit_args: tuple[str, ...] | None = None


class OrdersCollector:
    def __init__(
        self,
        kubectl,
        namespace: str,
        not_before: datetime,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        bound: int = C.BYTE_BOUND,
        drain_bound_s: float = DRAIN_BOUND_S,
        audit_timeout_s: float = AUDIT_TIMEOUT_S,
        grace_s: float = TERMINATE_GRACE_S,
        max_reattach: int = MAX_REATTACH,
    ) -> None:
        self.k = kubectl
        self.namespace = namespace
        self.not_before = not_before
        self.since = since_arg(not_before)
        self.clock = clock
        self.monotonic = monotonic
        self.bound = bound
        self.drain_bound_s = drain_bound_s
        self.audit_timeout_s = audit_timeout_s
        self.grace_s = grace_s
        self.max_reattach = max_reattach
        self.cond = threading.Condition()
        self.lock = threading.Lock()
        self.attachments: list[_Attachment] = []
        self.audits: list[_Stream] = []
        self.reattachments = 0
        self.reattach_counts: dict[str, int] = {}
        self.initial: list[C.PodState] = []
        self.started_at: datetime | None = None
        self.workload_started_at: datetime | None = None
        self.finalizing = False
        self.closed = False
        self.finalized = False

    # --- topology ------------------------------------------------------------------------------

    def topology(self) -> list[C.PodState]:
        try:
            pods = self.k.get_json("pods", "-n", self.namespace, "-l", SERVICE_LABEL)["items"]
        except Exception as exc:  # noqa: BLE001 - any read failure is an evidence-read stop
            raise InspectionUnavailable(f"orders pods unreadable: {exc}"[:600]) from exc
        out = []
        for p in pods:
            meta = p.get("metadata") or {}
            statuses = (p.get("status") or {}).get("containerStatuses") or []
            cs = next((s for s in statuses if s.get("name") == CONTAINER), {})
            running = (cs.get("state") or {}).get("running") is not None
            last = ((cs.get("lastState") or {}).get("terminated") or {}).get("containerID")
            out.append(
                C.PodState(
                    pod=meta.get("name", ""),
                    uid=meta.get("uid", ""),
                    container=CONTAINER,
                    container_id=cs.get("containerID") if running else None,
                    restart_count=int(cs.get("restartCount") or 0),
                    previous_container_id=last,
                )
            )
        return sorted(out, key=lambda s: s.pod)

    # --- start ---------------------------------------------------------------------------------

    def _follow(self, pod: str, uid: str, container_id: str | None) -> _Attachment:
        proc = self.k.stream_logs(
            "logs", "-f", "--timestamps", f"--since-time={self.since}", pod,
            "-c", CONTAINER, "-n", self.namespace,
        )  # fmt: skip
        stream = _Stream(proc, self.bound, self.cond, self.clock, self.grace_s)
        att = _Attachment(pod, uid, container_id, stream, self.clock())
        stream.on_eos = self._ended
        return att

    def start(self) -> None:
        """Followers for every orders container, running before the workload starts (A2)."""
        self.initial = self.topology()
        if not self.initial or any(s.container_id is None for s in self.initial):
            raise InspectionUnavailable("an orders container isn't running: no follower start")
        try:
            for s in self.initial:
                att = self._follow(s.pod, s.uid, s.container_id)
                with self.lock:
                    self.attachments.append(att)
                att.stream.start()
            for att in self.attachments:
                code = att.stream.proc.poll()
                # A follower this collector stopped at its byte bound isn't a failed start: the
                # bound hit makes the evidence incomplete at finalization.
                if code not in (None, 0) and not att.stream.bound_hit:
                    raise InspectionUnavailable(f"the {att.pod} follower exited ({code})")
        except InspectionUnavailable:
            self.close()
            raise
        except Exception as exc:  # noqa: BLE001 - a follower that can't start is a stop
            self.close()
            raise InspectionUnavailable(f"a follower didn't start: {exc}"[:600]) from exc
        self.started_at = self.clock()

    def mark_workload_started(self, at: datetime) -> None:
        self.workload_started_at = at

    def _ended(self, stream: _Stream) -> None:
        """A follower ended before finalization: re-attach to the pod's current instance, at
        most max_reattach times per pod. Failure here is recorded by the audit, not raised."""
        with self.lock:
            # A follower stopped at its own byte bound is never re-attached: it would re-read
            # the same oversized history. The bound hit makes the evidence incomplete.
            if self.finalizing or self.closed or stream.bound_hit:
                return
            att = next((a for a in self.attachments if a.stream is stream), None)
            if att is None or self.reattach_counts.get(att.pod, 0) >= self.max_reattach:
                return
            self.reattach_counts[att.pod] = self.reattach_counts.get(att.pod, 0) + 1
        try:
            now = {s.pod: s for s in self.topology()}
            cur = now.get(att.pod)
            if cur is None or cur.uid != att.uid or cur.container_id is None:
                return
            new = self._follow(att.pod, cur.uid, cur.container_id)
        except Exception:  # noqa: BLE001 - the audit decides whether anything was lost
            return
        with self.lock:
            if self.finalizing or self.closed:
                _terminate(new.stream.proc, self.grace_s)
                return
            self.attachments.append(new)
            self.reattachments += 1
        new.stream.start()

    # --- finalize ------------------------------------------------------------------------------

    def _plans(self, final: list[C.PodState]) -> list[_Plan]:
        initial = {s.uid: s for s in self.initial}
        now = {s.uid: s for s in final}
        by_instance: dict[tuple[str, str | None], list[_Attachment]] = {}
        for a in self.attachments:
            by_instance.setdefault((a.uid, a.container_id), []).append(a)
        plans: list[_Plan] = []

        def plan(pod, uid, cid, instance, transition, audit, audit_error=None):
            run = C.InstanceRun(
                pod=pod, uid=uid, container=CONTAINER, instance=instance, container_id=cid,
                transition=transition, since_time=self.since, audit_error=audit_error,
            )  # fmt: skip
            plans.append(_Plan(run, list(by_instance.pop((uid, cid), [])), audit))

        base = ("logs", "--timestamps", f"--since-time={self.since}")
        for uid in sorted(set(initial) | set(now), key=lambda u: (initial.get(u) or now[u]).pod):
            before, after = initial.get(uid), now.get(uid)
            pod = (before or after).pod
            args = (*base, pod, "-c", CONTAINER, "-n", self.namespace)
            if after is None:
                plan(pod, uid, before.container_id, "current", "pod_gone", None,
                     "the pod is gone; its retained log can't be read")  # fmt: skip
            elif before is None:
                plan(pod, uid, after.container_id, "current", "new_pod", args)
            elif after.container_id == before.container_id:
                plan(pod, uid, after.container_id, "current", "none", args)
            else:
                if after.previous_container_id == before.container_id:
                    plan(pod, uid, before.container_id, "previous", "restart",
                         (*args, "--previous"))  # fmt: skip
                else:
                    plan(pod, uid, before.container_id, "previous", "restart", None,
                         "more than one restart: the followed instance's log is gone")  # fmt: skip
                plan(pod, uid, after.container_id, "current", "restart", args)
        for (uid, cid), atts in sorted(by_instance.items(), key=lambda kv: kv[1][0].pod):
            plans.append(
                _Plan(
                    C.InstanceRun(
                        pod=atts[0].pod,
                        uid=uid,
                        container=CONTAINER,
                        instance="previous",
                        container_id=cid,
                        transition="restart",
                        since_time=self.since,
                        audit_error="an intermediate instance's log is gone",
                    ),  # fmt: skip
                    atts,
                    None,
                )
            )
        return plans

    def _refresh(self, plan: _Plan) -> None:
        run = plan.run
        run.reads, run.malformed = [], 0
        for a in plan.attachments:
            records, malformed, _tail = C.parse_records(a.stream.snapshot())
            run.reads.append(records)
            run.malformed += malformed

    def _audit(self, plan: _Plan) -> None:
        if plan.audit_args is None:
            return
        try:
            proc = self.k.stream_logs(*plan.audit_args)
        except Exception as exc:  # noqa: BLE001
            plan.run.audit = C.AuditRead([], 0, False, f"{exc}"[:MAX_STDERR], plan_previous(plan))
            return
        stream = _Stream(proc, self.bound, self.cond, self.clock, self.grace_s)
        with self.lock:
            self.audits.append(stream)
        stream.start()
        deadline = self.monotonic() + self.audit_timeout_s
        with self.cond:
            while not stream.eos and self.monotonic() < deadline:
                self.cond.wait(timeout=max(0.0, deadline - self.monotonic()))
        error = None
        if not stream.eos:
            _terminate(proc, self.grace_s)
            stream.thread.join(timeout=self.grace_s)
            error = f"the retained-log read didn't finish within {self.audit_timeout_s:g} s"
        error = error or stream.error()
        records, malformed, _tail = C.parse_records(stream.snapshot())
        plan.run.audit = C.AuditRead(
            records, stream.bytes, stream.bound_hit, error, plan_previous(plan), malformed
        )

    def finalize(
        self,
        *,
        fault_id: str,
        decision_read_time: datetime,
        injected_at: datetime,
        fired_at: datetime,
        postgres_ready_endpoints: int | None,
        gateway_timeout_lines: int,
        gateway_complete: bool,
    ) -> C.DependencyEvidence:
        """Exactly once, at the post-alert distinctness point (A1, A8)."""
        if self.finalized:
            raise RuntimeError("the dependency collector is finalized exactly once")
        self.finalized = True
        with self.lock:
            self.finalizing = True
            ended_early = {id(a.stream) for a in self.attachments if a.stream.eos}
        final = self.topology()
        plans = self._plans(final)
        for p in plans:
            self._refresh(p)
            captured = p.run.captured()
            p.run.newest_before_drain = max((r.ts for r in captured), default=None)
        for p in plans:
            self._audit(p)
        drain = self._drain(plans, decision_read_time)
        for p in plans:
            self._refresh(p)
            atts = p.attachments
            run = p.run
            run.follower_bytes = sum(a.stream.bytes for a in atts)
            run.follower_bound_hit = any(a.stream.bound_hit for a in atts)
            run.follower_error = next((e for a in atts if (e := a.stream.error())), None)
            run.follower_started_at = min((a.started_at for a in atts), default=None)
            early = [a.stream.ended_at for a in atts if id(a.stream) in ended_early]
            run.ended_unexpectedly = bool(early)
            run.follower_ended_at = max(early) if early else None
        self.close()
        finalized_at = self.clock()
        return C.dependency_evidence(
            fault_id=fault_id,
            runs=[p.run for p in plans],
            not_before=self.not_before,
            collector_started_at=self.started_at or self.not_before,
            workload_started_at=self.workload_started_at,
            injected_at=injected_at,
            fired_at=fired_at,
            decision_read_time=decision_read_time,
            finalized_at=finalized_at,
            since_time=self.since,
            drain_bound_s=self.drain_bound_s,
            drain_result=drain,
            initial_topology=self.initial,
            final_topology=final,
            reattachments=self.reattachments,
            postgres_ready_endpoints=postgres_ready_endpoints,
            gateway_timeout_lines=gateway_timeout_lines,
            gateway_complete=gateway_complete,
        )

    def _drain(self, plans: list[_Plan], cutoff: datetime) -> str:
        """A5: keep consuming the same followers while retained records at or before the cutoff
        are still undelivered, until none is, every follower that could deliver one has ended,
        or the operational bound expires. Never a scientific parameter."""

        def gaps() -> list[_Plan]:
            out = []
            for p in plans:
                self._refresh(p)
                if C.drain_needed(p.run.gap(cutoff)):
                    out.append(p)
            return out

        pending = gaps()
        if not pending:
            return "not_needed"
        deadline = self.monotonic() + self.drain_bound_s
        while pending:
            live = [a for p in pending for a in p.attachments if not a.stream.eos]
            if not live:
                return "ended"
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return "expired"
            with self.cond:
                self.cond.wait(timeout=remaining)
            pending = gaps()
        return "completed"

    # --- close ---------------------------------------------------------------------------------

    def close(self) -> None:
        """Terminate and reap every process this collector started; idempotent; runs on every
        path the harness takes (its `finally`), interruptions included."""
        with self.lock:
            self.closed = True
            streams = [a.stream for a in self.attachments] + list(self.audits)
        for s in streams:
            try:
                _terminate(s.proc, self.grace_s)
                s.thread.join(timeout=self.grace_s)
                s.err_thread.join(timeout=self.grace_s)
            finally:
                for pipe in (getattr(s.proc, "stdout", None), getattr(s.proc, "stderr", None)):
                    try:
                        if pipe is not None:
                            pipe.close()
                    except Exception:  # noqa: BLE001
                        pass


def plan_previous(plan: _Plan) -> bool:
    return plan.audit_args is not None and "--previous" in plan.audit_args
