"""The M11D smoke evidence: every file under data/qualification/m11d/v4-smoke/ (decision 0040).

Each is written once, reloaded and validated again (the B-4b ``persist`` discipline). Derived
values are validated against the evidence beside them in the same model (the evidence-
consistency invariant); relationships across files (the journal behind a close, the attempts an
owner record names) are checked by the accounting scan.

None of this is a RunRecordV4 field (0033 §A6, 0034 amendment): accounting states, PARTIAL
amounts, reconciliation records and the isolation identifier sit beside the record, never in it.
No model here has a field for a key, a token or a header.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, field_validator, model_validator

from safeops.domain import StrictModel as _Strict
from safeops.experiment.qualification.bundle import UUID4, Text
from safeops.experiment.schema import CachePolicy, ModelCallUsage
from safeops.experiment.smoke import protocol as S

FORMAT_VERSION = 1

AttemptId = Annotated[str, Field(pattern=UUID4)]
Commit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
# Exact decimal USD as text: never a float, never negative, never an exponent.
Usd = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,8})(\.[0-9]{1,30})?$")]
NonEmpty = Annotated[str, Field(min_length=1, max_length=4000)]
Count = Annotated[int, Field(ge=0)]

# A non-secret accounting identifier (0033 §A6: a workspace name, a key's label, an alias, a
# scope name). A value shaped like a provider key is refused outright.
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@ -]{0,127}$")
_SECRET_SHAPES = (
    re.compile(r"sk-ant", re.I),
    re.compile(r"^sk-", re.I),
    re.compile(r"bearer\s", re.I),
)


def secret_shaped(text: str) -> bool:
    return any(p.search(text) for p in _SECRET_SHAPES)


def usd(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def usd_text(value: Decimal) -> str:
    """Exact fixed-point text (never an exponent: Decimal("0E-6") is written "0.000000")."""
    return format(value, "f")


class _Evidence(_Strict):
    format_version: Literal[1]


class FamilySurface(_Strict):
    family: Literal["C1", "C2", "C3", "C4"]
    state: Literal["qualified"]
    detail: Text


class SmokeUnit(_Strict):
    """The frozen unit, as this attempt ran it."""

    fault_id: Literal["bad-deployment-config"]
    fault_seed: Literal[0]
    trial_index: Literal[0]
    variant_index: Literal[3]
    variant_id: NonEmpty
    max_tokens: Literal[128000]


class AdmissionSnapshot(_Strict):
    """The authoritative pre-attempt budget state the attempt was admitted on (§A6)."""

    reconciled_cumulative_usd: Usd
    reservation_usd: Usd
    cap_usd: Usd

    @model_validator(mode="after")
    def _admitted(self) -> AdmissionSnapshot:
        p = []
        if usd(self.reservation_usd) != S.RESERVATION_USD or usd(self.cap_usd) != S.CAP_USD:
            p.append("the reservation and cap are the frozen $0.25 and $1.00")
        if usd(self.reconciled_cumulative_usd) + usd(self.reservation_usd) > usd(self.cap_usd):
            p.append("admitted only when reconciled cumulative + reservation <= cap")
        if p:
            raise ValueError("; ".join(p))
        return self


class AttemptOpened(_Evidence):
    """Written, reloaded and validated before any provider request can occur (0040 A)."""

    kind: Literal["m11d_smoke_attempt_opened"]
    attempt_id: AttemptId
    sequence: Annotated[int, Field(ge=1)]  # ordering identity: 1 + the attempts before it
    opened_at: AwareDatetime
    qualified_commit: Commit  # HEAD, at which C1-C4 are all qualified (0033 §A1)
    tree_clean: Literal[True]
    infrastructure_id: NonEmpty
    families: list[FamilySurface]
    unit: SmokeUnit
    provider: NonEmpty
    model_id: NonEmpty
    cache_policy: CachePolicy
    isolation_identifier: NonEmpty
    isolation_declaration_id: AttemptId
    admission: AdmissionSnapshot

    @model_validator(mode="after")
    def _surface(self) -> AttemptOpened:
        if [f.family for f in self.families] != ["C1", "C2", "C3", "C4"]:
            raise ValueError("the qualified surface names C1, C2, C3 and C4, in order")
        return self


class CallJournalRow(_Evidence):
    """One provider attempt's ledger row, durably journaled the moment it is recorded (0040 A).
    The row is the production `model_calls` representation itself, never a second schema."""

    kind: Literal["m11d_smoke_call"]
    attempt_id: AttemptId
    journaled_at: AwareDatetime
    call: ModelCallUsage


class CriterionResult(_Strict):
    criterion: Annotated[int, Field(ge=1, le=14)]
    status: Literal["held", "not_held", "not_applicable"]
    detail: Text


class CloseAccounting(_Strict):
    """The attempt's accounting result at close: RECONCILED from its own ledger (source local),
    or UNRECONCILED with any known amount labelled PARTIAL. UNRESOLVED is owner-entered only."""

    state: Literal["RECONCILED", "UNRECONCILED"]
    source: Literal["local"] | None
    calls: Count
    unknown_usage_calls: Count
    cost_usd: Usd | None  # RECONCILED: the actual priced cost, never clipped
    known_cost_usd: Usd | None  # UNRECONCILED: a known lower bound, never called actual
    known_cost_label: Literal["PARTIAL"] | None
    rate_card: dict[str, str] | None  # RateRow.identity() of the select_rate edition
    # The whole edition, as its rate-card row: the close is re-verified against the edition it
    # was priced under (0030 amendment §2), never against whatever rate-card files exist later.
    rate_row: dict[str, str] | None
    incomplete_reason: Text | None

    @model_validator(mode="after")
    def _consistent(self) -> CloseAccounting:
        p = []
        if self.unknown_usage_calls > self.calls:
            p.append("more unknown-usage calls than calls")
        if (self.rate_row is None) != (self.rate_card is None):
            p.append("a priced edition is stored whole, with its identity, or not at all")
        if self.state == S.RECONCILED:
            if self.source != S.SOURCE_LOCAL or self.cost_usd is None:
                p.append("RECONCILED at close is source local, with its actual cost")
            if self.unknown_usage_calls or self.known_cost_usd or self.known_cost_label:
                p.append("RECONCILED means every call completely priced: no PARTIAL amount")
            if self.incomplete_reason is not None:
                p.append("a RECONCILED attempt has no incomplete-pricing reason")
            if (self.rate_card is None) != (self.calls == 0):
                p.append("a priced call carries its rate card; no call needs none")
        else:
            if self.source is not None or self.cost_usd is not None:
                p.append("UNRECONCILED has no source and no actual cost")
            if (self.known_cost_label == S.PARTIAL) != (self.known_cost_usd is not None):
                p.append("a known UNRECONCILED amount is labelled PARTIAL, and only it")
            if not self.incomplete_reason:
                p.append("UNRECONCILED says why pricing is incomplete")
        if p:
            raise ValueError("; ".join(p))
        return self

    def amount(self) -> Decimal | None:
        """The known amount: actual (RECONCILED) or PARTIAL (UNRECONCILED)."""
        return usd(self.cost_usd if self.state == S.RECONCILED else self.known_cost_usd)


class RecordRef(_Strict):
    run_id: AttemptId
    path: NonEmpty  # relative to the smoke root
    sha256: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]

    @field_validator("path")
    @classmethod
    def _relative(cls, v: str) -> str:
        if v.startswith("/") or ".." in v.split("/"):
            raise ValueError("the record path is relative to the smoke root, without ..")
        return v


class CloseObservations(_Strict):
    """What the coordinator observed at close that §A1's criteria 9 and 13 are derived from, kept
    so a later scan can re-derive every criterion from stored evidence alone."""

    head_after: Commit | None  # HEAD when the attempt ended
    tree_clean_after: bool
    campaign_before: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    campaign_after: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
    record_outside_campaign: bool  # the record isn't under the campaign's runs directory


class AttemptClose(_Evidence):
    """Written once the attempt's path has ended; the attempt is cleanly closed only after it is
    written, reloaded and validated (0040 A)."""

    kind: Literal["m11d_smoke_attempt_close"]
    attempt_id: AttemptId
    closed_at: AwareDatetime
    accounting: CloseAccounting
    overrun_review_required: bool
    failure_stage: Text | None
    error: Text | None
    observations: CloseObservations
    criteria: list[CriterionResult]
    succeeded: bool
    run_record: RecordRef | None

    @model_validator(mode="after")
    def _consistent(self) -> AttemptClose:
        p = []
        if [c.criterion for c in self.criteria] != [n for n, _ in S.CRITERIA]:
            p.append("the close records §A1's criteria 1-14, each once, in order")
        for c in self.criteria:
            if c.status == "not_applicable" and c.criterion not in S.ROUTING_CRITERIA:
                p.append(f"criterion {c.criterion} always applies")
        if self.succeeded != all(c.status != "not_held" for c in self.criteria):
            p.append("succeeded is exactly: no criterion not held")
        amount = self.accounting.amount()
        if self.overrun_review_required != (amount is not None and amount > S.RESERVATION_USD):
            p.append("an amount above the $0.25 reservation requires owner review, and only it")
        if self.succeeded and (self.run_record is None or self.failure_stage is not None):
            p.append("a successful smoke has its record and no failure stage")
        if p:
            raise ValueError("; ".join(p))
        return self


# --- owner records (append-only; decision 0040 B-D) -----------------------------------------------


def _no_secret(value: str, field: str) -> str:
    if secret_shaped(value):
        raise ValueError(f"{field} looks like a credential; only non-secret text is kept")
    return value


class IsolationDeclaration(_Evidence):
    """The owner's provider-isolation declaration (0033 §A6): a non-secret identifier, the
    window's start, and the four operational confirmations."""

    kind: Literal["m11d_isolation_declaration"]
    declaration_id: AttemptId
    at: AwareDatetime
    identifier: NonEmpty
    window_start: AwareDatetime
    identity_dedicated_to_window: Literal[True]
    no_unrelated_workload_expected: Literal[True]
    non_secret_identifier_known: Literal[True]
    provider_usage_inspectable: Literal[True]
    note: Text

    @field_validator("identifier")
    @classmethod
    def _identifier(cls, v: str) -> str:
        if not _IDENTIFIER.fullmatch(v):
            raise ValueError("the identifier is a short non-secret label")
        return _no_secret(v, "identifier")

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        return _no_secret(v, "note")


class ProviderReconciliation(_Evidence):
    """An owner-entered provider-side reconciliation (0033 §A6 steps 3-7): the amount the
    provider's own records establish for exactly the attempts it covers, never per attempt
    unless it covers one."""

    kind: Literal["m11d_provider_reconciliation"]
    reconciliation_id: AttemptId
    at: AwareDatetime
    attempt_ids: Annotated[list[AttemptId], Field(min_length=1)]
    amount_usd: Usd
    source: Literal["provider"]
    source_category: Literal[
        "billing_record",
        "usage_record",
        "request_level_usage_or_cost_record",
        "other_authoritative_provider_accounting",
    ]
    isolation_identifier: NonEmpty
    evidence_note: NonEmpty

    @model_validator(mode="after")
    def _shape(self) -> ProviderReconciliation:
        if len(set(self.attempt_ids)) != len(self.attempt_ids):
            raise ValueError("an attempt is named once")
        _no_secret(self.evidence_note, "evidence_note")
        return self


class UnresolvedRecord(_Evidence):
    """The owner's record that an attempt's actual charge can't be established (§A6): terminal,
    the cap treated as exhausted, forever."""

    kind: Literal["m11d_unresolved"]
    unresolved_id: AttemptId
    at: AwareDatetime
    attempt_ids: Annotated[list[AttemptId], Field(min_length=1)]
    note: NonEmpty

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        return _no_secret(v, "note")


class OverrunReview(_Evidence):
    """The owner's review of an amount above the reservation (0033 §A1, §A6). It records the
    review only: no amount changes, and it lifts no other block."""

    kind: Literal["m11d_overrun_review"]
    review_id: AttemptId
    at: AwareDatetime
    attempt_ids: Annotated[list[AttemptId], Field(min_length=1)]
    note: NonEmpty

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        return _no_secret(v, "note")


class WindowClose(_Evidence):
    """The smoke window's formal end (0040 B). No attempt starts after it."""

    kind: Literal["m11d_window_close"]
    close_id: AttemptId
    at: AwareDatetime
    window_end: AwareDatetime
    note: NonEmpty

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        return _no_secret(v, "note")


class FailureReview(_Evidence):
    """The owner's review of one attempt that didn't succeed (0040, second owner amendment B-D):
    `repair` names the reviewed repair commit (a full SHA that must be proved in the current HEAD
    and proved absent from the failed attempt's qualified commit, 2026-12-06 amendment; checked
    when written and again at every admission, never stored as a result); `no_repair` says, in
    non-secret text, why no code or configuration repair is required. It clears only the review
    requirement."""

    kind: Literal["m11d_failure_review"]
    review_id: AttemptId
    at: AwareDatetime
    attempt_id: AttemptId
    disposition: Literal["repair", "no_repair"]
    repair_commit: Commit | None
    reason: Text | None

    @model_validator(mode="after")
    def _disposition(self) -> FailureReview:
        if self.disposition == "repair":
            if self.repair_commit is None or self.reason is not None:
                raise ValueError("a repair review names its full repair commit, and only that")
        elif self.repair_commit is not None or not (self.reason or "").strip():
            raise ValueError("a no_repair review gives its reason, and no commit")
        if self.reason is not None:
            _no_secret(self.reason, "reason")
        return self


OWNER_MODELS: dict[str, type[_Evidence]] = {
    "isolation": IsolationDeclaration,
    "reconciliation": ProviderReconciliation,
    "unresolved": UnresolvedRecord,
    "overrun-review": OverrunReview,
    "window-close": WindowClose,
    "failure-review": FailureReview,
}
OWNER_ID_FIELD = {
    "isolation": "declaration_id",
    "reconciliation": "reconciliation_id",
    "unresolved": "unresolved_id",
    "overrun-review": "review_id",
    "window-close": "close_id",
    "failure-review": "review_id",
}


def at_of(record) -> datetime:
    return record.at
