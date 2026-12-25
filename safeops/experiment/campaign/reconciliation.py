"""Write-once provider-side reconciliation evidence (decision 0047 A19.4; §12; 0033 §A6; after
decision 0040's provider reconciliation record).

An UNRECONCILED attempt (a call whose cost can't be priced completely from its own ledger row,
for example a provider_error row, O1) keeps its PARTIAL known amount until the owner reconciles
it from the provider's own billing or usage records, or records that reconciliation is
impossible (UNRESOLVED: the role's cap is then exhausted, §12). That reconciliation is retained
first as one write-once evidence document, then as the authoritative accounting event in the
manifest: the evidence is never written after, or without, the event it supports, and the
manifest event stays authoritative for state. No second ledger exists: the event feeds the
existing M14B-2 ledgers and A18.4 unchanged, and the M14B-1 `attempt_accounted` schema is
unchanged (no source field).

**Storage.** One document per attempt, `<attempt_id>.json`, under
`data/campaign/m14/reconciliations/` for Phase A and `<qualification dir>/reconciliations/` for
the qualification. A second reconciliation of the same attempt is refused unless it is byte for
byte the retained one (a restart completing the same reconciliation). A malformed document fails
closed.

**Content.** `attempt_id`, `role`, `result` (`reconciled` with `amount_usd`, or `unresolved` with
none), `source_category` (0040 §A6 step 3's provider-side categories), a non-secret `reference`
naming where the owner read it (never a key, token or secret-shaped string), and `recorded_at`.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.admission import record_required_stop
from safeops.experiment.campaign.durable import (
    DurableEvidenceError,
    canonical,
    read_regular,
    strict_object,
    write_once,
)
from safeops.experiment.campaign.freeze import _SECRET_SHAPED
from safeops.experiment.campaign.manifest import (
    Accounting,
    EventKind,
    ManifestError,
    make_event,
    parse_manifest,
    serialize_event,
)
from safeops.experiment.campaign.money import MoneyError, parse_usd
from safeops.experiment.campaign.state import Stage, append, load

RECONCILIATION_FORMAT = "safeops-m14-reconciliation-evidence"
RECONCILIATION_VERSION = 1
CAMPAIGN_RECONCILIATIONS = "reconciliations"  # under data/campaign/m14/
# 0033 §A6 step 3's acceptable categories of authoritative provider-side evidence (as 0040).
SOURCE_CATEGORIES = (
    "billing_record",
    "usage_record",
    "request_level_usage_or_cost_record",
    "other_authoritative_provider_accounting",
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:/#()-]{0,198}[A-Za-z0-9)]")
_FIELDS = (
    "amount_usd",
    "attempt_id",
    "format",
    "format_version",
    "recorded_at",
    "reference",
    "result",
    "role",
    "source_category",
)


class ReconciliationError(ValueError):
    """Reconciliation evidence that is malformed, conflicting or not applicable. Nothing new
    is retained."""


class RetainedReconciliationMismatch(Exception):
    """RV-F1 and QR-RV1 (owner rulings): evidence of this attempt is retained without its
    accounting event and the operator's input differs from it. Operator action (exit 14);
    nothing is written. Not a ReconciliationError, so no caller reports it as a plain refusal."""


class RetainedReconciliationUnverifiable(Exception):
    """RV-F1 and QR-RV1 (owner rulings): evidence of this attempt is retained without its
    accounting event but is corrupt or cannot be verified. Integrity (exit 16); nothing is
    written."""


class ReconciliationRole(StrEnum):
    QUALIFICATION = "qualification"
    PHASE_A = "phase_a"


class ReconciliationResult(StrEnum):
    RECONCILED = "reconciled"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True)
class Reconciliation:
    attempt_id: str
    role: ReconciliationRole
    result: ReconciliationResult
    amount_usd: str | None
    source_category: str
    reference: str
    recorded_at: str

    @property
    def accounting(self) -> Accounting:
        if self.result is ReconciliationResult.RECONCILED:
            return Accounting.RECONCILED
        return Accounting.UNRESOLVED

    def document(self) -> dict:
        return {
            "format": RECONCILIATION_FORMAT,
            "format_version": RECONCILIATION_VERSION,
            "attempt_id": self.attempt_id,
            "role": self.role.value,
            "result": self.result.value,
            "amount_usd": self.amount_usd,
            "source_category": self.source_category,
            "reference": self.reference,
            "recorded_at": self.recorded_at,
        }


def check(doc: object) -> Reconciliation:
    """A reconciliation document's own shape. Error messages never quote supplied values."""
    if type(doc) is not dict or tuple(sorted(doc)) != _FIELDS:
        raise ReconciliationError("a reconciliation document has exactly the frozen fields")
    if (doc["format"], doc["format_version"]) != (RECONCILIATION_FORMAT, RECONCILIATION_VERSION):
        raise ReconciliationError("not a reconciliation evidence document of this version")
    if type(doc["attempt_id"]) is not str or _UUID.fullmatch(doc["attempt_id"]) is None:
        raise ReconciliationError("attempt_id is not an attempt id")
    try:
        role = ReconciliationRole(doc["role"])
        result = ReconciliationResult(doc["result"])
    except (ValueError, TypeError):
        raise ReconciliationError("role or result is not a frozen value") from None
    amount = doc["amount_usd"]
    if result is ReconciliationResult.RECONCILED:
        try:
            parse_usd(amount)
        except (MoneyError, TypeError):
            raise ReconciliationError("a reconciled amount is a plain decimal string") from None
    elif amount is not None:
        raise ReconciliationError("an unresolved reconciliation records no amount")
    if doc["source_category"] not in SOURCE_CATEGORIES:
        raise ReconciliationError("source_category is not a provider-side source category")
    ref = doc["reference"]
    if type(ref) is not str or _REFERENCE.fullmatch(ref) is None or _SECRET_SHAPED.search(ref):
        raise ReconciliationError("reference must be a short, non-secret identifier")
    if type(doc["recorded_at"]) is not str or _AT.fullmatch(doc["recorded_at"]) is None:
        raise ReconciliationError("recorded_at is not a UTC timestamp")
    return Reconciliation(
        attempt_id=doc["attempt_id"],
        role=role,
        result=result,
        amount_usd=amount,
        source_category=doc["source_category"],
        reference=ref,
        recorded_at=doc["recorded_at"],
    )


def read(directory: Path, attempt_id: str) -> Reconciliation | None:
    """The retained reconciliation of `attempt_id`, or None if none was retained. Anything else
    there (unreadable, malformed, another attempt's) fails closed."""
    if type(attempt_id) is not str or _UUID.fullmatch(attempt_id) is None:
        raise ReconciliationError("not an attempt id")
    try:
        raw = read_regular(Path(directory) / f"{attempt_id}.json")
    except FileNotFoundError:
        return None
    except (OSError, DurableEvidenceError):
        raise ReconciliationError("the retained reconciliation is unreadable") from None
    try:
        rec = check(strict_object(raw))
    except DurableEvidenceError:
        raise ReconciliationError("the retained reconciliation is not canonical JSON") from None
    if rec.attempt_id != attempt_id:
        raise ReconciliationError("the retained reconciliation names another attempt")
    return rec


def retain(directory: Path, rec: Reconciliation) -> Reconciliation:
    """Retain `rec` once. Retaining exactly the same document again is a no-op (a restart
    finishing the same reconciliation); any different second reconciliation is refused."""
    check(rec.document())
    existing = read(directory, rec.attempt_id)
    if existing is not None:
        if existing != rec:
            raise ReconciliationError("this attempt already has a different reconciliation")
        return existing
    Path(directory).mkdir(parents=True, exist_ok=True)
    write_once(Path(directory) / f"{rec.attempt_id}.json", canonical(rec.document()))
    if read(directory, rec.attempt_id) != rec:
        raise ReconciliationError("the reconciliation does not read back as written")
    return rec


def _not_below_partial(rec: Reconciliation, partial: str | None) -> None:
    if rec.result is ReconciliationResult.RECONCILED and partial is not None:
        if Decimal(rec.amount_usd) < Decimal(partial):
            raise ReconciliationError(
                "the reconciled amount is below the cost already known from the attempt's own"
                " ledger: contradictory"
            )


# --- the qualification ---------------------------------------------------------------------------


def reconcile_qualification(loaded: q.Loaded, rec: Reconciliation) -> q.Loaded:
    """Reconcile one UNRECONCILED qualification attempt: evidence first, then its accounting
    event (A19.4).

    QR-RV1 (owner ruling, M14B-4): the RV-F1 behaviour on the qualification manifest. (a) Before
    any evidence is retained, the qualification manifest's own fold (the fold that event is
    appended to) must accept the event appended to `loaded.raw`; otherwise ReconciliationError,
    nothing written. (b) Evidence already retained for this attempt without its event (a crash
    between the two) is verified and, when it equals the input except `recorded_at`, completes:
    the event is built from the stored evidence (its own `recorded_at`), after the same check
    (a). A differing input is RetainedReconciliationMismatch, a corrupt or unverifiable document
    RetainedReconciliationUnverifiable; both write nothing. The caller holds the campaign lock
    and then the qualification lock (QualificationService.reconcile, N-8) throughout.

    QRR-F1 (owner ruling, M14B-4a-1): while another qualification attempt is pending, the
    reconciliation is refused (ReconciliationError, 12) before any evidence is retained or any
    event appended, matching the campaign fold's pending-reservation rule; the qualification fold
    itself is unchanged. A differing input (14) or unverifiable stored evidence (16) is still
    reported first."""
    if rec.role is not ReconciliationRole.QUALIFICATION:
        raise ReconciliationError("not a qualification reconciliation")
    attempt = loaded.state.attempts.get(rec.attempt_id)
    if attempt is None or attempt.accounting is not Accounting.UNRECONCILED:
        raise ReconciliationError("only an UNRECONCILED qualification attempt is reconciled")
    directory = loaded.qdir / q.RECONCILIATIONS_DIR
    stored = _retained_for_retry(directory, rec)
    effective = rec if stored is None else stored
    _not_below_partial(effective, attempt.cost_usd)
    pending = loaded.state.pending()
    if pending is not None and pending.attempt_id != effective.attempt_id:
        # QRR-F1 (owner ruling, M14B-4a-1): the campaign fold's pending-reservation rule on this
        # path. No cost evidence while another attempt is unresolved: an A18.4 STOP it required
        # would leave that attempt unresolvable after a `terminate`. Re-running the
        # qualification resolves it (admission refuses it while this one is UNRECONCILED).
        raise ReconciliationError(
            f"qualification attempt {pending.attempt_id} is pending: no cost evidence is retained"
            " or accounted until it is resolved; nothing written"
        )
    event = q.make_event(
        q.QEventKind.ACCOUNTED,
        len(q.parse(loaded.raw)),
        effective.recorded_at,
        attempt_id=effective.attempt_id,
        accounting=effective.accounting.value,
        cost_usd=effective.amount_usd,
    )
    try:  # QR-RV1 (a): the qualification fold of exactly the bytes the append will publish
        q.load(loaded.raw + serialize_event(event))
    except ManifestError as exc:  # incl. QualificationError
        raise ReconciliationError(
            f"the qualification fold refuses the accounting event, so nothing is retained: {exc}"
        ) from None
    if stored is None:
        retain(directory, effective)
    return q.record_accounting(
        loaded,
        attempt_id=effective.attempt_id,
        accounting=effective.accounting,
        cost_usd=effective.amount_usd,
        at=effective.recorded_at,
    )


# --- Phase A (the campaign manifest; the B3b orchestrator and CLI call this) ----------------------


def _input(rec: Reconciliation) -> dict:
    """What the operator supplies: the whole document except the time it was recorded."""
    doc = rec.document()
    del doc["recorded_at"]
    return doc


def _retained_for_retry(directory: Path, rec: Reconciliation) -> Reconciliation | None:
    """RV-F1 (b), and QR-RV1 for the qualification: the evidence retained for `rec.attempt_id`
    without its event, verified intact, of this role and equal to the operator's input (except
    `recorded_at`); None if none."""
    try:
        stored = read(directory, rec.attempt_id)
    except ReconciliationError as exc:
        raise RetainedReconciliationUnverifiable(
            f"the retained reconciliation of this attempt cannot be verified ({exc}); nothing"
            " written"
        ) from None
    if stored is None:
        return None
    if stored.role is not rec.role:
        role = "Phase-A" if rec.role is ReconciliationRole.PHASE_A else "qualification"
        raise RetainedReconciliationUnverifiable(
            f"the retained reconciliation of this attempt is not a {role} one; nothing written"
        )
    if _input(stored) != _input(rec):
        raise RetainedReconciliationMismatch(
            "a reconciliation of this attempt is retained without its event and this input"
            " differs from it; nothing written (repeat it with the retained values)"
        )
    return stored


def reconcile_campaign(
    manifest_path: Path,
    old: bytes,
    rec: Reconciliation,
    *,
    campaign_dir: Path,
    qualification_run_ids: frozenset,
) -> bytes:
    """Reconcile one UNRECONCILED Phase-A attempt (`rec.attempt_id` is its reservation id):
    write-once evidence under `<campaign_dir>/reconciliations/`, then the unchanged M14B-1
    `attempt_accounted` event, then the overrun STOP that event itself requires (A18.4), if any.
    Returns the manifest's new bytes.

    RV-F1 (owner ruling): evidence is never left without its event. (a) Before any evidence is
    retained, B1's fold must accept the event appended to `old` (no closed campaign, F-RC1; no
    other pending reservation; every other B1 rule); otherwise ReconciliationError, nothing
    written. (b) Evidence already retained for this attempt without its event (a crash between
    the two, A19.4) is verified and, when it equals the input except `recorded_at`, completes:
    the event is built from the stored evidence (its own `recorded_at`), after the same check (a).
    A differing input is RetainedReconciliationMismatch, a corrupt or unverifiable document
    RetainedReconciliationUnverifiable; both write nothing. The caller holds the campaign lock
    (PhaseACampaign.reconcile, N-8) throughout."""
    if rec.role is not ReconciliationRole.PHASE_A:
        raise ReconciliationError("not a Phase-A reconciliation")
    state = load(old, qualification_run_ids=qualification_run_ids)
    if state.closed is not None:
        # F-RC1 (owner ruling, M14B-3b-2b-2): once B1's fold has accepted the campaign's close
        # (normal or termination), nothing is retained or appended: no orphan evidence.
        raise ReconciliationError("the campaign is already closed: nothing is reconciled")
    r = state.reservations.get(rec.attempt_id)
    if r is None or r.stage is not Stage.FINISHED or r.accounting is not Accounting.UNRECONCILED:
        raise ReconciliationError("only an UNRECONCILED Phase-A attempt is reconciled")
    directory = Path(campaign_dir) / CAMPAIGN_RECONCILIATIONS
    stored = _retained_for_retry(directory, rec)
    effective = rec if stored is None else stored
    _not_below_partial(effective, r.cost_usd)
    seq = len(parse_manifest(old))
    event = make_event(
        EventKind.ATTEMPT_ACCOUNTED,
        seq,
        effective.recorded_at,
        reservation_id=effective.attempt_id,
        accounting=effective.accounting.value,
        cost_usd=effective.amount_usd,
    )
    try:  # RV-F1 (a): B1's fold of exactly the bytes the append will publish
        load(old + serialize_event(event), qualification_run_ids=qualification_run_ids)
    except ManifestError as exc:
        raise ReconciliationError(
            f"B1's fold refuses the accounting event, so nothing is retained: {exc}"
        ) from None
    if stored is None:
        retain(directory, effective)
    raw = append(Path(manifest_path), old, event, qualification_run_ids=qualification_run_ids)
    after = load(raw, qualification_run_ids=qualification_run_ids)
    if after.required_stop is not None and after.required_stop.trigger_seq == seq:
        raw = record_required_stop(
            Path(manifest_path),
            raw,
            at=effective.recorded_at,
            qualification_run_ids=qualification_run_ids,
        )
    return raw


def campaign_reconciliations(raw: bytes) -> list[tuple[str, Accounting, str | None]]:
    """Every Phase-A accounting event of a campaign manifest that replaced an UNRECONCILED one."""
    out, last = [], {}
    for e in parse_manifest(raw):
        if e["kind"] != EventKind.ATTEMPT_ACCOUNTED.value:
            continue
        rid, accounting = e["reservation_id"], Accounting(e["accounting"])
        if last.get(rid) is Accounting.UNRECONCILED and accounting is not Accounting.UNRECONCILED:
            out.append((rid, accounting, e["cost_usd"]))
        last[rid] = accounting
    return out


def verify_accounting(
    reconciled: list[tuple[str, Accounting, str | None]], directory: Path
) -> tuple[str, ...]:
    """Cross-check (status, close, population): every reconciliation event (an accounting that
    followed an UNRECONCILED one) has its retained evidence, matching. Returns problem codes."""
    problems = []
    for attempt_id, accounting, cost in reconciled:
        try:
            rec = read(directory, attempt_id)
        except ReconciliationError:
            problems.append(f"reconciliation_unreadable:{attempt_id}")
            continue
        if rec is None:
            problems.append(f"reconciliation_evidence_missing:{attempt_id}")
        elif (rec.accounting, rec.amount_usd) != (accounting, cost):
            problems.append(f"reconciliation_evidence_mismatch:{attempt_id}")
    return tuple(problems)


_EVIDENCE_NAME = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json")


def verify_retained(
    reconciled: list[tuple[str, Accounting, str | None]],
    directory: Path,
    *,
    role: ReconciliationRole,
) -> tuple[str, ...]:
    """The decision-boundary cross-check (A19.4; Repair 1, NB-2): `verify_accounting` (every
    reconciliation event has its matching retained evidence), and also every retained evidence
    document is one of this log's reconciliation events, of this role, and no attempt is
    reconciled twice. Returns problem codes; () when consistent. Fails closed on an unreadable
    directory or a foreign file. Reads only: nothing is written, no second ledger."""
    problems = list(verify_accounting(reconciled, directory))
    ids = [attempt_id for attempt_id, _accounting, _cost in reconciled]
    for attempt_id in sorted({i for i in ids if ids.count(i) > 1}):
        problems.append(f"reconciliation_duplicate:{attempt_id}")
    for attempt_id in sorted(set(ids)):
        try:
            rec = read(directory, attempt_id)
        except ReconciliationError:
            continue  # verify_accounting reported it
        if rec is not None and rec.role is not role:
            problems.append(f"reconciliation_role_mismatch:{attempt_id}")
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        return tuple(problems)  # no evidence retained at all
    except OSError:
        return (*problems, "reconciliation_directory_unreadable")
    if not stat.S_ISDIR(st.st_mode):
        return (*problems, "reconciliation_directory_unreadable")
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return (*problems, "reconciliation_directory_unreadable")
    for name in names:
        m = _EVIDENCE_NAME.fullmatch(name)
        if m is None:
            problems.append("reconciliation_foreign_file")
        elif m.group(1) not in ids:
            problems.append(f"reconciliation_event_missing:{m.group(1)}")
    return tuple(problems)
