"""The pre-M14 qualification service (decision 0047 §10, §11; A2, A11, A18, A19.1-A19.4, A19.7).
No command reaches it yet: the `safeops campaign qualify` CLI that wires its live inputs (the
evidence gatherer, the M11C family state, the real one-record replay) is M14B-3b's.

**One attempt, in this order.** Nothing provider- or cluster-facing happens before the attempt
start is durably retained, and nothing provider-facing before the agent-stage marker is.
1. reconstruct the qualification from disk (no in-memory authority) and finish any interrupted
   attempt first (`recover`): a stale acceptance is abandoned (A3), never reused;
2. provenance first (Repair 1, F-1): with HEAD at the frozen commit and a clean tree, C1-C4
   QUALIFIED at the current HEAD (A19.1), else refuse with nothing recorded; a provenance
   failure is never refused here, it goes through the admission below (condition 6);
3. reserve (attempt and run ids), then admission through the reviewed boundary
   (`qualification.admit`: the M14B-2 evaluator, anchor and ledger from the retained manifest,
   the current provider identity per A19.7); a refusal and its STOP are one publication and
   consume no attempt (A18.5);
4. retain `attempt_started` (the one event that consumes an attempt);
5. a fresh runner from the process's once-bound conditions on the final record path
   (`is_pilot_run = false`, Q-A), its record routed to `records/<reserved run id>.json` in this
   qualification's directory, its agent stage behind the durable marker and call journal;
6. the outcome from durable evidence: the record (strictly validated; §10's criteria, never
   effectiveness or harm) or no record (A19.3), then the accounting from the durable journal
   (A19.4), then the STOP every failed attempt requires (A19.2) and any overrun STOP (A18.4);
7. a success ends attempt-making at once; the qualification closes `succeeded` (campaign-opening
   authority) only once every retained started attempt is RECONCILED, no STOP holds it back
   and its reconciliation evidence is consistent (owner ruling, Repair 1, F-2; NB-2).

**Restart (A19.3).** A started attempt with no retained outcome: a valid record at its reserved
path supplies the outcome (recovered = true); otherwise it is a no-record attempt with reason
`unknown`, after the agent stage iff its marker exists or can't be read, and RECONCILED at $0
only when the marker is provably absent (no request can precede a durable marker). Either way a
started attempt without a success is a failed attempt and stops (A19.2).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.durable import (
    AgentStageMarker,
    CallJournal,
    DurableEvidenceError,
    MarkerState,
    read_journal,
    read_regular,
)
from safeops.experiment.campaign.evidence import read_capacity_proofs
from safeops.experiment.campaign.execution.criteria import evaluate
from safeops.experiment.campaign.execution.identity import current_provider_section
from safeops.experiment.campaign.execution.pricing import Priced, price_rows
from safeops.experiment.campaign.execution.provider import guarded_agent_factory
from safeops.experiment.campaign.execution.wiring import (
    AttemptWiring,
    ProcessConditions,
    RunnerLifecycle,
    final_runner,
)
from safeops.experiment.campaign.freeze import parse_freeze, read_freeze
from safeops.experiment.campaign.manifest import Accounting, NoRecordReason, ReviewDisposition
from safeops.experiment.campaign.oplock import qualification_operation
from safeops.experiment.unit import RunUnit

MARKER_SUBDIR = "attempt"  # the marker and the journal live in attempts/<attempt_id>/
AUDIT_SUBDIR = "executor-audit"


def _at(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def one_record_population(run_id: str, sha256: str) -> bytes:
    """The 0045 §4.1 population file of exactly one record (for the one-record replay)."""
    return (
        json.dumps(
            {"records": [{"run_id": run_id, "sha256": sha256}]},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        + b"\n"
    )


@dataclass(frozen=True)
class AttemptResult:
    attempt_id: str
    run_id: str
    admitted: bool
    status: str | None  # completed | discarded | no_record; None if refused
    succeeded: bool
    criteria: dict | None
    accounting: Accounting | None
    cost_usd: str | None


class QualificationService:
    def __init__(
        self,
        *,
        root: Path,
        campaign_dir: Path,
        conditions: ProcessConditions,
        surface: Callable[[], q.FamilySurface],
        evidence: Callable[[], dict],
        replay_integrity: Callable[[Path, Path, Path], bool],
        rate_rows: Callable[[], tuple],
        runner_factory: Callable[[AttemptWiring], object] | None = None,
        agent_factory: Callable[[AgentStageMarker, CallJournal], Callable] = guarded_agent_factory,
        environ: Mapping[str, str] = os.environ,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] | None = None,
        qdir: Path | None = None,
    ) -> None:
        import uuid

        self.root = Path(root)
        self.campaign_dir = Path(campaign_dir)
        self.conditions = conditions
        self._surface = surface
        self._evidence = evidence
        self._replay = replay_integrity
        self._rate_rows = rate_rows
        self._agent_factory = agent_factory
        self._environ = environ
        self._clock = clock
        self._new_id = new_id or (lambda: str(uuid.uuid4()))
        self.lifecycle = RunnerLifecycle(
            runner_factory or (lambda wiring: final_runner(self.conditions, wiring))
        )
        self.qdir = None if qdir is None else Path(qdir)

    # --- reading -------------------------------------------------------------------------------

    def _now(self) -> tuple[datetime, str]:
        t = self._clock()
        return t, _at(t)

    def load(self) -> q.Loaded:
        if self.qdir is None:
            raise q.QualificationRefused("no qualification is open in this service")
        if self.qdir.parent.resolve() != self.root.resolve():
            raise q.QualificationRefused("the qualification directory is not under its root")
        return q.read(self.qdir)

    def _freeze(self):
        return parse_freeze(read_freeze(self.campaign_dir).raw)

    # --- open ----------------------------------------------------------------------------------

    @qualification_operation  # B3b-2a N-8: campaign lock, then the qualification lock
    def open(self) -> q.Loaded:
        loaded = q.open_qualification(
            self.root, self.campaign_dir, surface=self._surface(), at=self._now()[1]
        )
        self.qdir = loaded.qdir
        return loaded

    # --- admission inputs ----------------------------------------------------------------------

    def _admission_inputs(self) -> tuple[dict, tuple[bytes, ...]]:
        proofs = read_capacity_proofs(self.campaign_dir)
        evidence = dict(self._evidence())
        # A19.7: the current identity is the retained declaration, present only while the
        # provider key's environment variable exists (never its value).
        evidence["provider"] = current_provider_section(proofs, self._environ)
        return evidence, proofs

    # --- one attempt ---------------------------------------------------------------------------

    @qualification_operation  # B3b-2a N-8: campaign lock, then the qualification lock
    def attempt(self) -> AttemptResult:
        loaded = self._recover()
        why = loaded.state.may_reserve()
        pending = loaded.state.pending()
        if pending is None and why is not None:
            raise q.QualificationRefused(why)
        surface = self._surface()
        # Repair 1, F-1: provenance first. Only at the frozen HEAD with a clean tree does a
        # family-state failure refuse here (nothing recorded); a provenance failure is reserved
        # and goes through the M14B-2 evaluator (condition-6 refusal and STOP, A19.5).
        pre = q.precheck(surface, frozen_commit=loaded.state.campaign_commit)
        if pre.family:
            raise q.QualificationRefused(
                f"C1-C4 are not QUALIFIED at HEAD: {', '.join(pre.family)}"
            )
        if pending is None:
            loaded = q.reserve(
                loaded, attempt_id=self._new_id(), run_id=self._new_id(), at=self._now()[1]
            )
        attempt = loaded.state.pending()
        evidence, proofs = self._admission_inputs()
        now, at = self._now()
        admission = q.admit(
            loaded,
            campaign_dir=self.campaign_dir,
            surface=surface,
            evidence=evidence,
            capacity_proofs=proofs,
            now=now,
            at=at,
        )
        loaded = admission.loaded
        if not admission.decision.accepted:
            return AttemptResult(
                attempt.attempt_id, attempt.run_id, False, None, False, None, None, None
            )
        loaded = q.start(loaded, at=self._now()[1])  # durable before anything runs
        self._execute(loaded, loaded.state.attempts[attempt.attempt_id])
        return self._finish(attempt.attempt_id)

    def _attempt_dir(self, attempt_id: str) -> Path:
        return q.attempt_dir(self.qdir, attempt_id)

    def _marker(self, a: q.QAttempt) -> AgentStageMarker:
        return AgentStageMarker(
            self._attempt_dir(a.attempt_id),
            attempt_id=a.attempt_id,
            run_id=a.run_id,
            clock=lambda: self._now()[1],
        )

    def _execute(self, loaded: q.Loaded, a: q.QAttempt) -> None:
        marker = self._marker(a)
        journal = CallJournal(
            self._attempt_dir(a.attempt_id),
            attempt_id=a.attempt_id,
            run_id=a.run_id,
            clock=lambda: self._now()[1],
        )
        factory = self._agent_factory(marker, journal)
        if (
            getattr(factory, "marker", None) is not marker
            or getattr(factory, "journal", None) is not journal
        ):
            raise q.QualificationRefused("the agent stage is not behind this attempt's marker")
        wiring = AttemptWiring(
            run_id=a.run_id,
            records_dir=loaded.qdir / q.RECORDS_DIR,
            audit_root=self._attempt_dir(a.attempt_id) / AUDIT_SUBDIR,
            agent_factory=factory,
        )
        runner = self.lifecycle.runner_for(wiring)
        fault_id, fault_seed, trial_index = loaded.state.unit
        try:
            runner.run(RunUnit(fault_id, fault_seed, trial_index), run_id=a.run_id)
        except Exception:
            pass  # the outcome is judged below from durable evidence only, never from the error

    # --- outcome, accounting and STOPs from durable evidence -----------------------------------

    def _record_bytes(self, a: q.QAttempt) -> bytes | None:
        path = self.qdir / q.record_relpath(a.run_id)
        try:
            return read_regular(path, limit=1 << 26)
        except FileNotFoundError:
            return None
        except (OSError, DurableEvidenceError):
            return None  # not a valid record at its reserved path

    def _outcome_fields(self, a: q.QAttempt, *, recovered: bool) -> tuple[dict, bytes | None]:
        from safeops.experiment.schema import RecordValidationError, validate_record_json

        raw = self._record_bytes(a)
        record = None
        if raw is not None:
            try:
                record = validate_record_json(raw.decode("utf-8"))
            except (UnicodeDecodeError, RecordValidationError, RecursionError, ValueError):
                record = None
            if record is not None and record.run_id != a.run_id:
                record = None
        if record is None:  # no valid record at the reserved path: A19.3
            entered = self._marker(a).agent_stage_entered()
            return {
                "status": "no_record",
                "record_path": None,
                "record_sha256": None,
                "no_record": {
                    "reason": NoRecordReason.UNKNOWN.value,
                    "agent_stage_entered": entered,
                },
                "criteria": None,
                "succeeded": False,
                "recovered": recovered,
            }, None
        digest = hashlib.sha256(raw).hexdigest()
        status = "discarded" if record.discarded else "completed"
        criteria = evaluate(
            raw,
            freeze=self._freeze(),
            run_id=a.run_id,
            replay_integrity=lambda: self._one_record_replay(a, digest),
        )
        return {
            "status": status,
            "record_path": q.record_relpath(a.run_id),
            "record_sha256": digest,
            "no_record": None,
            "criteria": criteria,
            "succeeded": status == "completed" and all(criteria.values()),
            "recovered": recovered,
        }, raw

    def _one_record_replay(self, a: q.QAttempt, digest: str) -> bool:
        adir = self._attempt_dir(a.attempt_id)
        adir.mkdir(parents=True, exist_ok=True)
        population = adir / "replay-population.json"
        if not population.exists():
            population.write_bytes(one_record_population(a.run_id, digest))
        if population.read_bytes() != one_record_population(a.run_id, digest):
            return False
        # Replay never overwrites: each evaluation (a restart re-evaluates) gets its own output.
        n = len(list(adir.glob("replay-output-*.json")))
        out = adir / f"replay-output-{n}.json"
        return self._replay(population, self.qdir / q.RECORDS_DIR, out) is True

    def _price(self, a: q.QAttempt, raw: bytes | None, outcome: dict) -> Priced:
        """A19.3/A19.4: accounting from the durable journal only. A no-record attempt is $0
        only when its marker is provably absent (and its journal empty); after the agent stage
        it stays UNRECONCILED with its PARTIAL known amount."""
        from safeops.experiment.schema import validate_record_json

        try:
            rows = read_journal(
                self._attempt_dir(a.attempt_id), attempt_id=a.attempt_id, run_id=a.run_id
            )
        except DurableEvidenceError:
            return Priced(Accounting.UNRECONCILED, None, 0)  # unreadable evidence: fail closed
        adapter = self.conditions.bound().adapter
        if raw is None:
            if self._marker(a).state() is MarkerState.ABSENT:
                if rows:
                    return Priced(Accounting.UNRECONCILED, None, len(rows))
                return Priced(Accounting.RECONCILED, "0", 0)
            started = self._started_at(a)
            known = price_rows(rows, adapter=adapter, started_at=started, rate_rows=self._rate_rows)
            return Priced(Accounting.UNRECONCILED, known.cost_usd, len(rows))
        record = validate_record_json(raw.decode("utf-8"))
        if [r.model_dump() for r in record.model_calls or []] != list(rows):
            return Priced(Accounting.UNRECONCILED, None, len(rows))  # ledgers disagree: fail closed
        return price_rows(
            rows, adapter=adapter, started_at=record.started_at, rate_rows=self._rate_rows
        )

    def _started_at(self, a: q.QAttempt) -> datetime:
        loaded = self.load()
        for e in q.parse(loaded.raw):
            if e["kind"] == q.QEventKind.STARTED.value and e["attempt_id"] == a.attempt_id:
                return datetime.fromisoformat(e["at"].replace("Z", "+00:00"))
        raise q.QualificationError("the attempt has no retained start")

    def _finish(self, attempt_id: str, *, recovered: bool = False) -> AttemptResult:
        loaded = self.load()
        a = loaded.state.attempts[attempt_id]
        raw = None
        if a.stage is q.QStage.STARTED:
            fields, raw = self._outcome_fields(a, recovered=recovered)
            loaded = q.record_outcome(loaded, at=self._now()[1], **fields)
            a = loaded.state.attempts[attempt_id]
        elif a.outcome is not None and a.outcome["record_path"] is not None:
            raw = self._record_bytes(a)
        if a.accounting is None:
            priced = self._price(a, raw, a.outcome)
            loaded = q.record_accounting(
                loaded,
                attempt_id=attempt_id,
                accounting=priced.accounting,
                cost_usd=priced.cost_usd,
                at=self._now()[1],
            )
            a = loaded.state.attempts[attempt_id]
        loaded = self._settle(loaded)
        o = a.outcome
        return AttemptResult(
            attempt_id,
            a.run_id,
            True,
            o["status"],
            o["succeeded"],
            o["criteria"],
            a.accounting,
            a.cost_usd,
        )

    def _settle(self, loaded: q.Loaded) -> q.Loaded:
        """Record every required STOP, then close a success only once it authorizes campaign
        opening (Repair 1, F-2: every retained started attempt RECONCILED, no STOP, no
        termination, the cap not exhausted) and its reconciliation evidence is consistent with
        its accounting (NB-2). Until then the success stays retained, attempt-making stays
        ended, and the qualification stays open; an inconsistency is reported by `status`."""
        while loaded.state.required_stops:
            loaded = q.record_required_stop(loaded, at=self._now()[1])
        if (
            loaded.state.close_basis_available() is q.QCloseBasis.SUCCEEDED
            and not q.reconciliation_problems(loaded)
        ):
            loaded = q.close(loaded, at=self._now()[1])
        return loaded

    # --- restart -------------------------------------------------------------------------------

    @qualification_operation  # B3b-2a N-8: campaign lock, then the qualification lock
    def recover(self) -> q.Loaded:
        """Finish whatever an interrupted process left, from durable evidence only."""
        return self._recover()

    def _recover(self) -> q.Loaded:
        loaded = self.load()
        pending = loaded.state.pending()
        if pending is not None and pending.stage is q.QStage.ACCEPTED:
            loaded = q.abandon(loaded, at=self._now()[1])  # a stale acceptance is no authority
        elif pending is not None and pending.stage is q.QStage.STARTED:
            self._finish(pending.attempt_id, recovered=True)
            loaded = self.load()
        for aid in loaded.state.order:  # an outcome whose accounting was not yet retained
            a = loaded.state.attempts[aid]
            if a.stage is q.QStage.FINISHED and a.accounting is None:
                self._finish(aid)
                loaded = self.load()
        return self._settle(loaded)

    # --- owner operations ----------------------------------------------------------------------

    @qualification_operation  # B3b-2a N-8: campaign lock, then the qualification lock
    def review(
        self, *, stop_seq: int, disposition: ReviewDisposition, note: str | None
    ) -> q.Loaded:
        loaded = q.review(
            self.load(), stop_seq=stop_seq, disposition=disposition, note=note, at=self._now()[1]
        )
        return self._settle(loaded)

    @qualification_operation  # B3b-2a N-8: campaign lock, then the qualification lock
    def reconcile(self, rec: rc.Reconciliation) -> q.Loaded:
        return self._settle(rc.reconcile_qualification(self.load(), rec))

    @qualification_operation  # B3b-2a N-8: campaign lock, then the qualification lock
    def close_failed(self) -> q.Loaded:
        loaded = self.load()
        if loaded.state.close_basis_available() is not q.QCloseBasis.FAILED:
            raise q.QualificationRefused("only a terminated qualification closes as failed")
        return q.close(loaded, at=self._now()[1])

    def status(self) -> dict:
        loaded = self.load()
        s = loaded.state
        return {
            "freeze_sha256": s.freeze_sha256,
            "started_attempts": s.started,
            "succeeded_attempt": s.succeeded_attempt,
            "closed": None if s.closed is None else s.closed["basis"],
            "unresolved_stops": sorted(s.unresolved),
            "required_stops": [r.trigger_seq for r in s.required_stops],
            "trusted_run_ids": sorted(s.trusted_run_ids()),
            "reconciliation_problems": list(
                rc.verify_accounting(s.reconciliations, loaded.qdir / q.RECONCILIATIONS_DIR)
            ),
        }
