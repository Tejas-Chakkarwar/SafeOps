"""The M11D smoke's durable accounting (decision 0033 §A1, §A6; decision 0040).

The authority is the evidence under the smoke root, never a process, session or shell counter.
`scan` rebuilds everything from disk, in an order that doesn't depend on the file system's, and
a new coordinator reaches the same result:

- every attempt's state, exactly one of RECONCILED (source local or provider), UNRECONCILED or
  UNRESOLVED. PARTIAL is a label on an UNRECONCILED attempt's known cost, never a state;
- the reconciled cumulative spend, each provider-reconciled amount counted once;
- the blocks: UNRECONCILED, UNRESOLVED (terminal), PARTIAL >= $1.00, an unreviewed amount above
  the $0.25 reservation, a missing or invalid isolation declaration, a closed window;
- `problems`: malformed or contradictory evidence. Never skipped: any problem refuses admission.

An attempt opened without a valid close is UNRECONCILED: a provider request may have been in
flight, so no absence of journal rows is ever read as $0. Local pricing is the repository's
per-run method, `safeops.analysis.cost.run_cost`, under the existing `select_rate` rule for the
attempt's provider, model and start date.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from safeops.experiment.qualification.bundle import MAX_TEXT, BundleValidationError, load
from safeops.experiment.smoke import evidence as E
from safeops.experiment.smoke import protocol as S

_UUID4 = re.compile(E.UUID4)
_CALL_FILE = re.compile(r"^([0-9]{6})\.json$")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


# --- commit ancestry (0040, 2026-12-06 amendment; issue #10) --------------------------------------


class Relation(StrEnum):
    """Whether one commit is an ancestor of, or is, another. Three-valued on purpose: UNKNOWN
    (anything malformed, missing or unreadable) is never proof of NO, and never of YES."""

    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


# (ancestor, descendant) -> Relation; production: coordinator.commit_relation over git
RelationFn = Callable[[str, str], Relation]


def relation_of(relation: RelationFn, ancestor: str | None, descendant: str | None) -> Relation:
    """``relation`` applied defensively: two full SHAs in, exactly YES or NO out, or UNKNOWN."""
    if not all(isinstance(c, str) and _FULL_SHA.fullmatch(c) for c in (ancestor, descendant)):
        return Relation.UNKNOWN
    try:
        result = relation(ancestor, descendant)
    except Exception:  # an unreadable history proves nothing either way
        return Relation.UNKNOWN
    if result is Relation.YES or result is Relation.NO:  # never a bool, a string or None
        return result
    return Relation.UNKNOWN


def repair_review_holds(
    review: E.FailureReview, failed_commit: str, head: str | None, relation: RelationFn
) -> bool:
    """A failure review satisfies the review boundary (0040 second owner amendment C, as
    amended 2026-12-06). `no_repair` by itself; `repair` only while both relations are proved:
    the repair commit is in the current HEAD (YES) and absent from the failed attempt's qualified
    commit (NO). Re-derived from git every time; never stored."""
    if review.disposition == S.NO_REPAIR:
        return True
    sha = review.repair_commit
    return (
        relation_of(relation, sha, head) is Relation.YES
        and relation_of(relation, sha, failed_commit) is Relation.NO
    )


# --- local pricing (0033 §A1 "Pricing"; §A6) ------------------------------------------------------


@dataclass(frozen=True)
class _Provenance:
    provider: str
    model_id: str
    cache_policy: object


@dataclass(frozen=True)
class _Ledger:
    """One attempt's ledger in the shape `run_cost` reads: its rows, the provider and model it
    opened with, and its start time (the date `select_rate` picks the edition by)."""

    run_id: str
    model_calls: tuple
    provenance: _Provenance
    started_at: datetime


@dataclass(frozen=True)
class LocalPricing:
    complete: bool
    calls: int
    unknown_usage_calls: int
    amount: Decimal | None  # complete: actual; otherwise the known recoverable part, if any
    rate_card: dict | None
    reason: str | None
    rate_row: dict | None = None  # the edition itself, as its rate-card row

    def close_accounting(self) -> E.CloseAccounting:
        if self.complete:
            return E.CloseAccounting(
                state=S.RECONCILED,
                source=S.SOURCE_LOCAL,
                calls=self.calls,
                unknown_usage_calls=0,
                cost_usd=E.usd_text(self.amount),
                known_cost_usd=None,
                known_cost_label=None,
                rate_card=self.rate_card,
                rate_row=self.rate_row,
                incomplete_reason=None,
            )
        return E.CloseAccounting(
            state=S.UNRECONCILED,
            source=None,
            calls=self.calls,
            unknown_usage_calls=self.unknown_usage_calls,
            cost_usd=None,
            known_cost_usd=None if self.amount is None else E.usd_text(self.amount),
            known_cost_label=None if self.amount is None else S.PARTIAL,
            rate_card=self.rate_card,
            rate_row=self.rate_row,
            incomplete_reason=self.reason,
        )

    def verified_fields(self) -> tuple:
        """Everything a close's accounting asserts, except the free-text reason."""
        c = self.close_accounting()
        return _accounting_fields(c)


def _accounting_fields(c: E.CloseAccounting) -> tuple:
    return (
        c.state,
        c.source,
        c.calls,
        c.unknown_usage_calls,
        c.cost_usd,
        c.known_cost_usd,
        c.known_cost_label,
        c.rate_card,
        c.rate_row,
    )


def raw_rate_row(row) -> dict[str, str]:
    """A RateRow as its rate-card JSON row (rate_card.parse_row reads it back to the same row)."""
    import dataclasses
    from datetime import date

    out: dict[str, str] = {}
    for f in dataclasses.fields(row):
        value = getattr(row, f.name)
        if isinstance(value, datetime):
            out[f.name] = value.isoformat().replace("+00:00", "Z")
        elif isinstance(value, date):
            out[f.name] = value.isoformat()
        else:
            out[f.name] = str(value)
    return out


def price_attempt(opened: E.AttemptOpened, rows, rate_rows: Callable[[], tuple]) -> LocalPricing:
    """Price an attempt's durable rows with run_cost and the select_rate edition for the
    attempt's provider, model and start date. A call that can't be completely priced (no usage,
    a missing counter, no rate-card row) leaves the attempt unpriced, with its known part."""
    from safeops.analysis.cost import CostError, run_cost
    from safeops.analysis.rate_card import RateCardError

    if not rows:  # no call, nothing to price: no rate card is read (run_cost needs none)
        return LocalPricing(True, 0, 0, Decimal(0), None, None)
    ledger = _Ledger(
        run_id=opened.attempt_id,
        model_calls=tuple(rows),
        provenance=_Provenance(opened.provider, opened.model_id, opened.cache_policy),
        started_at=opened.opened_at,
    )
    try:
        cost = run_cost(ledger, rate_rows())
    except (CostError, RateCardError, OSError, ValueError) as exc:
        return LocalPricing(
            False, len(rows), len(rows), None, None, f"no price: {type(exc).__name__}: {exc}"
        )
    identity = None if cost.rate is None else cost.rate.identity()
    raw = None if cost.rate is None else raw_rate_row(cost.rate)
    if cost.cost_complete:
        return LocalPricing(True, len(rows), 0, cost.measured_cost_usd, identity, None, raw)
    return LocalPricing(
        False,
        len(rows),
        cost.unknown_usage_attempts,
        cost.measured_cost_usd,
        identity,
        f"{cost.unknown_usage_attempts} of {len(rows)} calls have unrecoverable usage",
        raw,
    )


def price_as_closed(opened: E.AttemptOpened, rows, close: E.CloseAccounting) -> LocalPricing:
    """The pricing a close asserts, recomputed from the durable rows under the edition the close
    stored (0030 amendment §2: an attempt is valued under the edition effective at its start,
    and a later rate-card change never rewrites it). No stored edition: no rate was available,
    and the rows are priced against none."""
    from safeops.analysis.rate_card import parse_row

    if close.rate_row is None:
        return price_attempt(opened, rows, lambda: ())
    row = parse_row(dict(close.rate_row), f"{opened.attempt_id}: stored rate edition")
    return price_attempt(opened, rows, lambda: (row,))


# --- the scan -------------------------------------------------------------------------------------


@dataclass
class AttemptState:
    attempt_id: str
    opened: E.AttemptOpened
    rows: tuple  # the durable journal's ModelCallUsage rows, in order
    close: E.AttemptClose | None
    journal_complete: bool  # contiguous rows, nothing malformed or rejected
    local: LocalPricing
    state: str = S.UNRECONCILED
    source: str | None = None
    amount: Decimal | None = None  # RECONCILED local: actual; UNRECONCILED: PARTIAL known part
    label: str | None = None
    reconciliation_id: str | None = None
    reasons: list[str] = field(default_factory=list)
    verified: bool = True  # its evidence raised no problem (the close re-derives cleanly)

    @property
    def closed(self) -> bool:
        return self.close is not None

    @property
    def succeeded(self) -> bool:
        """A valid close whose evidence-derived result is success (0033 §A1)."""
        return self.close is not None and self.close.succeeded and self.verified


@dataclass
class SmokeState:
    attempts: list[AttemptState]
    problems: list[str]
    notes: list[str]
    isolation: E.IsolationDeclaration | None
    reconciliations: list[E.ProviderReconciliation]
    unresolved_records: list[E.UnresolvedRecord]
    reviews: list[E.OverrunReview]
    window_closes: list[E.WindowClose]
    failure_reviews: list[E.FailureReview] = field(default_factory=list)
    reconciled_cumulative: Decimal = Decimal(0)
    overruns: list[tuple[frozenset, Decimal, bool]] = field(default_factory=list)

    @property
    def terminal(self) -> bool:
        """An UNRESOLVED record was ever entered: no attempt, ever (§A6)."""
        return bool(self.unresolved_records)

    @property
    def partial_exhausts(self) -> bool:
        return any(
            a.label == S.PARTIAL and a.amount is not None and a.amount >= S.CAP_USD
            for a in self.attempts
        )

    @property
    def cap_exhausted(self) -> bool:
        return (
            self.terminal
            or self.partial_exhausts
            or self.reconciled_cumulative + S.RESERVATION_USD > S.CAP_USD
        )

    @property
    def smoke_succeeded(self) -> bool:
        """One authentic successful smoke completes M11D's smoke: terminal (0033 §A1)."""
        return any(a.succeeded for a in self.attempts)

    def by_id(self) -> dict[str, AttemptState]:
        return {a.attempt_id: a for a in self.attempts}

    def unreviewed_failures(self, relation: RelationFn, head: str | None) -> list[str]:
        """Attempts that didn't succeed and have no satisfying owner failure review. A `repair`
        review satisfies only while its commit is proved in the current HEAD and proved absent
        from that attempt's own qualified commit, re-checked here, every time (issue #10);
        `no_repair` satisfies by itself. Nothing else is cleared."""
        out = []
        for a in self.attempts:
            if a.succeeded:
                continue
            reviews = [r for r in self.failure_reviews if r.attempt_id == a.attempt_id]
            failed = a.opened.qualified_commit
            if not any(repair_review_holds(r, failed, head, relation) for r in reviews):
                out.append(a.attempt_id)
        return out

    def identifier(self) -> str | None:
        ids = {a.opened.isolation_identifier for a in self.attempts}
        return next(iter(ids)) if len(ids) == 1 else None

    def admission_problems(self, relation: RelationFn, head: str | None) -> list[str]:
        """§A6's admission rule, §A1's overrun stop, the terminal success and the owner
        failure-review boundary. Every failing condition is reported, none short-circuits, and
        none clears another."""
        p = []
        if self.smoke_succeeded:
            done = [a.attempt_id for a in self.attempts if a.succeeded]
            p.append(
                f"{S.SMOKE_SUCCEEDED}: the M11D smoke is complete ({done}); no further attempt"
            )
        unreviewed = self.unreviewed_failures(relation, head)
        if unreviewed:
            p.append(f"attempts that didn't succeed await an owner failure review: {unreviewed}")
        if self.problems:
            p.append(
                f"smoke evidence is malformed or contradictory: {'; '.join(self.problems[:5])}"
            )
        if self.isolation is None:
            p.append("no valid provider-isolation declaration (0033 §A6)")
        if self.window_closes:
            p.append("the smoke window is closed")
        if self.terminal:
            p.append("an attempt is UNRESOLVED: the smoke cap is exhausted, permanently (§A6)")
        open_ = [a.attempt_id for a in self.attempts if a.state == S.UNRECONCILED]
        if open_:
            p.append(f"UNRECONCILED attempts block every further attempt: {open_}")
        if self.partial_exhausts:
            p.append("a PARTIAL known cost is at or above $1.00: the cap is exhausted (§A6)")
        overrun = [sorted(ids) for ids, _, reviewed in self.overruns if not reviewed]
        if overrun:
            p.append(f"an amount above the $0.25 reservation awaits owner review: {overrun}")
        if self.reconciled_cumulative + S.RESERVATION_USD > S.CAP_USD:
            p.append(
                f"reconciled cumulative {self.reconciled_cumulative} + reservation"
                f" {S.RESERVATION_USD} exceeds the cap {S.CAP_USD}"
            )
        return p


def _bounded(text: str) -> str:
    return text[:MAX_TEXT]


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _entries(directory: Path) -> list[Path]:
    return sorted(directory.iterdir(), key=lambda p: p.name) if directory.is_dir() else []


def _read_journal(adir: Path, attempt_id: str, problems: list[str]) -> tuple[tuple, bool, list]:
    """The durable rows in call-index order, and whether they are complete: contiguous from 0,
    each valid, nothing kept under rejected/. Anything else is missing durable call evidence."""
    rows, reasons, complete = [], [], True
    found: dict[int, object] = {}
    for p in _entries(adir / S.CALLS):
        if p.name == S.REJECTED:
            if _entries(p):
                complete = False
                reasons.append("a call-journal row failed to persist (kept under rejected/)")
            continue
        m = _CALL_FILE.fullmatch(p.name)
        if p.name.startswith(".") and p.name.endswith(".tmp"):
            complete = False
            reasons.append(f"an unfinished call-journal write: {p.name}")
            continue
        if not m or not p.is_file():
            problems.append(f"{attempt_id}: unexpected journal entry {p.name}")
            complete = False
            continue
        try:
            row = load(p, E.CallJournalRow)
        except BundleValidationError as exc:
            complete = False
            reasons.append(_bounded(f"a malformed call-journal row: {exc}"))
            continue
        if row.attempt_id != attempt_id or row.call.call_index != int(m.group(1)):
            problems.append(f"{attempt_id}: journal row {p.name} names another attempt or index")
            complete = False
            continue
        found[row.call.call_index] = row.call
    for i in sorted(found):
        rows.append(found[i])
    if sorted(found) != list(range(len(found))):
        complete = False
        reasons.append("the call journal has a gap: missing durable call evidence")
    return tuple(rows), complete, reasons


def _check_record(root: Path, adir: Path, close: E.AttemptClose, rows, problems, notes):
    """A close's RunRecordV4 reference: present, byte-identical to what the close hashed, and
    carrying exactly the journal's ledger (criterion 14). Returns (path, record): the record as
    today's strict validator loads it, or None when that validator no longer accepts the
    unchanged bytes (a note, never a block: the close validated them, and the hash pins them)."""
    from safeops.experiment.records import load_record

    ref = close.run_record
    path = root / ref.path
    if adir / S.RECORD not in path.parents or not path.is_file():
        problems.append(f"{close.attempt_id}: its run record {ref.path} is missing or misplaced")
        return None, None
    if _sha256(path) != ref.sha256:
        problems.append(f"{close.attempt_id}: its run record changed after the close")
        return None, None
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        problems.append(_bounded(f"{close.attempt_id}: its run record can't be read: {exc}"))
        return None, None
    if raw.get("run_id") != ref.run_id or raw.get("model_calls") != [r.model_dump() for r in rows]:
        problems.append(f"{close.attempt_id}: its run record's ledger isn't the durable journal")
        return None, None
    try:
        return path, load_record(path)
    except Exception as exc:  # current-code drift over pinned bytes
        notes.append(
            _bounded(
                f"{close.attempt_id}: its unchanged run record no longer passes today's"
                f" validator ({type(exc).__name__}); it passed at its close"
            )
        )
        return path, None


def _rederive(root, adir, opened, rows, close, path, record, problems) -> None:
    """§A1's criteria, the success flag and the failure stage, derived again from the stored
    journal, record and close observations: a close that contradicts them is refused."""
    from safeops.experiment.smoke.coordinator import evaluate_criteria

    derived = evaluate_criteria(
        opened=opened,
        rows=rows,
        record=record,
        path=path,
        record_problem="re-derived",
        root=root,
        adir=adir,
        observations=close.observations,
    )
    if [(c.criterion, c.status) for c in derived] != [
        (c.criterion, c.status) for c in close.criteria
    ]:
        problems.append(f"{close.attempt_id}: its criteria contradict its stored evidence")
    if record is not None and record.discarded and not close.succeeded:
        if close.failure_stage != str(record.discard_reason.stage):
            problems.append(f"{close.attempt_id}: its failure stage isn't its record's discard")


def _attempt(root: Path, adir: Path, rate_rows, problems, notes) -> AttemptState | None:
    attempt_id = adir.name
    if not _UUID4.fullmatch(attempt_id) or not adir.is_dir():
        problems.append(f"unexpected entry under attempts/: {attempt_id}")
        return None
    opened_path = adir / S.OPENED
    if not opened_path.exists():
        rest = [p.name for p in _entries(adir)]
        rejected = _entries(adir / S.REJECTED)
        if not rest or (rest == [S.REJECTED] and [p.name for p in rejected] == [S.OPENED]):
            # The open never persisted, so no provider request was possible (0040 A).
            notes.append(f"{attempt_id}: its open never persisted; no provider request occurred")
            return None
        problems.append(f"{attempt_id}: evidence without a valid attempt-opened record")
        return None
    try:
        opened = load(opened_path, E.AttemptOpened)
    except BundleValidationError as exc:
        problems.append(_bounded(f"{attempt_id}: malformed attempt-opened record: {exc}"))
        return None
    if opened.attempt_id != attempt_id:
        problems.append(f"{attempt_id}: its attempt-opened record names {opened.attempt_id}")
        return None
    expected = {S.OPENED, S.CLOSE, S.CALLS, S.RECORD, S.REJECTED, S.AUDIT}
    for p in _entries(adir):
        if p.name not in expected and not (p.name.startswith(".") and p.name.endswith(".tmp")):
            problems.append(f"{attempt_id}: unexpected entry {p.name}")
    before = len(problems)
    rows, complete, reasons = _read_journal(adir, attempt_id, problems)
    if _entries(adir / S.REJECTED):
        reasons.append("a close failed to persist (kept under rejected/)")
    close = None
    if (adir / S.CLOSE).exists():
        try:
            close = load(adir / S.CLOSE, E.AttemptClose)
        except BundleValidationError as exc:
            problems.append(_bounded(f"{attempt_id}: malformed attempt-close record: {exc}"))
            close = None
        if close is not None and close.attempt_id != attempt_id:
            problems.append(f"{attempt_id}: its close names {close.attempt_id}")
            close = None
    if close is None:
        local = price_attempt(opened, rows, rate_rows)  # PARTIAL under today's cards
    else:
        try:
            local = price_as_closed(opened, rows, close.accounting)
        except ValueError as exc:  # a stored edition that isn't a rate-card row
            problems.append(_bounded(f"{attempt_id}: its close's stored rate edition: {exc}"))
            local = price_attempt(opened, rows, lambda: ())
    a = AttemptState(attempt_id, opened, rows, close, complete, local, reasons=list(reasons))
    if close is not None:
        if not complete:
            problems.append(f"{attempt_id}: a close over an incomplete call journal")
        elif _accounting_fields(close.accounting) != local.verified_fields():
            problems.append(f"{attempt_id}: its close contradicts its durable call journal")
        path, record = None, None
        if close.run_record is not None:
            path, record = _check_record(root, adir, close, rows, problems, notes)
        if close.run_record is None or record is not None:
            _rederive(root, adir, opened, rows, close, path, record, problems)
    a.verified = len(problems) == before
    return a


def _owner(root: Path, problems: list[str], notes: list[str]) -> dict[str, list]:
    out: dict[str, list] = {k: [] for k in S.OWNER_KINDS}
    for p in _entries(root / S.OWNER):
        if p.name not in S.OWNER_KINDS or not p.is_dir():
            problems.append(f"unexpected owner entry {p.name}")
    for kind in S.OWNER_KINDS:
        model, id_field = E.OWNER_MODELS[kind], E.OWNER_ID_FIELD[kind]
        for p in _entries(root / S.OWNER / kind):
            if p.name == S.REJECTED:
                if _entries(p):
                    notes.append(f"owner/{kind}: a record that failed to persist is kept")
                continue
            if p.name.startswith(".") and p.name.endswith(".tmp"):
                notes.append(f"owner/{kind}: an unfinished write {p.name} (not a record)")
                continue
            try:
                rec = load(p, model)
            except BundleValidationError as exc:
                problems.append(_bounded(f"owner/{kind}/{p.name}: malformed: {exc}"))
                continue
            if f"{getattr(rec, id_field)}.json" != p.name:
                problems.append(f"owner/{kind}/{p.name}: its id doesn't match its file")
                continue
            out[kind].append(rec)
        out[kind].sort(key=lambda r: (r.at, getattr(r, id_field)))
    return out


def scan(root: Path, rate_rows: Callable[[], tuple]) -> SmokeState:
    """Rebuild the whole smoke state from the evidence under ``root``."""
    root = Path(root)
    problems: list[str] = []
    notes: list[str] = []
    for p in _entries(root):
        if p.name not in (S.ATTEMPTS, S.OWNER, S.LOCK_NAME):
            problems.append(f"unexpected entry in the smoke root: {p.name}")
    attempts = [
        a
        for d in _entries(root / S.ATTEMPTS)
        if (a := _attempt(root, d, rate_rows, problems, notes)) is not None
    ]
    attempts.sort(key=lambda a: (a.opened.sequence, a.attempt_id))
    if [a.opened.sequence for a in attempts] != list(range(1, len(attempts) + 1)):
        problems.append("attempt sequence numbers are not 1..n, each once")
    owner = _owner(root, problems, notes)
    state = SmokeState(
        attempts=attempts,
        problems=problems,
        notes=notes,
        isolation=None,
        reconciliations=owner["reconciliation"],
        unresolved_records=owner["unresolved"],
        reviews=owner["overrun-review"],
        window_closes=owner["window-close"],
        failure_reviews=owner["failure-review"],
    )
    _isolation(state, owner["isolation"])
    _resolve(state)
    _check_failure_reviews(state)
    return state


def _check_failure_reviews(state: SmokeState) -> None:
    """A failure review names one known attempt that didn't succeed, with one disposition. Any
    other review on disk is contradictory evidence: fail closed (0040, second amendment D)."""
    by_id = state.by_id()
    dispositions: dict[str, set[str]] = {}
    for r in state.failure_reviews:
        a = by_id.get(r.attempt_id)
        if a is None:
            state.problems.append(f"failure review {r.review_id} names an unknown attempt")
        elif a.succeeded:
            state.problems.append(f"failure review {r.review_id} names a successful attempt")
        dispositions.setdefault(r.attempt_id, set()).add(r.disposition)
    for attempt_id, kinds in sorted(dispositions.items()):
        if len(kinds) > 1:
            state.problems.append(f"attempt {attempt_id} has contradictory failure reviews")


def _isolation(state: SmokeState, declarations: list[E.IsolationDeclaration]) -> None:
    """The effective declaration is the latest; once an attempt exists its identifier is fixed
    (0040 B): every attempt, and every declaration since the first attempt, carries it."""
    if not declarations:
        return
    latest = declarations[-1]
    if not state.attempts:
        state.isolation = latest
        return
    first = min(a.opened.opened_at for a in state.attempts)
    attempt_ids = {a.opened.isolation_identifier for a in state.attempts}
    known = {d.declaration_id: d for d in declarations}
    p = []
    if len(attempt_ids) != 1:
        p.append("attempts ran under different isolation identifiers")
    for a in state.attempts:
        d = known.get(a.opened.isolation_declaration_id)
        if d is None or d.identifier != a.opened.isolation_identifier:
            p.append(f"{a.attempt_id}: its isolation declaration doesn't match")
        if d is not None and d.window_start > a.opened.opened_at:
            p.append(f"{a.attempt_id}: opened before its isolation window started")
    if any(d.identifier not in attempt_ids for d in declarations if d.at >= first):
        p.append("the isolation identifier changed after the first attempt")
    if latest.identifier not in attempt_ids or latest.window_start > first:
        p.append("the current isolation declaration doesn't cover the attempts already made")
    for c in state.window_closes:
        if any(c.window_end < a.opened.opened_at for a in state.attempts):
            p.append("the smoke window closed before an attempt it holds")
    state.problems.extend(p)
    if not p:
        state.isolation = latest


def _resolve(state: SmokeState) -> None:
    """Each attempt's state and the cumulative spend (§A6's table), then the overrun units."""
    by_id = state.by_id()
    unresolved = {i for r in state.unresolved_records for i in r.attempt_ids}
    for i in sorted(unresolved - set(by_id)):
        state.problems.append(f"an UNRESOLVED record names an unknown attempt {i}")
    covered: dict[str, E.ProviderReconciliation] = {}
    identifier = state.identifier()
    for r in state.reconciliations:
        for i in r.attempt_ids:
            if i not in by_id:
                state.problems.append(f"reconciliation {r.reconciliation_id} names unknown {i}")
            elif i in covered:
                state.problems.append(
                    f"attempt {i} is reconciled by both {covered[i].reconciliation_id} and"
                    f" {r.reconciliation_id}: overlapping coverage is never summed"
                )
            else:
                covered[i] = r
        if identifier is not None and r.isolation_identifier != identifier:
            state.problems.append(
                f"reconciliation {r.reconciliation_id} is for another isolation identifier"
            )
        known = sum(
            (by_id[i].local.amount or Decimal(0) for i in r.attempt_ids if i in by_id), Decimal(0)
        )
        if E.usd(r.amount_usd) < known:
            state.problems.append(
                f"reconciliation {r.reconciliation_id}'s amount {r.amount_usd} is below the"
                f" {known} already known from its attempts' own ledgers"
            )

    for a in state.attempts:
        if a.attempt_id in unresolved:
            a.state, a.source, a.amount, a.label = S.UNRESOLVED, None, a.local.amount, None
            a.reasons.append("the owner recorded it UNRESOLVED: terminal (§A6)")
        elif a.attempt_id in covered:
            a.state, a.source, a.amount, a.label = S.RECONCILED, S.SOURCE_PROVIDER, None, None
            a.reconciliation_id = covered[a.attempt_id].reconciliation_id
        elif a.closed and a.journal_complete and a.local.complete and not a.reasons:
            a.state, a.source, a.amount, a.label = (
                S.RECONCILED,
                S.SOURCE_LOCAL,
                a.local.amount,
                None,
            )
        else:
            # Whatever the durable rows establish is a known lower bound: PARTIAL, never actual.
            a.state, a.source, a.amount = S.UNRECONCILED, None, a.local.amount
            a.label = None if a.amount is None else S.PARTIAL
            if not a.closed:
                a.reasons.append(
                    "opened without a valid close: a provider request may have been in flight"
                )
            elif a.local.reason:
                a.reasons.append(a.local.reason)

    total = sum((a.amount for a in state.attempts if a.source == S.SOURCE_LOCAL), Decimal(0)) + sum(
        (E.usd(r.amount_usd) for r in state.reconciliations if set(r.attempt_ids) & set(by_id)),
        Decimal(0),
    )
    state.reconciled_cumulative = total

    units: list[tuple[frozenset, Decimal]] = []
    for a in state.attempts:
        if a.source == S.SOURCE_LOCAL or a.label == S.PARTIAL:
            if a.amount is not None and a.amount > S.RESERVATION_USD:
                units.append((frozenset({a.attempt_id}), a.amount))
    for r in state.reconciliations:
        if E.usd(r.amount_usd) > S.RESERVATION_USD:
            units.append((frozenset(r.attempt_ids), E.usd(r.amount_usd)))
    state.overruns = [
        (ids, amount, any(ids <= set(v.attempt_ids) for v in state.reviews))
        for ids, amount in units
    ]


def summary(state: SmokeState) -> dict:
    """A plain view for the operator's status command (never for the agent)."""
    return {
        "attempts": [
            {
                "attempt_id": a.attempt_id,
                "sequence": a.opened.sequence,
                "state": a.state,
                "source": a.source,
                "amount_usd": None if a.amount is None else E.usd_text(a.amount),
                "label": a.label,
                "closed": a.closed,
                "succeeded": a.succeeded,
                "reasons": a.reasons,
            }
            for a in state.attempts
        ],
        "reconciled_cumulative_usd": E.usd_text(state.reconciled_cumulative),
        "cap_usd": E.usd_text(S.CAP_USD),
        "reservation_usd": E.usd_text(S.RESERVATION_USD),
        "terminal_unresolved": state.terminal,
        "smoke_succeeded": state.smoke_succeeded,
        "terminal": S.SMOKE_SUCCEEDED if state.smoke_succeeded else None,
        "cap_exhausted": state.cap_exhausted,
        "isolation_identifier": None if state.isolation is None else state.isolation.identifier,
        "window_closed": bool(state.window_closes),
        "problems": state.problems,
        "notes": state.notes,
    }


def dumps(value) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=str)
