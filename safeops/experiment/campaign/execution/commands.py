"""The `safeops campaign` command flows (decision 0047 A19.9, A19.1, A19.2, A19.6, A8, §19; the
B3b-2a handover's QR-N1, BIND-N1, WIRE-N1 and Repair 2 additions). M14B-3b-2b-1.

Each flow delegates to the reviewed domain service and reports what it retained. None adds a
rule, a state or an accounting of its own: authority is reconstructed from disk by the service
under its own lock (N-8); a flow never takes a campaign lock itself, so no flow can nest one in
reverse. Each service the flow calls takes it (`@campaign_operation`); for `run`, that is the
do-nothing dispatcher (`do_nothing._Dispatch.run`), which holds the one campaign lock while it runs
the Phase-A body or the do-nothing block inside it. Every result names one `Code`, keeping these
apart:
- `REFUSED` (12): refused before any effect of this command (a held lock, missing or unreadable
  evidence, a live reading that couldn't be made, no authority);
- `STOP` (13): a retained STOP (campaign, qualification, or an M11C family stop) awaits an owner
  review;
- `OPERATOR` (14): an operator action is needed and no unit was charged: a rebuild to run, a bound
  rebuild to conclude, the worker's quarantine (Exit.WORKER_QUARANTINED), reconciliation, or a
  `qualify` that stopped after it had acted (its refresh lifecycle ran, C1-C4 evidence may be
  retained): never "nothing written", and its retained evidence stands;
- `TERMINATED` (15): the owner terminated;
- `INTEGRITY` (16): retained evidence is contradictory or malformed (fail-closed; BIND-N1);
- `CLUSTER` (5): a guarded cluster command, credential or environment state refused;
- `OK` (0): the command's completed state.

**Qualification order (QR-N1; A8, A19.1, §19).** `qualify` first finishes whatever an interrupted
qualification left (evidence only). It does nothing further when the qualification is closed, has
succeeded (attempt-making ends, A19.2), holds a STOP, or may not reserve. Otherwise, and only
then, in this order: 1. the pre-qualification refresh (PreQualificationRefresh: the authorized
full rebuild lifecycle, then B3b-1's verify_bootstrap); 2. the C1-C4 requalification through the
M11B-4b harness (its global preflight, then each family in order; a refresh is a new
infrastructure baseline, so each family must qualify again, 0033 §A4); 3. the qualification
(opened if not yet, then one attempt through B3a's service, which refuses admission unless C1-C4
are QUALIFIED at the current HEAD). Any failure ends the flow before the next step. A refusal
before step 1 acts is `REFUSED`; once step 1 has run, a later refusal or a failed step is reported
as `OPERATOR`, never as `REFUSED`'s "before any effect" (M14B-3b-2b-1 Repair 1, review F-02).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path

from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.durable import DurableEvidenceError
from safeops.experiment.campaign.execution.phase_a import Exit, PhaseACampaign, PhaseARefused
from safeops.experiment.campaign.execution.production import (
    LiveReadError,
    Production,
    present_qualification_dir,
)
from safeops.experiment.campaign.execution.quarantine import (
    QuarantineBindingError,
    RefreshRefused,
    WorkerQuarantineError,
    read_worker_ledger,
)
from safeops.experiment.campaign.execution.rebuild import (
    CampaignRebuild,
    QuarantineRecovered,
    RebuildRefused,
)
from safeops.experiment.campaign.execution.wiring import WiringError
from safeops.experiment.campaign.freeze import FreezeError, read_freeze
from safeops.experiment.campaign.manifest import (
    ManifestError,
    RebuildResult,
    ReviewDisposition,
    UnitDisposition,
)
from safeops.experiment.campaign.opening import OpeningRefused
from safeops.experiment.campaign.oplock import LockError


class Code(IntEnum):
    OK = 0
    CLUSTER = 5
    REFUSED = 12
    STOP = 13
    OPERATOR = 14
    TERMINATED = 15
    INTEGRITY = 16


@dataclass(frozen=True)
class Outcome:
    code: Code
    lines: tuple[str, ...] = field(default_factory=tuple)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _cluster_errors() -> tuple[type[BaseException], ...]:
    from safeops.cluster import CommandError, CredentialError, GuardError
    from safeops.environment.manager import EnvironmentStateError

    return (CredentialError, GuardError, CommandError, EnvironmentStateError)


def classify(exc: BaseException) -> Code | None:
    """The result class of a domain exception, or None (not a campaign refusal: re-raised)."""
    if isinstance(exc, LockError | OpeningRefused | PhaseARefused | RebuildRefused):
        return Code.REFUSED
    if isinstance(exc, rb.NoRebuildAuthority | q.QualificationRefused | RefreshRefused):
        return Code.REFUSED
    if isinstance(exc, LiveReadError | FreezeError | rc.ReconciliationError):
        return Code.REFUSED
    if isinstance(exc, ManifestError | QuarantineBindingError | WorkerQuarantineError):
        return Code.INTEGRITY  # incl. B1's StateError and B3a's QualificationError
    if isinstance(exc, DurableEvidenceError | rb.BindingError | WiringError):
        return Code.INTEGRITY
    if isinstance(exc, _cluster_errors()):
        return Code.CLUSTER
    return None


def guarded(flow: Callable[[], Outcome]) -> Outcome:
    """Run a flow; a campaign refusal becomes its Outcome, anything else propagates."""
    try:
        return flow()
    except Exception as exc:
        code = classify(exc)
        if code is None:
            raise
        return Outcome(code, (f"{type(exc).__name__}: {exc}",))


# --- shared reads ---------------------------------------------------------------------------


def _manifest_bytes(prod: Production) -> bytes:
    path = prod.where.manifest_path
    if path.is_symlink() or not path.is_file():
        raise PhaseARefused("no regular campaign manifest: open the campaign first")
    return path.read_bytes()


def _status_service(prod: Production) -> PhaseACampaign:
    """A Phase-A service for its read-only `status()` only (no reader, verifier or runner is
    ever reached by status)."""
    return PhaseACampaign(
        campaign_dir=prod.where.campaign_dir,
        qualification_root=prod.where.qualification_root,
        conditions=prod.conditions,
        evidence=_unused,
        rate_rows=_unused,
        instance=_unused,
        verifier=None,
        environ=prod.environ,
    )


def _unused(*_a, **_k):
    raise RuntimeError("a read-only status never observes live state")


# --- status (read-only: no lock, no write, no live contact) ----------------------------------


def status(prod: Production) -> dict:
    where = prod.where
    out: dict = {
        "campaign_dir": str(where.campaign_dir),
        "qualification_root": str(where.qualification_root),
    }
    try:
        out["freeze_sha256"] = read_freeze(where.campaign_dir).sha256
    except FreezeError as exc:
        out["freeze_sha256"] = None
        out["freeze_problem"] = str(exc) or type(exc).__name__
    out["qualification"] = _qualification_status(prod)
    if not (where.manifest_path.exists() or where.manifest_path.is_symlink()):
        out["campaign"] = {"opened": False}
        return out
    campaign: dict = {"opened": True}
    try:
        campaign["phase_a"] = _status_service(prod).status()
    except Exception as exc:
        code = classify(exc)
        if code is None:
            raise
        campaign["phase_a_problem"] = f"{type(exc).__name__}: {exc}"
    campaign["rebuild"] = _rebuild_status(prod)
    campaign["worker_quarantine"] = _ledger_status(prod)
    out["campaign"] = campaign
    return out


def _qualification_status(prod: Production) -> dict:
    qdir = present_qualification_dir(prod.where)
    if qdir is None:
        return {"state": "no freeze, so no qualification directory"}
    if not (qdir.exists() or qdir.is_symlink()):
        return {"state": "no qualification under the present freeze"}
    if qdir.is_dir() and not qdir.is_symlink() and not (qdir / q.MANIFEST_NAME).exists():
        return {
            "state": "empty qualification directory (N-5): a crash between its creation and the"
            " opening publish; it blocks a retry until an operator removes it after confirming no"
            " campaign operation is running"
        }
    try:
        loaded = q.read(qdir)
    except (q.QualificationRefused, ManifestError) as exc:
        return {"state": "unreadable", "problem": f"{type(exc).__name__}: {exc}"}
    s = loaded.state
    return {
        "state": "closed" if s.closed is not None else "open",
        "closed": None if s.closed is None else s.closed["basis"],
        "started_attempts": s.started,
        "succeeded_attempt": s.succeeded_attempt,
        "unresolved_stops": sorted(s.unresolved),
        "required_stops": [r.trigger_seq for r in s.required_stops],
        "may_reserve": s.may_reserve(),
        "success_authority_problems": list(q.success_authority_problems(loaded)),
    }


def _rebuild_status(prod: Production) -> dict:
    try:
        raw = _manifest_bytes(prod)
        trusted = _status_service(prod).trusted_run_ids(raw)
        rs = CampaignRebuild(
            campaign_dir=prod.where.campaign_dir,
            repo_root=prod.where.repo_root,
            backend=None,
            topology_sha256="",
            qualification_run_ids=trusted,
        ).status()
    except Exception as exc:
        code = classify(exc)
        if code is None:
            raise
        return {"problem": f"{type(exc).__name__}: {exc}"}
    return {
        "authority": None if rs.authority is None else rs.authority.kind.value,
        "no_authority": rs.no_authority,
        "unconcluded_binding": None if rs.unconcluded is None else rs.unconcluded.binding_id,
        "consumed_stops": sorted(rs.consumed_stops),
        "obligation_outstanding": rs.obligation_outstanding,
        "necessity_count": rs.necessity_count,
    }


def _ledger_status(prod: Production) -> dict:
    try:
        ledger = read_worker_ledger(prod.where.campaign_dir)
    except WorkerQuarantineError as exc:
        return {
            "state": "unreadable (WQL-N1): fail-closed; every campaign run (Phase A and"
            " do-nothing) refuses: STOP for the owner's decision (OD-9); no automatic recovery;"
            " never edit or delete ledger files",
            "problem": str(exc),
        }
    return {"state": "readable", "unresolved_observed": list(ledger.unresolved())}


# --- open ------------------------------------------------------------------------------------


def open_campaign(prod: Production) -> Outcome:
    opened = prod.open(at=_now())
    o = opened.state.opened
    verb = "opened" if opened.created else "already opened identically (nothing written)"
    return Outcome(
        Code.OK,
        (
            f"campaign {verb}: commit {o['campaign_commit']}, cluster instance"
            f" {o['cluster_instance']}, freeze {o.get('freeze_sha256')}",
        ),
    )


# --- run -------------------------------------------------------------------------------------

_EXIT_CODES = {
    Exit.PHASE_A_COMPLETE: Code.OK,
    Exit.CLOSED: Code.OK,
    Exit.STOPPED: Code.STOP,
    Exit.REBUILD_REQUIRED: Code.OPERATOR,
    Exit.REBUILD_IN_PROGRESS: Code.OPERATOR,
    Exit.WORKER_QUARANTINED: Code.OPERATOR,
    Exit.TERMINATED: Code.TERMINATED,
}

_EXIT_TEXT = {
    Exit.PHASE_A_COMPLETE: "every Phase-A position is resolved; run `safeops campaign run` again"
    " to execute the do-nothing block (DN-OD-3); `safeops campaign close` (B1's fold) refuses"
    " until it is resolved",
    Exit.CLOSED: "the campaign is closed",
    Exit.STOPPED: "a STOP awaits its owner review (`safeops campaign review`)",
    Exit.REBUILD_REQUIRED: "a rebuild obligation is outstanding: run `safeops campaign rebuild`",
    Exit.REBUILD_IN_PROGRESS: "a bound or recorded-but-unconcluded rebuild must be concluded"
    " first: run `safeops campaign rebuild`",
    Exit.WORKER_QUARANTINED: "the worker's own quarantine is unresolved; no unit was charged",
    Exit.TERMINATED: "the owner terminated the campaign; nothing more is executed",
}


def run(prod: Production) -> Outcome:
    """Phase A until it is complete; the next run after Phase-A completion executes the do-nothing
    block (DN-OD-3). The do-nothing service decides which, under its one campaign lock (N-8)."""
    from safeops.experiment.campaign.execution.do_nothing import (
        DN_EXIT_TEXT,
        Branch,
        DNExit,
        run_campaign,
    )

    done = run_campaign(prod)
    svc, report = done.service, done.report
    if done.branch is Branch.PHASE_A:
        lines = [
            f"attempt position {a.position} unit {list(a.unit)} attempt {a.attempt_number}:"
            f" admitted={a.admitted} status={a.status} accounting="
            f"{None if a.accounting is None else a.accounting.value} cost_usd={a.cost_usd}"
            f" quarantine={None if a.quarantine is None else a.quarantine.value}"
            for a in report.attempts
        ]
        lines.append(f"exit {report.exit.value}: {_EXIT_TEXT[report.exit]}")
        if report.exit is Exit.WORKER_QUARANTINED and svc.refusal_detail:
            lines.append(f"detail: {svc.refusal_detail}")
        return Outcome(_EXIT_CODES[report.exit], tuple(lines))
    lines = [  # the do-nothing block's report (no accounting: it has no provider)
        f"attempt do-nothing position {a.position} unit {list(a.unit)} attempt"
        f" {a.attempt_number}: admitted={a.admitted} status={a.status}"
        f" quarantine={None if a.quarantine is None else a.quarantine.value}"
        for a in report.attempts
    ]
    lines.append(f"exit {report.exit.value}: {DN_EXIT_TEXT[report.exit]}")
    if report.exit is DNExit.WORKER_QUARANTINED and svc.refusal_detail:
        lines.append(f"detail: {svc.refusal_detail}")
    if report.exit is DNExit.DO_NOTHING_COMPLETE:
        return Outcome(Code.OK, tuple(lines))
    return Outcome(_EXIT_CODES[Exit(report.exit.value)], tuple(lines))


# --- rebuild ---------------------------------------------------------------------------------


def rebuild(prod: Production) -> Outcome:
    raw = _manifest_bytes(prod)
    trusted = _status_service(prod).trusted_run_ids(raw)
    result = prod.rebuild(trusted).run()
    if isinstance(result, QuarantineRecovered):
        verified = result.result is RebuildResult.VERIFIED
        return Outcome(
            Code.OK if verified else Code.STOP,
            (
                f"recovered the runner-quarantine rebuild of reservation {result.reservation_id}"
                f" by re-verification only (no physical rebuild): {result.result.value}"
                + (f" ({', '.join(result.problems)})" if result.problems else ""),
            ),
        )
    if result.result is None:
        return Outcome(
            Code.TERMINATED,
            (f"rebuild {result.binding.binding_id} stays bound and unrecorded (terminated)",),
        )
    verified = result.result is RebuildResult.VERIFIED
    return Outcome(
        Code.OK if verified else Code.STOP,
        (
            f"rebuild {result.binding.binding_id}: {result.result.value}"
            f" (resumed={result.resumed}, physical mutation in this call={result.mutated})"
            + (f" problems: {', '.join(result.problems)}" if result.problems else ""),
        ),
    )


# --- qualify (QR-N1) -------------------------------------------------------------------------


def _qualification_gate(loaded: q.Loaded) -> Outcome | None:
    """Why no new qualification attempt is made now (and so no refresh either), or None."""
    s = loaded.state
    if s.closed is not None:
        if s.closed["basis"] == q.QCloseBasis.SUCCEEDED.value:
            return Outcome(Code.OK, ("the qualification is closed: succeeded",))
        return Outcome(Code.TERMINATED, (f"the qualification is closed: {s.closed['basis']}",))
    if s.terminated_by is not None:
        return Outcome(Code.TERMINATED, ("the owner terminated the qualification",))
    if s.succeeded_attempt is not None:
        problems = ", ".join(q.success_authority_problems(loaded)) or "none"
        return Outcome(
            Code.OPERATOR,
            (
                f"attempt {s.succeeded_attempt} succeeded; no further attempt is made (A19.2);"
                f" opening authority is withheld until: {problems}",
            ),
        )
    if s.stopped():
        return Outcome(
            Code.STOP, ("a qualification STOP awaits its owner review (`safeops campaign review`)",)
        )
    why = s.may_reserve()
    if why is not None:
        return Outcome(Code.REFUSED, (why,))
    return None


def qualify(
    prod: Production,
    harness: Callable[[], object],
    families: Callable[[object], tuple],
    replay_integrity: Callable[[Path, Path, Path], bool],
) -> Outcome:
    svc = prod.qualification(families, replay_integrity)
    if svc.qdir is not None:
        loaded = svc.recover()
        s = loaded.state
        pending = s.pending()
        if (
            pending is not None
            and pending.stage is q.QStage.RESERVED  # no admission event
            and s.closed is None
            and s.terminated_by is None
            and not s.stopped()  # a STOP is reviewed first, never skipped (A15.2)
        ):
            # QRRF1-R2: abandon the never-admitted reservation from durable state only, as its
            # own N-8 operation that re-reads the manifest under its locks, then stop for the
            # operator. Nothing live runs in this invocation.
            from safeops.experiment.campaign.manifest import Accounting
            from safeops.experiment.campaign.oplock import qualification_operation

            reserved = pending.attempt_id

            @qualification_operation  # N-8: the campaign lock, then the qualification lock
            def abandon_reserved(service) -> q.Loaded:
                current = service.load()
                c = current.state
                p = c.pending()
                if (
                    p is None
                    or p.attempt_id != reserved
                    or p.stage is not q.QStage.RESERVED
                    or c.closed is not None
                    or c.terminated_by is not None
                    or c.stopped()
                ):
                    raise q.QualificationRefused(
                        f"the pending qualification reservation {reserved} changed before it"
                        " could be abandoned; nothing written: run `safeops campaign qualify`"
                        " again"
                    )
                return q.abandon(current, at=_now())

            after = abandon_reserved(svc).state
            unreconciled = [
                aid
                for aid in after.order
                if after.attempts[aid].accounting is Accounting.UNRECONCILED
            ]
            return Outcome(
                Code.OPERATOR,
                (
                    f"abandoned qualification reservation {reserved}: it was never admitted, so it"
                    " is not an attempt (A3, A18.5); nothing else was recorded and nothing live"
                    " ran",
                    "UNRECONCILED qualification attempts: " + (", ".join(unreconciled) or "none"),
                    "next: reconcile any UNRECONCILED qualification attempt (`safeops campaign"
                    " reconcile --manifest qualification`), then run `safeops campaign qualify`"
                    " again",
                ),
            )
        gate = _qualification_gate(loaded)
        if gate is not None:
            return gate
    # 1. refresh/bootstrap. A refusal raised by the refresh itself (a held lock, an open campaign,
    # an unreadable freeze) comes before its rebuild lifecycle and stays REFUSED; from the moment
    # it returns, this command has acted, so every later stop is reported after-effect (F-02).
    problems = prod.refresh().run()
    if problems:
        return _after_effect([], "the pre-qualification refresh failed: " + ", ".join(problems))
    lines = ["pre-qualification refresh: verified"]
    try:
        out = _requalify_then_qualify(svc, harness, lines)
    except Exception as exc:
        if classify(exc) is not Code.REFUSED:
            raise
        return _after_effect(lines, f"{type(exc).__name__}: {exc}")
    if out.code is Code.REFUSED:  # never "refused before any effect" once the refresh ran
        return _after_effect(list(out.lines[:-1]), out.lines[-1])
    return out


AFTER_EFFECT = (
    "this qualify acted before it stopped (the pre-qualification refresh's rebuild lifecycle ran;"
    " C1-C4 evidence and the qualification manifest keep whatever was retained): not 'nothing"
    " written'; investigate, then run `safeops campaign qualify` again"
)


def _after_effect(lines: list[str], why: str) -> Outcome:
    """A qualify that stopped after its refresh acted: OPERATOR (14), never REFUSED (F-02)."""
    return Outcome(Code.OPERATOR, (*lines, why, AFTER_EFFECT))


def _requalify_then_qualify(svc, harness: Callable[[], object], lines: list[str]) -> Outcome:
    """Steps 2 and 3 of `qualify` (after the refresh verified). Its REFUSED results are
    reported by `qualify` as after-effect (OPERATOR)."""
    # 2. C1-C4 requalification (M11B-4b harness)
    from safeops.experiment.qualification.harness import QualificationRefused as M11CRefused
    from safeops.experiment.qualification.protocol import FAMILY_ORDER

    h = harness()
    try:
        preflight = h.global_preflight()
        if preflight.outcome != "pass":
            return Outcome(
                Code.REFUSED, (*lines, f"the M11C global preflight stopped: {preflight.detail}")
            )
        for family in FAMILY_ORDER:
            result = h.run_family(family, preflight)
            if result.stopped_at is not None:
                return Outcome(
                    Code.STOP,
                    (
                        *lines,
                        f"{family} stopped at {result.stopped_at}; an M11C owner review is"
                        " required (`safeops qualify-review`)",
                    ),
                )
            lines.append(f"{family}: {result.outcome}")
    except M11CRefused as exc:
        return Outcome(Code.REFUSED, (*lines, f"C1-C4 requalification refused: {exc}"))
    # 3. the qualification
    if svc.qdir is None:
        svc.open()
    attempt = svc.attempt()
    lines.append(
        f"qualification attempt {attempt.attempt_id}: admitted={attempt.admitted}"
        f" status={attempt.status} succeeded={attempt.succeeded}"
        f" accounting={None if attempt.accounting is None else attempt.accounting.value}"
    )
    gate = _qualification_gate(svc.load())
    if gate is None:  # pragma: no cover - every attempt ends in a success or a STOP (A19.2)
        return Outcome(Code.REFUSED, (*lines, "the qualification did not reach an end state"))
    return Outcome(gate.code, (*lines, *gate.lines))


# --- review and reconcile --------------------------------------------------------------------

MANIFESTS = ("campaign", "qualification")


def review(
    prod: Production,
    families: Callable[[object], tuple],
    replay_integrity: Callable[[Path, Path, Path], bool],
    *,
    manifest: str,
    stop_seq: int,
    disposition: str,
    unit_disposition: str | None,
    note: str,
) -> Outcome:
    d = ReviewDisposition(disposition)
    if manifest == "qualification":
        if unit_disposition is not None:
            return Outcome(
                Code.REFUSED, ("a qualification review takes no unit disposition (A19.1)",)
            )
        svc = prod.qualification(families, replay_integrity)
        if svc.qdir is None:
            return Outcome(Code.REFUSED, ("no qualification exists under the present freeze",))
        svc.review(stop_seq=stop_seq, disposition=d, note=note)
        return Outcome(Code.OK, (f"qualification review of STOP {stop_seq} recorded ({d.value})",))
    u = None if unit_disposition is None else UnitDisposition(unit_disposition)
    state = prod.phase_a().review(stop_seq=stop_seq, disposition=d, unit_disposition=u, note=note)
    return Outcome(
        Code.OK,
        (
            f"campaign review of STOP {stop_seq} recorded ({d.value}"
            + (f", {u.value}" if u else "")
            + f"); next: {state.next().action.value}",
        ),
    )


def reconcile(
    prod: Production,
    families: Callable[[object], tuple],
    replay_integrity: Callable[[Path, Path, Path], bool],
    *,
    manifest: str,
    attempt_id: str,
    amount_usd: str | None,
    unresolved: bool,
    source_category: str,
    reference: str,
) -> Outcome:
    """One provider-side reconciliation of one UNRECONCILED attempt (A19.4): B3a's write-once
    evidence, then its accounting, through the service's own locked operation. Neither manifest's
    reconciliation leaves evidence without its event (RV-F1 for Phase A, QR-RV1 for the
    qualification; owner rulings): a refusal writes nothing (12); evidence retained without its
    event (a crash) is completed by repeating the same input; a differing input is OPERATOR 14
    and corrupt or unverifiable retained evidence INTEGRITY 16, both with nothing written."""
    role = (
        rc.ReconciliationRole.QUALIFICATION
        if manifest == "qualification"
        else rc.ReconciliationRole.PHASE_A
    )
    rec = rc.Reconciliation(
        attempt_id=attempt_id,
        role=role,
        result=rc.ReconciliationResult.UNRESOLVED
        if unresolved
        else rc.ReconciliationResult.RECONCILED,
        amount_usd=None if unresolved else amount_usd,
        source_category=source_category,
        reference=reference,
        recorded_at=_now(),
    )
    rc.check(rec.document())  # its own shape first; error messages never quote values
    try:
        if manifest == "qualification":
            svc = prod.qualification(families, replay_integrity)
            if svc.qdir is None:
                return Outcome(Code.REFUSED, ("no qualification exists under the present freeze",))
            svc.reconcile(rec)
        else:
            prod.phase_a().reconcile(rec)
    except rc.RetainedReconciliationMismatch as exc:
        return Outcome(Code.OPERATOR, (str(exc),))
    except rc.RetainedReconciliationUnverifiable as exc:
        return Outcome(Code.INTEGRITY, (str(exc),))
    return Outcome(
        Code.OK, (f"{manifest} attempt {attempt_id}: {rec.result.value} reconciliation recorded",)
    )


def render(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=str)
