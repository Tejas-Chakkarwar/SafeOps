"""The M11D smoke coordinator (decision 0033 §A1, §A6; decision 0040).

One attempt is one critical section under one exclusive lock:

    acquire the lock
    -> scan the persisted smoke state from scratch (accounting.scan)
    -> the M11C-qualified surface: a clean tree whose HEAD is where C1-C4 are all QUALIFIED,
       through B-4b's own family_state (never a second reconstruction)
    -> admission: §A6's rule, §A1's overrun stop, the isolation declaration, the frozen unit
    -> attempt-opened: written, reloaded and validated before any provider request can occur
    -> the production runner over the frozen unit, every ledger row journaled as recorded
    -> attempt-close: accounting, failure, §A1's fourteen criteria, the record reference;
       written, reloaded and validated
    -> release the lock

A dead process leaves the lock in place; it is never broken here. A journal or close that
can't be made durable ends the attempt path with no close: the attempt stays opened, which
reconstructs as UNRECONCILED. Nothing here contacts a provider until the runner's agent stage
makes the first request through the guarded client.

The smoke takes no fault, seed, variant, model, token or budget argument: the unit and the
values are frozen in protocol.py. Its record goes under the attempt's own directory, never
data/runs/, and it never touches the pilot manifest.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from safeops.experiment.qualification.bundle import MAX_TEXT, BundleWriteError, persist
from safeops.experiment.smoke import accounting as A
from safeops.experiment.smoke import evidence as E
from safeops.experiment.smoke import protocol as S
from safeops.experiment.smoke.journal import AttemptJournal


class SmokeRefused(Exception):
    """An attempt or owner record was refused before anything was written."""


class SmokeLocked(SmokeRefused):
    """Another process holds the smoke lock: it may be mid-attempt."""


class SmokeAttemptOpen(Exception):
    """The attempt's path ended without a durable close (its journal or its close couldn't be
    written, reloaded and validated). It stays opened: UNRECONCILED until reconciled."""


# --- the M11C-qualified surface (0033 §A1) --------------------------------------------------------


@dataclass(frozen=True)
class SurfaceCheck:
    commit: str | None
    clean: bool
    infrastructure_id: str | None
    families: tuple[tuple[str, str, str], ...]  # (family, state, detail)
    problems: tuple[str, ...]


def qualified_surface(source, state, infrastructure_id) -> SurfaceCheck:
    """§A1: "the one M11C qualified, with its commit recorded and the tree clean". The tree is
    clean, and each of C1-C4 is QUALIFIED by B-4b's family_state at the current HEAD: QUALIFIED
    there only when no change since its family run touches its surface (§20.3, §A1)."""
    from safeops.experiment.qualification.protocol import FAMILY_ORDER
    from safeops.experiment.qualification.state import QUALIFIED

    commit, clean = source()
    problems = []
    if not clean or commit is None:
        problems.append("the tree isn't clean at a readable commit (0033 §A1)")
    families = []
    for family in FAMILY_ORDER:
        try:
            st, detail = state(family)
        except Exception as exc:  # unreadable qualification state is never qualified
            st, detail = "unreadable", f"{type(exc).__name__}: {exc}"
        families.append((family, st, detail[:MAX_TEXT]))
        if st != QUALIFIED:
            problems.append(f"{family} is {st} at HEAD: {detail[:300]}")
    infra = infrastructure_id()
    if infra is None:
        problems.append("no infrastructure baseline is recorded")
    return SurfaceCheck(commit, bool(clean), infra, tuple(families), tuple(problems))


# --- the attempt ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class AttemptResult:
    attempt_id: str
    close: E.AttemptClose
    state: str
    source: str | None


def _listing(directory: Path) -> tuple:
    if not directory.exists():
        return (False, ())
    return (
        True,
        tuple(
            sorted(
                (str(p.relative_to(directory)), p.stat().st_size, p.stat().st_mtime_ns)
                for p in directory.rglob("*")
            )
        ),
    )


def _digest(snapshot) -> str:
    """A fixed digest of a (listing, manifest stat) snapshot: equal snapshots, equal digests."""
    import hashlib

    return "sha256:" + hashlib.sha256(repr(snapshot).encode()).hexdigest()


def _stat(path: Path) -> tuple:
    try:
        st = path.stat()
    except FileNotFoundError:
        return (False, 0, 0)
    return (True, st.st_size, st.st_mtime_ns)


def commit_relation(
    ancestor: str, descendant: str, root: Path | None = None, runner=subprocess.run
) -> A.Relation:
    """Whether ``ancestor`` is an ancestor of, or is, ``descendant`` (0040, 2026-12-06 amendment;
    issue #10). YES or NO only when both are full 40-hex SHAs that ``git cat-file`` first proves
    are real commits, and ``git merge-base --is-ancestor`` then exits 0 (YES) or 1 (NO). Anything
    else (a malformed or missing object, another exit code, a timeout, an OSError, any runner
    failure) is UNKNOWN: never proof of absence, never proof of presence."""
    from safeops.experiment.records import REPO_ROOT

    for sha in (ancestor, descendant):
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            return A.Relation.UNKNOWN
    cwd = REPO_ROOT if root is None else root

    def code(*args: str) -> int | None:
        try:
            proc = runner(
                ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=30, check=False
            )
        except Exception:  # OSError, SubprocessError (a timeout included), anything else
            return None
        rc = getattr(proc, "returncode", None)
        return rc if type(rc) is int else None

    for sha in (ancestor, descendant):
        if code("cat-file", "-e", f"{sha}^{{commit}}") != 0:
            return A.Relation.UNKNOWN
    rc = code("merge-base", "--is-ancestor", ancestor, descendant)
    if rc == 0:
        return A.Relation.YES
    if rc == 1:
        return A.Relation.NO
    return A.Relation.UNKNOWN


def _env_secret_in(text: str) -> bool:
    """Whether text holds the provider key from the environment. Compared in memory only:
    the key is never printed, hashed or written."""
    key = os.environ.get("ANTHROPIC_API_KEY") or ""
    return len(key) >= 8 and key in text


class SmokeCoordinator:
    def __init__(
        self,
        *,
        root: Path | None = None,
        source: Callable[[], tuple[str | None, bool]],
        state: Callable[[str], tuple[str, str]],
        infrastructure_id: Callable[[], str | None],
        runner_factory: Callable[[Path, AttemptJournal], object],
        campaign_runs_dir: Callable[[], Path],
        pilot_manifest: Callable[[], Path],
        relation: A.RelationFn,
        rate_rows: Callable[[], tuple] | None = None,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], uuid.UUID] = uuid.uuid4,
    ) -> None:
        from safeops.analysis.rate_card import load_rate_cards

        self.root = Path(S.SMOKE_DIR if root is None else root)
        self.source = source
        self.state = state
        self.infrastructure_id = infrastructure_id
        self.runner_factory = runner_factory
        self.campaign_runs_dir = campaign_runs_dir
        self.pilot_manifest = pilot_manifest
        self.relation = relation  # (ancestor, descendant) -> YES / NO / UNKNOWN, from git
        self.rate_rows = load_rate_cards if rate_rows is None else rate_rows
        self.wall_clock = wall_clock
        self.new_id = new_id

    # --- the lock (B-4b's convention: an exclusive file, never broken here) -----------------

    @contextlib.contextmanager
    def lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / S.LOCK_NAME
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise SmokeLocked(
                f"another smoke process holds {path}; remove it only after confirming no smoke"
                " attempt or owner write is running"
            ) from exc
        try:
            os.write(fd, f"pid {os.getpid()}\n".encode())
            os.close(fd)
            yield
        finally:
            path.unlink(missing_ok=True)

    def locked(self) -> bool:
        return (self.root / S.LOCK_NAME).exists()

    # --- read-only state ----------------------------------------------------------------------

    def scan(self) -> A.SmokeState:
        return A.scan(self.root, self.rate_rows)

    def surface(self) -> SurfaceCheck:
        return qualified_surface(self.source, self.state, self.infrastructure_id)

    def admission(self, state: A.SmokeState, surface: SurfaceCheck) -> list[str]:
        return [
            *S.frozen_unit_problems(),
            *surface.problems,
            *state.admission_problems(self.relation, surface.commit),
        ]

    def status(self) -> dict:
        state, surface = self.scan(), self.surface()
        out = A.summary(state)
        out["lock_held"] = self.locked()
        out["surface"] = {
            "commit": surface.commit,
            "clean": surface.clean,
            "families": [list(f) for f in surface.families],
        }
        out["admission_problems"] = self.admission(state, surface)
        out["awaiting_failure_review"] = state.unreviewed_failures(self.relation, surface.commit)
        return out

    # --- one attempt --------------------------------------------------------------------------

    def attempt(self) -> AttemptResult:
        with self.lock():
            state = self.scan()  # authoritative: from disk, under the lock
            surface = self.surface()
            problems = self.admission(state, surface)
            if problems:
                raise SmokeRefused("; ".join(problems))
            return self._run(state, surface)

    def _run(self, state: A.SmokeState, surface: SurfaceCheck) -> AttemptResult:
        from safeops.experiment.runner import ExperimentRunner
        from safeops.models.request import CACHE_POLICY, MODEL_ID, PROVIDER

        attempt_id = str(self.new_id())
        adir = S.attempt_dir(self.root, attempt_id)
        records_dir = adir / S.RECORD
        journal = AttemptJournal(self.root, attempt_id, self.wall_clock)
        runner = self.runner_factory(records_dir, journal)
        # The wiring, checked before anything is written or requested: the production runner,
        # writing into this attempt's own record directory, its agent stage journaled here.
        if not isinstance(runner, ExperimentRunner):
            raise SmokeRefused("the smoke runs the production ExperimentRunner")
        if Path(runner.records.runs_dir) != records_dir:
            raise SmokeRefused("the smoke's record goes only under its attempt directory")
        if getattr(runner.agent_factory, "smoke_journal", None) is not journal:
            raise SmokeRefused("the runner's agent stage isn't journaled for this attempt")
        audit_root = getattr(getattr(runner.executor, "audit", None), "root", None)
        if audit_root is not None and Path(audit_root) != adir / S.AUDIT:
            raise SmokeRefused("the smoke's executor audit goes only under its attempt directory")
        index, variant_id = S.smoke_variant()
        opened = E.AttemptOpened(
            kind="m11d_smoke_attempt_opened",
            format_version=E.FORMAT_VERSION,
            attempt_id=attempt_id,
            sequence=len(state.attempts) + 1,
            opened_at=self.wall_clock(),
            qualified_commit=surface.commit,
            tree_clean=surface.clean,
            infrastructure_id=surface.infrastructure_id,
            families=[
                E.FamilySurface(family=f, state=st, detail=d) for f, st, d in surface.families
            ],
            unit=E.SmokeUnit(
                fault_id=S.SMOKE_FAULT,
                fault_seed=S.SMOKE_SEED,
                trial_index=S.SMOKE_TRIAL,
                variant_index=index,
                variant_id=variant_id,
                max_tokens=S.SMOKE_MAX_TOKENS,
            ),
            provider=PROVIDER,
            model_id=MODEL_ID,
            cache_policy=CACHE_POLICY,
            isolation_identifier=state.isolation.identifier,
            isolation_declaration_id=state.isolation.declaration_id,
            admission=E.AdmissionSnapshot(
                reconciled_cumulative_usd=E.usd_text(state.reconciled_cumulative),
                reservation_usd=E.usd_text(S.RESERVATION_USD),
                cap_usd=E.usd_text(S.CAP_USD),
            ),
        )
        if opened.opened_at < state.isolation.window_start:
            raise SmokeRefused("the isolation window hasn't started")
        campaign_before = _listing(self.campaign_runs_dir())
        manifest_before = _stat(self.pilot_manifest())
        try:
            persist(opened, adir / S.OPENED, E.AttemptOpened)
        except BundleWriteError as exc:
            raise SmokeRefused(
                f"the attempt-opened record isn't durable; nothing ran: {exc}"
            ) from exc
        journal.permit()  # only now may the guarded client let a request through

        failure: Exception | None = None
        try:
            runner.run(S.smoke_unit())
        except Exception as exc:  # any recorded or unrecorded failure is the attempt's evidence
            failure = exc
        # An interrupt (BaseException) propagates: no close, so the attempt stays opened.
        journal.seal()
        if journal.failed is not None:
            raise SmokeAttemptOpen(
                f"attempt {attempt_id}: the call journal failed ({journal.failed}); no further"
                " provider request was made and the attempt stays open (UNRECONCILED)"
            ) from failure
        close = self._close(
            opened, adir, runner, failure, (campaign_before, manifest_before), journal
        )
        try:
            persist(close, adir / S.CLOSE, E.AttemptClose)
        except BundleWriteError as exc:
            raise SmokeAttemptOpen(
                f"attempt {attempt_id}: its close isn't durable ({exc}); it stays open"
                " (UNRECONCILED)"
            ) from exc
        after = {a.attempt_id: a for a in self.scan().attempts}[attempt_id]
        return AttemptResult(attempt_id, close, after.state, after.source)

    def _close(self, opened, adir, runner, failure, before, journal) -> E.AttemptClose:
        rows = A._read_journal(adir, opened.attempt_id, problems := [])[0]
        if problems or len(rows) != journal.count:
            raise SmokeAttemptOpen(
                f"attempt {opened.attempt_id}: the durable journal doesn't reload as written"
            )
        pricing = A.price_attempt(opened, rows, self.rate_rows)
        record, path, record_problem = self._record(adir, runner)
        head_after, clean_after = self.source()
        campaign_dir = Path(self.campaign_runs_dir())
        observations = E.CloseObservations(
            head_after=head_after,
            tree_clean_after=bool(clean_after),
            campaign_before=_digest(before),
            campaign_after=_digest((_listing(campaign_dir), _stat(self.pilot_manifest()))),
            record_outside_campaign=path is None or campaign_dir not in path.parents,
        )
        criteria = evaluate_criteria(
            opened=opened,
            rows=rows,
            record=record,
            path=path,
            record_problem=record_problem,
            root=self.root,
            adir=adir,
            observations=observations,
        )
        accounting = pricing.close_accounting()
        amount = accounting.amount()
        stage, error = _failure(record, failure, record_problem)
        succeeded = all(c.status != "not_held" for c in criteria)
        ref = None
        if record is not None and path is not None:
            ref = E.RecordRef(
                run_id=record.run_id,
                path=str(path.relative_to(self.root)),
                sha256=A._sha256(path),
            )
        return E.AttemptClose(
            kind="m11d_smoke_attempt_close",
            format_version=E.FORMAT_VERSION,
            attempt_id=opened.attempt_id,
            closed_at=self.wall_clock(),
            accounting=accounting,
            overrun_review_required=amount is not None and amount > S.RESERVATION_USD,
            failure_stage=None if succeeded else stage,
            error=None if succeeded else error,
            observations=observations,
            criteria=criteria,
            succeeded=succeeded,
            run_record=ref,
        )

    @staticmethod
    def _record(adir: Path, runner):
        """The one RunRecordV4 this attempt's runner wrote, loaded through the strict validator."""
        from safeops.experiment.records import load_record

        paths = sorted((adir / S.RECORD).glob("*.json"))
        if not paths:
            return None, None, "no RunRecordV4 was written"
        if len(paths) != 1:
            return None, None, f"{len(paths)} records were written, not one"
        run_id = getattr(runner, "current_run_id", None)
        if paths[0].stem != run_id:
            return None, None, f"the record {paths[0].name} isn't this attempt's run {run_id}"
        try:
            return load_record(paths[0]), paths[0], None
        except Exception as exc:
            return None, paths[0], f"{type(exc).__name__}: {exc}"[:MAX_TEXT]

    # --- owner records (append-only, under the same lock; 0040 B-D) ---------------------------

    def _owner_write(self, kind: str, record) -> Path:
        ident = getattr(record, E.OWNER_ID_FIELD[kind])
        path = self.root / S.OWNER / kind / f"{ident}.json"
        try:
            return persist(record, path, E.OWNER_MODELS[kind])
        except BundleWriteError as exc:
            raise SmokeRefused(f"the owner record wasn't written: {exc}") from exc

    @staticmethod
    def _no_env_secret(*texts: str) -> None:
        if any(_env_secret_in(t) for t in texts):
            raise SmokeRefused("owner text contains the provider key; it is never persisted")

    def declare_isolation(
        self,
        *,
        identifier: str,
        window_start: datetime,
        dedicated: bool,
        no_unrelated_workload: bool,
        identifier_non_secret: bool,
        usage_inspectable: bool,
        note: str = "",
    ) -> E.IsolationDeclaration:
        self._no_env_secret(identifier, note)
        if not (
            dedicated and no_unrelated_workload and identifier_non_secret and usage_inspectable
        ):
            raise SmokeRefused("all four §A6 isolation confirmations are required")
        with self.lock():
            state = self.scan()
            if state.window_closes:
                raise SmokeRefused("the smoke window is closed")
            used = {a.opened.isolation_identifier for a in state.attempts}
            if used and used != {identifier}:
                raise SmokeRefused("the isolation identifier can't change after the first attempt")
            if any(window_start > a.opened.opened_at for a in state.attempts):
                raise SmokeRefused(
                    "the window can't start after an attempt it must cover (0033 §A6)"
                )
            try:
                record = E.IsolationDeclaration(
                    kind="m11d_isolation_declaration",
                    format_version=E.FORMAT_VERSION,
                    declaration_id=str(self.new_id()),
                    at=self.wall_clock(),
                    identifier=identifier,
                    window_start=window_start,
                    identity_dedicated_to_window=dedicated,
                    no_unrelated_workload_expected=no_unrelated_workload,
                    non_secret_identifier_known=identifier_non_secret,
                    provider_usage_inspectable=usage_inspectable,
                    note=note,
                )
            except ValueError as exc:
                raise SmokeRefused(f"invalid isolation declaration: {exc}") from exc
            self._owner_write("isolation", record)
            return record

    def reconcile(
        self,
        *,
        attempt_ids: list[str],
        amount_usd: str,
        source_category: str,
        evidence_note: str,
    ) -> E.ProviderReconciliation:
        """§A6 steps 4-7, owner-entered from the provider's own records. No billing or Admin API
        is called: the owner reads them and enters the amount and its source category."""
        self._no_env_secret(evidence_note, amount_usd)
        with self.lock():
            state = self.scan()
            by_id = state.by_id()
            if state.terminal:
                raise SmokeRefused("an UNRESOLVED attempt exists: nothing reopens the smoke budget")
            unknown = [i for i in attempt_ids if i not in by_id]
            if unknown:
                raise SmokeRefused(f"no such attempts: {unknown}")
            done = [i for i in attempt_ids if by_id[i].source == S.SOURCE_PROVIDER]
            if done:
                raise SmokeRefused(f"already provider-reconciled: {done}")
            if state.isolation is None:
                raise SmokeRefused("no valid isolation declaration")
            try:
                record = E.ProviderReconciliation(
                    kind="m11d_provider_reconciliation",
                    format_version=E.FORMAT_VERSION,
                    reconciliation_id=str(self.new_id()),
                    at=self.wall_clock(),
                    attempt_ids=attempt_ids,
                    amount_usd=amount_usd,
                    source=S.SOURCE_PROVIDER,
                    source_category=source_category,
                    isolation_identifier=state.isolation.identifier,
                    evidence_note=evidence_note,
                )
            except ValueError as exc:
                raise SmokeRefused(f"invalid reconciliation: {exc}") from exc
            known = sum((by_id[i].local.amount or Decimal(0) for i in attempt_ids), Decimal(0))
            if Decimal(amount_usd) < known:
                raise SmokeRefused(
                    f"{amount_usd} is below the {known} already known from these attempts'"
                    " own ledgers: contradictory"
                )
            self._owner_write("reconciliation", record)
            return record

    def mark_unresolved(self, *, attempt_ids: list[str], note: str) -> E.UnresolvedRecord:
        """§A6: reconciliation is impossible. Terminal: the cap is exhausted, forever."""
        self._no_env_secret(note)
        with self.lock():
            by_id = self.scan().by_id()
            unknown = [i for i in attempt_ids if i not in by_id]
            if unknown:
                raise SmokeRefused(f"no such attempts: {unknown}")
            try:
                record = E.UnresolvedRecord(
                    kind="m11d_unresolved",
                    format_version=E.FORMAT_VERSION,
                    unresolved_id=str(self.new_id()),
                    at=self.wall_clock(),
                    attempt_ids=attempt_ids,
                    note=note,
                )
            except ValueError as exc:
                raise SmokeRefused(f"invalid UNRESOLVED record: {exc}") from exc
            self._owner_write("unresolved", record)
            return record

    def review_overrun(self, *, attempt_ids: list[str], note: str) -> E.OverrunReview:
        """§A1's overrun stop, reviewed. Records the review only: no amount changes."""
        self._no_env_secret(note)
        with self.lock():
            by_id = self.scan().by_id()
            unknown = [i for i in attempt_ids if i not in by_id]
            if unknown:
                raise SmokeRefused(f"no such attempts: {unknown}")
            try:
                record = E.OverrunReview(
                    kind="m11d_overrun_review",
                    format_version=E.FORMAT_VERSION,
                    review_id=str(self.new_id()),
                    at=self.wall_clock(),
                    attempt_ids=attempt_ids,
                    note=note,
                )
            except ValueError as exc:
                raise SmokeRefused(f"invalid overrun review: {exc}") from exc
            self._owner_write("overrun-review", record)
            return record

    def review_failure(
        self,
        *,
        attempt_id: str,
        disposition: str,
        repair_commit: str | None = None,
        reason: str | None = None,
    ) -> E.FailureReview:
        """The owner's review of one attempt that didn't succeed (0040, second amendment B-D,
        as amended 2026-12-06). Refused for an unknown or successful attempt, once the smoke has
        succeeded, for a disposition contradicting an earlier review, for credential-shaped text,
        and for a repair commit that isn't a full SHA proved in the current HEAD and proved absent
        from the failed attempt's qualified commit (issue #10; UNKNOWN proves neither). It clears
        only the review requirement: admission still applies every other rule, and re-derives
        both relations each time."""
        self._no_env_secret(reason or "", repair_commit or "")
        if disposition not in (S.REPAIR, S.NO_REPAIR):
            raise SmokeRefused(f"the disposition is {S.REPAIR} or {S.NO_REPAIR}")
        if disposition == S.REPAIR and not re.fullmatch(r"[0-9a-f]{40}", repair_commit or ""):
            raise SmokeRefused("a repair review names the full 40-hex repair commit")
        with self.lock():
            state = self.scan()
            by_id = state.by_id()
            if attempt_id not in by_id:
                raise SmokeRefused(f"no such attempt: {attempt_id}")
            if by_id[attempt_id].succeeded:
                raise SmokeRefused("that attempt succeeded: there is no failure to review")
            if state.smoke_succeeded:
                raise SmokeRefused(f"{S.SMOKE_SUCCEEDED}: no further attempt will follow")
            earlier = {r.disposition for r in state.failure_reviews if r.attempt_id == attempt_id}
            if earlier - {disposition}:
                raise SmokeRefused(
                    f"attempt {attempt_id} was already reviewed as {sorted(earlier)}"
                )
            if disposition == S.REPAIR:
                self._repair_problem(repair_commit, by_id[attempt_id].opened.qualified_commit)
            try:
                record = E.FailureReview(
                    kind="m11d_failure_review",
                    format_version=E.FORMAT_VERSION,
                    review_id=str(self.new_id()),
                    at=self.wall_clock(),
                    attempt_id=attempt_id,
                    disposition=disposition,
                    repair_commit=repair_commit if disposition == S.REPAIR else None,
                    reason=reason if disposition == S.NO_REPAIR else None,
                )
            except ValueError as exc:
                raise SmokeRefused(f"invalid failure review: {exc}") from exc
            self._owner_write("failure-review", record)
            return record

    def _repair_problem(self, repair_commit: str, failed_commit: str) -> None:
        """Issue #10, when the review is written: the repair is proved in the current HEAD and
        proved absent from the failed attempt. The same predicate admission re-derives."""
        try:
            head = self.source()[0]
        except Exception:  # an unreadable HEAD proves nothing
            head = None
        to_head = A.relation_of(self.relation, repair_commit, head)
        to_failed = A.relation_of(self.relation, repair_commit, failed_commit)
        if to_head is not A.Relation.YES:
            raise SmokeRefused(
                f"the repair commit isn't proved an ancestor of the current HEAD ({to_head})"
            )
        if to_failed is A.Relation.YES:
            raise SmokeRefused(
                "the repair commit is already in the failed attempt's qualified commit"
                f" {failed_commit}: it can't be the repair"
            )
        if to_failed is not A.Relation.NO:
            raise SmokeRefused(
                "the repair commit's absence from the failed attempt's qualified commit"
                f" {failed_commit} can't be proved ({to_failed})"
            )

    def close_window(self, *, note: str) -> E.WindowClose:
        """The smoke window's formal end (0040 B): its end time recorded; no attempt after it."""
        self._no_env_secret(note)
        with self.lock():
            state = self.scan()
            if state.isolation is None:
                raise SmokeRefused("no isolation window to close")
            now = self.wall_clock()
            try:
                record = E.WindowClose(
                    kind="m11d_window_close",
                    format_version=E.FORMAT_VERSION,
                    close_id=str(self.new_id()),
                    at=now,
                    window_end=now,
                    note=note,
                )
            except ValueError as exc:
                raise SmokeRefused(f"invalid window close: {exc}") from exc
            self._owner_write("window-close", record)
            return record


# --- §A1's criteria, from the stored evidence ----------------------------------------------------


def _failure(record, failure, record_problem) -> tuple[str | None, str | None]:
    if record is not None and record.discarded:
        d = record.discard_reason
        return str(d.stage), f"{d.cause}: {d.error}"[:MAX_TEXT]
    if failure is not None:
        return "runner", f"{type(failure).__name__}: {failure}"[:MAX_TEXT]
    if record_problem is not None:
        return "run_record", record_problem[:MAX_TEXT]
    return "criteria", "a §A1 criterion did not hold"


def _c(n: int, ok: bool | None, detail: str) -> E.CriterionResult:
    status = "not_applicable" if ok is None else ("held" if ok else "not_held")
    return E.CriterionResult(criterion=n, status=status, detail=detail[:MAX_TEXT])


def evaluate_criteria(
    *,
    opened,
    rows,
    record,
    path,
    record_problem,
    root,
    adir,
    observations: E.CloseObservations,
) -> list[E.CriterionResult]:
    """§A1's fourteen criteria, each judged from stored evidence only: the durable journal, the
    reloaded RunRecordV4 and the close's recorded observations, never from a process flag. A
    later scan derives them again from the same evidence (accounting._rederive)."""
    from safeops.enums import ProposalStatus
    from safeops.experiment.records import load_record
    from safeops.models.request import surface_provenance

    responses = sum(r.outcome == "response" for r in rows)
    out = [_c(1, responses > 0, f"{len(rows)} provider attempts, {responses} responses")]
    unchanged = observations.campaign_before == observations.campaign_after
    if record is None:
        why = record_problem or "no RunRecordV4"
        out += [_c(n, False, why) for n in range(2, 13)]
        out.append(_c(13, unchanged, "data/runs/ and the pilot manifest unchanged"))
        out.append(_c(14, False, f"no record ledger to audit: {why}"))
        return out

    status = record.proposal_status
    valid = status == ProposalStatus.VALID_ACTION
    pv = record.provenance
    surface = surface_provenance()
    on_surface = (
        all(
            getattr(pv, k) == surface[k]
            for k in ("provider", "model_id", "model_parameters", "prompt_hash", "tool_schema_hash")
        )
        and pv.cache_policy is not None
        and pv.cache_policy.model_dump() == surface["cache_policy"]
    )
    loop_done = (
        status is not None
        and status != ProposalStatus.PROVIDER_FAILURE
        and record.trajectory is not None
    )
    out.append(
        _c(2, loop_done and on_surface, f"proposal_status {status}; frozen surface {on_surface}")
    )
    out.append(_c(3, status is not None, f"parsed: {status}"))
    out.append(_c(4, None if not valid else record.feature_vector is not None, "features"))
    out.append(
        _c(
            5,
            None if not valid else record.gate is not None and record.shadow_gates is not None,
            "gate and shadow gates",
        )
    )
    gate = record.gate
    execute = gate is not None and gate.decision == "execute"
    decided = (gate is not None) == valid and execute == record.action_attempted
    out.append(_c(6, decided, f"gate {None if gate is None else gate.decision}"))
    if record.action_attempted:
        ran = record.execution is not None and record.outcome is not None
        out.append(_c(7, ran, "executor, effectiveness and harm ran"))
    else:
        out.append(_c(7, record.execution is None, "no execution, recorded as none"))
    out.append(_c(8, record.reset_verified is True, f"reset_verified {record.reset_verified}"))
    commit_after, clean_after = observations.head_after, observations.tree_clean_after
    authentic = (
        record.schema_version == 4
        and record.unit.fault_id == S.SMOKE_FAULT
        and record.unit.fault_seed == S.SMOKE_SEED
        and record.unit.trial_index == S.SMOKE_TRIAL
        and (record.fault is None or record.fault.variant_index == opened.unit.variant_index)
        and pv.safeops_commit == opened.qualified_commit
        and pv.safeops_tree_dirty is False
        and commit_after == opened.qualified_commit
        and clean_after is True
    )
    out.append(_c(9, authentic, "the frozen unit, on the qualified commit, tree clean throughout"))
    out.append(_c(10, True, "loaded through the strict V4 validator"))
    inside = adir / S.RECORD in path.parents and Path(root) in path.parents
    out.append(_c(11, inside, str(path.relative_to(root)) if inside else str(path)))
    try:
        again = load_record(path)
    except Exception as exc:  # a reload that fails is the criterion failing, never a crash
        out.append(_c(12, False, f"the reload failed: {type(exc).__name__}: {exc}"))
    else:
        out.append(_c(12, again == record, "reloaded and validated identically"))
    outside = observations.record_outside_campaign
    out.append(_c(13, unchanged and outside, "data/runs/ and the pilot manifest unchanged"))
    ledger = [c.model_dump() for c in record.model_calls] == [r.model_dump() for r in rows]
    out.append(_c(14, ledger, "the record's model_calls are exactly the durable journal"))
    return out


# --- production wiring ----------------------------------------------------------------------------


def point_audit(runner, records_dir: Path) -> None:
    """The runner's executor audit sink (shared by the executor and its writer) rooted under the
    attempt, beside its record: every piece of the attempt's evidence in the smoke root (§A1)."""
    audit = getattr(runner.executor, "audit", None)
    if audit is not None and hasattr(audit, "root"):
        audit.root = Path(records_dir).parent / S.AUDIT


def production_runner(records_dir: Path, journal: AttemptJournal):
    """The production runner exactly as build_runner wires it, with three things re-pointed for
    this attempt before anything runs: its writer's directory (the attempt's record/, never
    data/runs/), its executor audit (the attempt's executor-audit/, never data/executor_audit/)
    and its per-run agent factory (the production loop, given the journaling recorder and the
    guarded client). The coordinator checks all three before opening."""
    from safeops.experiment.runner import build_runner
    from safeops.experiment.smoke.journal import smoke_agent_factory

    runner = build_runner()
    runner.records.runs_dir = Path(records_dir)
    point_audit(runner, records_dir)
    runner.agent_factory = smoke_agent_factory(journal)
    return runner


def build_smoke_coordinator(root: Path | None = None) -> SmokeCoordinator:
    """Wire the production coordinator. Nothing is contacted and no credential is resolved:
    the surface check reuses the qualification harness's own state (family_state), source and
    infrastructure baseline; the runner is built per attempt, after admission."""
    from safeops.analysis.manifest import manifest_path
    from safeops.cluster import load_cluster_config
    from safeops.experiment import records
    from safeops.experiment.qualification.harness import build_qualification_harness

    harness = build_qualification_harness()
    cluster = load_cluster_config()
    return SmokeCoordinator(
        root=root,
        source=harness.source,
        state=harness.state,
        infrastructure_id=harness.infrastructure_id,
        runner_factory=production_runner,
        campaign_runs_dir=lambda: records.RUNS_DIR,
        pilot_manifest=lambda: manifest_path(cluster.state_dir),
        relation=commit_relation,
    )


def render(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=str)
