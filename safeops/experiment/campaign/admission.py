"""The M14B-2 admission control plane (decision 0047 §9, §12, §16; amendments A3, A7-A9;
clarifications A15-A18).

**What admission is.** A deterministic, fail-closed decision about one reserved attempt, made
before `attempt_started`, from the actual freeze bytes, supplied non-secret evidence, the retained
provider-capacity proof and the role's ledger. It never sends a provider request, touches a
cluster, starts or counts an attempt, writes a record or opens condition 4's window (A3, A18.6).
An accepted admission is only `admission_accepted` plus a $0.25 reservation that is a guard, not
a cost: never held, accumulated, released or refunded (§12; 0033 §A6).

**Roles.** `phase_a` and `qualification` are provider-backed; `do_nothing` is not, so it skips
exactly the provider checks (identity, capacity, ledger, reservation) and keeps every other §9
check, cluster credentials included (§9, A18.3).

**Checks, in the fixed diagnostic order of `Check`** (the order carries no scientific priority:
every failing check is reported, and one refusal groups them):

Condition 6 (§9's non-budget admission and provenance checks):
- `evidence`: the evidence document's envelope is malformed or of another version;
- `freeze_identity`: `freeze.json` unreadable, its recomputed SHA-256 not the retained anchor,
  the retained anchors disagreeing, or anchored bytes that are not a valid freeze;
- `source`: the checkout's commit is not the frozen one, or the tree is not clean;
- `surface`: a frozen surface file's local bytes differ or are missing, or extra paths are
  claimed;
- `schedule_unit`: a schedule hash, the campaign commit or the model disagrees with the freeze,
  or the unit is not the frozen schedule's (or the frozen qualification unit);
- `image_lock`: the on-disk lock's digests are not the freeze's;
- `images`: a running image's digest is missing, malformed, a tag only, unknown to the lock,
  or different;
- `platform`: the Kubernetes, kind or Chaos Mesh version differs;
- `config`: a bound configuration file's hash differs from the frozen surface;
- `cluster_credentials`: a credential missing, contradictory, not yet issued or expired, or,
  before the first retained Phase-A `attempt_started`, with less than 24 hours left;
- `provider_identity`: the current provider identity is missing or not the frozen one.

Condition 5 (§12's budget and capacity gate):
- `provider_capacity`: no retained ≥ $60 proof, or a duplicate, conflicting, malformed,
  foreign-identity, future-dated or below-$60 one;
- `ledger`: an earlier attempt of the role without final reconciled accounting (UNRECONCILED,
  missing, or UNRESOLVED, which exhausts the cap), or malformed ledger entries;
- `budget`: reconciled spend + $0.25 exceeds the role's cap ($1.00 qualification, $50.00
  Phase A).

Condition 6 is `freeze_or_provenance_mismatch` and condition 5 is `admission_or_budget`, exactly
A18.3: the classification follows the frozen section a check belongs to (§9 non-budget checks are
6, §12's gate is 5), never an informal category. Cluster credentials are condition 6; provider
capacity is condition 5.

**The credential boundary (A8, A18.3).** Every admission needs all three cluster credentials
valid and unexpired (`now < expires_at`). A Phase-A admission additionally needs at least 24 hours
left (`expires_at - now >= 24h`, inclusive) for as long as the campaign has no retained Phase-A
`attempt_started`; an earlier successful admission never ends that requirement. Once the first
Phase-A `attempt_started` is retained, the 24 hours are never reimposed. Qualification and
do-nothing admissions never carry the 24-hour rule.

**Recording (Phase A and do-nothing).** `admit` appends `admission_accepted`, or
`admission_refused` with its M14B-2 refusal code; the refusal itself makes the manifest require
the campaign-global STOP (state.py). The refusal and that STOP are retained together, as two
ordered events in one atomic whole-manifest publication (0047 A19.5): either both are durable or
neither is, so no crash can leave the refusal retained without its STOP. Only a
reservation fresh in stage `reserved` is admitted: an acceptance is never reused, and after an
owner `resume` the next reservation is evaluated from scratch against the evidence then current.
A qualification admission is decided here but recorded by M14B-3's qualification manifest, which
also counts qualification attempts: a refused qualification admission is never an attempt
(A18.5), and nothing here counts one.

**A manifest without the freeze anchor** is not a valid final-campaign manifest (owner ruling,
M14B-2 repair 1). `admit` refuses it with a hard `AdmissionError` and records nothing: no
refusal, no reservation, no attempt, no discard and no STOP. The immutable `campaign_opened` can
never acquire the anchor, so no owner `resume` could cure it. Condition 6 applies to a freeze
whose bytes do not match the anchor of an otherwise valid anchored manifest, never to the
anchor's absence. A historical manifest keeps exactly its earlier meaning.

**The retained-detail rule** (owner ruling, M14B-2 repair 1). Retained admission-refusal and
STOP details contain only stable check and reason information and, where useful, authoritative
frozen expected values; supplied values, transformations of supplied values, and host paths are
never retained. Every failure is a typed `Failure(check, reason, item, expected)`: `reason` is a
`Reason` code, `item` names a frozen field (a freeze key, a frozen configuration path, a
credential name, a scheduled position) and `expected` is a value from the freeze, the manifest
or the frozen methodology. `AdmissionDecision.detail()` and `record_required_stop` render only
those; an exception's text, which may quote what was supplied, never reaches retained evidence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from safeops.experiment.campaign.evidence import (
    CLUSTER_CREDENTIALS,
    EvidenceError,
    parse_accounting_entry,
    parse_capacity_proof,
    parse_cluster_credentials,
    parse_config,
    parse_evidence_document,
    parse_images,
    parse_platform,
    parse_provider,
    parse_source,
    parse_surface,
    require_aware,
)
from safeops.experiment.campaign.freeze import (
    HEX64,
    Freeze,
    FreezeError,
    FreezeUnavailable,
    parse_freeze,
    read_freeze,
)
from safeops.experiment.campaign.manifest import (
    MAX_DETAIL,
    Accounting,
    EventKind,
    RefusalCode,
    StopReason,
    make_event,
    parse_manifest,
    publish,
    serialize_event,
)
from safeops.experiment.campaign.money import (
    PHASE_A_CAP_USD,
    QUALIFICATION_CAP_USD,
    RESERVATION_USD,
    admits_reservation,
    capacity_sufficient,
    exact_sum,
)
from safeops.experiment.campaign.schedule import Role, positions, schedule_sha256
from safeops.experiment.campaign.state import CampaignState, Stage, append, load

CONDITION_5 = StopReason.ADMISSION_OR_BUDGET  # §6.5 condition 5: §12's budget/capacity gate
CONDITION_6 = StopReason.FREEZE_OR_PROVENANCE_MISMATCH  # §6.5 condition 6: §9 non-budget checks
FIRST_PHASE_A_CREDENTIAL_MINIMUM = timedelta(hours=24)  # A8
QUALIFICATION_UNIT = ("bad-deployment-config", 0, 0)  # §10, Reading R5
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class AdmissionError(ValueError):
    """Admission cannot be evaluated at all (an ineligible state or a malformed request). No
    decision exists and nothing is recorded."""


class AdmissionRole(StrEnum):
    QUALIFICATION = "qualification"
    PHASE_A = "phase_a"
    DO_NOTHING = "do_nothing"


PROVIDER_BACKED = frozenset({AdmissionRole.QUALIFICATION, AdmissionRole.PHASE_A})
LEDGER_CAP = {
    AdmissionRole.QUALIFICATION: QUALIFICATION_CAP_USD,
    AdmissionRole.PHASE_A: PHASE_A_CAP_USD,
}


class Check(StrEnum):
    EVIDENCE = "evidence"
    FREEZE = "freeze_identity"
    SOURCE = "source"
    SURFACE = "surface"
    SCHEDULE_UNIT = "schedule_unit"
    IMAGE_LOCK = "image_lock"
    IMAGES = "images"
    PLATFORM = "platform"
    CONFIG = "config"
    CLUSTER_CREDENTIALS = "cluster_credentials"
    PROVIDER_IDENTITY = "provider_identity"
    PROVIDER_CAPACITY = "provider_capacity"
    LEDGER = "ledger"
    BUDGET = "budget"


CHECK_ORDER = tuple(Check)
CHECK_CONDITION: dict[Check, StopReason] = {
    Check.EVIDENCE: CONDITION_6,
    Check.FREEZE: CONDITION_6,
    Check.SOURCE: CONDITION_6,
    Check.SURFACE: CONDITION_6,
    Check.SCHEDULE_UNIT: CONDITION_6,
    Check.IMAGE_LOCK: CONDITION_6,
    Check.IMAGES: CONDITION_6,
    Check.PLATFORM: CONDITION_6,
    Check.CONFIG: CONDITION_6,
    Check.CLUSTER_CREDENTIALS: CONDITION_6,
    Check.PROVIDER_IDENTITY: CONDITION_6,
    Check.PROVIDER_CAPACITY: CONDITION_5,
    Check.LEDGER: CONDITION_5,
    Check.BUDGET: CONDITION_5,
}
PROVIDER_CHECKS = frozenset({Check.PROVIDER_IDENTITY, Check.PROVIDER_CAPACITY, Check.LEDGER})


class CredentialRule(StrEnum):
    FIRST_PHASE_A = "valid_unexpired_and_24h"  # before the first retained Phase-A attempt_started
    VALID_UNEXPIRED = "valid_unexpired"


class Reason(StrEnum):
    """The stable reason codes of the retained-detail rule. A code names what failed, never what
    was supplied."""

    INVALID_EVIDENCE_FORMAT = "invalid_evidence_format"  # the evidence document's envelope
    INVALID_EVIDENCE = "invalid_evidence"  # a section that does not parse
    FREEZE_UNAVAILABLE = "freeze_unavailable"
    FREEZE_ANCHORS_DISAGREE = "freeze_anchors_disagree"
    FREEZE_HASH_MISMATCH = "freeze_hash_mismatch"
    FREEZE_INVALID = "freeze_invalid"
    SOURCE_COMMIT_MISMATCH = "source_commit_mismatch"
    TREE_NOT_CLEAN = "tree_not_clean"
    SURFACE_HASH_MISMATCH = "surface_hash_mismatch"
    SURFACE_EVIDENCE_MISSING = "surface_evidence_missing"
    SURFACE_PATH_NOT_FROZEN = "surface_path_not_frozen"
    SCHEDULE_HASH_MISMATCH = "schedule_hash_mismatch"
    OPENING_SCHEDULE_MISMATCH = "opening_schedule_mismatch"
    OPENING_COMMIT_MISMATCH = "opening_commit_mismatch"
    OPENING_MODEL_MISMATCH = "opening_model_mismatch"
    UNIT_NOT_SCHEDULED = "unit_not_scheduled"
    IMAGE_DIGEST_MISMATCH = "image_digest_mismatch"
    IMAGE_EVIDENCE_MISSING = "image_evidence_missing"
    IMAGE_NOT_IN_FREEZE = "image_not_in_freeze"
    PLATFORM_VERSION_MISMATCH = "platform_version_mismatch"
    CONFIG_HASH_MISMATCH = "config_hash_mismatch"
    CREDENTIAL_NOT_YET_ISSUED = "cluster_credential_not_yet_issued"
    CREDENTIAL_EXPIRED = "cluster_credential_expired"
    CREDENTIAL_UNDER_24_HOURS = "cluster_credential_under_24_hours"
    PROVIDER_IDENTITY_MISSING = "provider_identity_missing"
    PROVIDER_IDENTITY_MISMATCH = "provider_identity_mismatch"
    CAPACITY_PROOF_MISSING = "provider_capacity_proof_missing"
    CAPACITY_PROOF_DUPLICATE = "provider_capacity_proof_duplicate"
    CAPACITY_PROOF_CONFLICTING = "provider_capacity_proof_conflicting"
    CAPACITY_PROOF_INVALID = "provider_capacity_proof_invalid"
    CAPACITY_INSUFFICIENT = "provider_capacity_insufficient"
    CAPACITY_PROOF_FUTURE_DATED = "provider_capacity_proof_future_dated"
    CAPACITY_PROOF_OTHER_IDENTITY = "provider_capacity_proof_other_identity"
    LEDGER_MALFORMED = "ledger_malformed"
    LEDGER_ENTRY_INVALID = "ledger_entry_invalid"
    LEDGER_ENTRY_DUPLICATE = "ledger_entry_duplicate"
    ATTEMPT_UNACCOUNTED = "attempt_unaccounted"
    ATTEMPT_UNRECONCILED = "attempt_unreconciled"
    ATTEMPT_UNRESOLVED = "attempt_unresolved_cap_exhausted"
    BUDGET_EXCEEDED = "budget_exceeded"
    COST_OVERRUN = "cost_overrun"  # the STOP an attempt_accounted requires (A18.4)


@dataclass(frozen=True)
class Failure:
    """One failed check, as the retained-detail rule allows it to be retained: a check, a stable
    reason, and optionally a frozen field name (`item`) and an authoritative frozen value
    (`expected`). Never a supplied value, a transformation of one, or a host path."""

    check: Check
    reason: Reason
    item: str | None = None
    expected: str | None = None

    def __post_init__(self) -> None:
        if type(self.check) is not Check or type(self.reason) is not Reason:
            raise TypeError("a failure is a Check and a Reason")
        if any(v is not None and type(v) is not str for v in (self.item, self.expected)):
            raise TypeError("a failure's item and expected value are frozen strings")

    @property
    def condition(self) -> StopReason:
        return CHECK_CONDITION[self.check]

    def render(self) -> str:
        text = f"[{self.check.value}] {self.reason.value}"
        if self.item is not None:
            text += f" item={self.item}"
        if self.expected is not None:
            text += f" expected={self.expected}"
        return text


@dataclass(frozen=True)
class Ledger:
    """One role's spend ledger (§12): reconciled cumulative spend, and why it can't be trusted."""

    role: AdmissionRole
    cap: Decimal
    spent: Decimal
    problems: tuple[Reason, ...]  # stable codes only (the retained-detail rule)

    def admits(self) -> bool:
        return not self.problems and admits_reservation(self.spent, self.cap)


@dataclass(frozen=True)
class AdmissionDecision:
    """The outcome of one admission evaluation. It is never an attempt start."""

    role: AdmissionRole
    subject: str  # the campaign reservation id, or the qualification attempt id
    anchor: str | None  # the retained freeze anchor compared against
    observed_freeze_sha256: str | None  # recomputed from the bytes read; None if unreadable
    credential_rule: CredentialRule
    ledger: Ledger | None  # provider-backed roles only
    failures: tuple[Failure, ...]

    @property
    def accepted(self) -> bool:
        return not self.failures

    @property
    def reservation_usd(self) -> Decimal | None:
        """The $0.25 admission reservation of an accepted provider-backed admission."""
        return RESERVATION_USD if self.accepted and self.role in PROVIDER_BACKED else None

    @property
    def reasons(self) -> tuple[StopReason, ...]:
        found = {f.condition for f in self.failures}
        return tuple(r for r in (CONDITION_5, CONDITION_6) if r in found)

    @property
    def refusal_code(self) -> RefusalCode | None:
        reasons = self.reasons
        if not reasons:
            return None
        if reasons == (CONDITION_5,):
            return RefusalCode.CONDITION_5
        if reasons == (CONDITION_6,):
            return RefusalCode.CONDITION_6
        return RefusalCode.CONDITIONS_5_AND_6

    def detail(self) -> str:
        """Deterministic, bounded, inert diagnostics for the STOP's `detail`, under the
        retained-detail rule: the role, then each failure's check, reason code and frozen
        item and expected value. The subject is not repeated: the STOP's trigger names it."""
        if self.accepted:
            return f"{self.role.value} admission accepted"
        return _bounded(
            f"{self.role.value} admission refused: " + "; ".join(f.render() for f in self.failures)
        )


def _bounded(text: str) -> str:
    return text if len(text) <= MAX_DETAIL else text[: MAX_DETAIL - 3] + "..."


# --- ledgers ---------------------------------------------------------------------------------


def _ledger(role: AdmissionRole, items: list[tuple[str, Accounting | None, Decimal | None]]):
    problems, reconciled = [], []
    for _ident, accounting, cost in items:
        if accounting is None:  # missing rows are never $0
            problems.append(Reason.ATTEMPT_UNACCOUNTED)
        elif accounting is Accounting.UNRECONCILED:  # no admission until it is reconciled
            problems.append(Reason.ATTEMPT_UNRECONCILED)
        elif accounting is Accounting.UNRESOLVED:  # the role's cap is exhausted
            problems.append(Reason.ATTEMPT_UNRESOLVED)
        else:
            reconciled.append(cost)
    return Ledger(role, LEDGER_CAP[role], exact_sum(reconciled), tuple(problems))


def phase_a_ledger(state: CampaignState) -> Ledger:
    """The Phase-A ledger from the manifest alone: every started Phase-A attempt, refused and
    abandoned reservations excluded (they never started, so never spent)."""
    items = []
    for rid in state.order:
        r = state.reservations[rid]
        if r.role is Role.PHASE_A and r.stage in (Stage.STARTED, Stage.FINISHED):
            cost = None if r.cost_usd is None else Decimal(r.cost_usd)
            items.append((rid, r.accounting, cost))
    return _ledger(AdmissionRole.PHASE_A, items)


def qualification_ledger(entries: object) -> Ledger:
    """The qualification ledger from its retained accounting entries (M14B-3's qualification
    manifest), separate from Phase A's. Malformed or duplicate entries are ledger problems."""
    if type(entries) not in (list, tuple):
        return Ledger(
            AdmissionRole.QUALIFICATION,
            QUALIFICATION_CAP_USD,
            Decimal("0"),
            (Reason.LEDGER_MALFORMED,),  # the entries must be a list
        )
    items, problems, seen = [], [], set()
    for i, raw in enumerate(entries):
        try:
            entry = parse_accounting_entry(raw, f"qualification entry {i}")
        except EvidenceError:  # its text may quote the entry: never retained
            problems.append(Reason.LEDGER_ENTRY_INVALID)
            continue
        if entry.attempt_id in seen:  # accounted twice
            problems.append(Reason.LEDGER_ENTRY_DUPLICATE)
            continue
        seen.add(entry.attempt_id)
        items.append((entry.attempt_id, entry.accounting, entry.cost_usd))
    ledger = _ledger(AdmissionRole.QUALIFICATION, items)
    return Ledger(ledger.role, ledger.cap, ledger.spent, (*problems, *ledger.problems))


def qualification_entry_ids(entries: object) -> frozenset[str]:
    if type(entries) not in (list, tuple):
        return frozenset()
    return frozenset(
        e["attempt_id"] for e in entries if type(e) is dict and type(e.get("attempt_id")) is str
    )


# --- the checks ------------------------------------------------------------------------------


def _differences(check: Check, observed: dict, frozen: dict, reasons, fail) -> None:
    """Fail `check` for every frozen key whose observed value differs or is missing (the item is
    the frozen key), and once for observed keys the freeze lacks (which are supplied, so never
    named). `reasons` is (differ, missing, extra)."""
    differ, missing, extra = reasons
    for key in sorted(set(frozen) & set(observed)):
        if observed[key] != frozen[key]:
            fail(check, differ, item=key)
    for key in sorted(set(frozen) - set(observed)):
        fail(check, missing, item=key)
    if set(observed) - set(frozen):
        fail(check, extra)


_SURFACE = (
    Reason.SURFACE_HASH_MISMATCH,
    Reason.SURFACE_EVIDENCE_MISSING,
    Reason.SURFACE_PATH_NOT_FROZEN,
)
_IMAGES = (Reason.IMAGE_DIGEST_MISMATCH, Reason.IMAGE_EVIDENCE_MISSING, Reason.IMAGE_NOT_IN_FREEZE)
_PLATFORM = (
    Reason.PLATFORM_VERSION_MISMATCH,
    Reason.PLATFORM_VERSION_MISMATCH,
    Reason.PLATFORM_VERSION_MISMATCH,
)


@dataclass(frozen=True)
class _Request:
    role: AdmissionRole
    subject: str
    anchors: tuple[str, ...]
    campaign_dir: Path
    evidence: object
    capacity_proofs: object
    ledger: Ledger | None
    unit: tuple
    opened: dict | None  # campaign_opened (campaign roles)
    credential_rule: CredentialRule
    now: datetime


def _freeze_check(req: _Request, fail) -> tuple[Freeze | None, str | None]:
    anchors = sorted(set(req.anchors))
    observed = None
    try:
        read = read_freeze(req.campaign_dir)
    except FreezeUnavailable:  # its text may name a host path: never retained
        fail(Check.FREEZE, Reason.FREEZE_UNAVAILABLE)
        return None, None
    observed = read.sha256
    if len(anchors) != 1:
        fail(Check.FREEZE, Reason.FREEZE_ANCHORS_DISAGREE)
        return None, observed
    if observed != anchors[0]:  # the observed hash is of the bytes found, never retained
        fail(Check.FREEZE, Reason.FREEZE_HASH_MISMATCH, expected=anchors[0])
        return None, observed
    try:
        return parse_freeze(read.raw), observed
    except FreezeError:
        fail(Check.FREEZE, Reason.FREEZE_INVALID)
        return None, observed


def _section(sections, name, parser, check, fail):
    try:
        return parser(sections[name])
    except EvidenceError:  # its text may quote the supplied value: never retained
        fail(check, Reason.INVALID_EVIDENCE)
        return None


def _freeze_checks(req: _Request, freeze: Freeze, sections, fail) -> None:
    source = _section(sections, "source", parse_source, Check.SOURCE, fail)
    if source is not None:
        if source.commit != freeze.campaign_commit:
            fail(Check.SOURCE, Reason.SOURCE_COMMIT_MISMATCH, expected=freeze.campaign_commit)
        if source.tree_clean is not True:
            fail(Check.SOURCE, Reason.TREE_NOT_CLEAN)
    surface = _section(sections, "surface", parse_surface, Check.SURFACE, fail)
    if surface is not None:
        _differences(Check.SURFACE, surface, dict(freeze.surface), _SURFACE, fail)
    _schedule_unit(req, freeze, fail)
    lock = _section(
        sections, "image_lock", lambda v: parse_images(v, "image_lock"), Check.IMAGE_LOCK, fail
    )
    if lock is not None:
        _differences(Check.IMAGE_LOCK, lock, dict(freeze.images), _IMAGES, fail)
    images = _section(sections, "images", lambda v: parse_images(v, "images"), Check.IMAGES, fail)
    if images is not None:
        _differences(Check.IMAGES, images, dict(freeze.images), _IMAGES, fail)
    platform = _section(sections, "platform", parse_platform, Check.PLATFORM, fail)
    if platform is not None:
        _differences(Check.PLATFORM, platform, dict(freeze.platform), _PLATFORM, fail)
    config = _section(sections, "config", parse_config, Check.CONFIG, fail)
    if config is not None:
        frozen = {p: freeze.surface.get(p) for p in config}
        for path in sorted(p for p in config if config[p] != frozen[p]):
            fail(Check.CONFIG, Reason.CONFIG_HASH_MISMATCH, item=path)  # a frozen config path
    if req.role in PROVIDER_BACKED:
        if sections["provider"] is None:
            fail(Check.PROVIDER_IDENTITY, Reason.PROVIDER_IDENTITY_MISSING)
        else:
            provider = _section(sections, "provider", parse_provider, Check.PROVIDER_IDENTITY, fail)
            if provider is not None and provider != dict(freeze.provider):
                fail(Check.PROVIDER_IDENTITY, Reason.PROVIDER_IDENTITY_MISMATCH)


def _schedule_unit(req: _Request, freeze: Freeze, fail) -> None:
    for role, key in (
        (Role.PHASE_A, "phase_a_schedule_sha256"),
        (Role.DO_NOTHING, "do_nothing_schedule_sha256"),
    ):
        if getattr(freeze, key) != schedule_sha256(role):
            fail(Check.SCHEDULE_UNIT, Reason.SCHEDULE_HASH_MISMATCH, item=key)
        if req.opened is not None and req.opened[key] != getattr(freeze, key):
            fail(Check.SCHEDULE_UNIT, Reason.OPENING_SCHEDULE_MISMATCH, item=key)
    if req.opened is not None:
        if req.opened["campaign_commit"] != freeze.campaign_commit:
            fail(Check.SCHEDULE_UNIT, Reason.OPENING_COMMIT_MISMATCH)
        if req.opened["model_id"] != freeze.model_id:
            fail(Check.SCHEDULE_UNIT, Reason.OPENING_MODEL_MISMATCH)
    if req.role is AdmissionRole.QUALIFICATION:
        if req.unit != QUALIFICATION_UNIT:  # the supplied unit is never named
            fail(Check.SCHEDULE_UNIT, Reason.UNIT_NOT_SCHEDULED)
        return
    role = Role.PHASE_A if req.role is AdmissionRole.PHASE_A else Role.DO_NOTHING
    position, unit = req.unit  # the manifest's own reservation
    frozen = {p.position: p.unit for p in positions(role)}
    if frozen.get(position) != unit:
        fail(Check.SCHEDULE_UNIT, Reason.UNIT_NOT_SCHEDULED, item=f"{role.value}:{position}")


def _credentials(req: _Request, sections, fail) -> None:
    creds = _section(
        sections,
        "cluster_credentials",
        parse_cluster_credentials,
        Check.CLUSTER_CREDENTIALS,
        fail,
    )
    if creds is None:
        return
    for name in CLUSTER_CREDENTIALS:
        c = creds[name]
        if req.now < c.issued_at:
            fail(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_NOT_YET_ISSUED, item=name)
        elif req.now >= c.expires_at:
            fail(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED, item=name)
        elif (
            req.credential_rule is CredentialRule.FIRST_PHASE_A
            and c.expires_at - req.now < FIRST_PHASE_A_CREDENTIAL_MINIMUM
        ):  # the time left derives from a supplied timestamp: never retained
            fail(
                Check.CLUSTER_CREDENTIALS,
                Reason.CREDENTIAL_UNDER_24_HOURS,
                item=name,
                expected="24h",
            )


def _capacity(req: _Request, freeze: Freeze | None, fail) -> None:
    proofs = req.capacity_proofs
    if type(proofs) is not tuple or any(type(p) is not bytes for p in proofs):
        raise AdmissionError("capacity_proofs must be a tuple of retained proof bytes")
    if not proofs:
        fail(Check.PROVIDER_CAPACITY, Reason.CAPACITY_PROOF_MISSING)
        return
    if len(proofs) > 1:  # one proof only
        duplicate = len(set(proofs)) == 1
        fail(
            Check.PROVIDER_CAPACITY,
            Reason.CAPACITY_PROOF_DUPLICATE if duplicate else Reason.CAPACITY_PROOF_CONFLICTING,
        )
        return
    try:
        proof = parse_capacity_proof(proofs[0])
    except EvidenceError:  # its text may quote the proof: never retained
        fail(Check.PROVIDER_CAPACITY, Reason.CAPACITY_PROOF_INVALID)
        return
    if not capacity_sufficient(proof.capacity_usd):  # the proven amount is never retained
        fail(Check.PROVIDER_CAPACITY, Reason.CAPACITY_INSUFFICIENT, expected="60.00")
    if proof.established_at > req.now:
        fail(Check.PROVIDER_CAPACITY, Reason.CAPACITY_PROOF_FUTURE_DATED)
    if freeze is not None and dict(proof.provider) != dict(freeze.provider):
        fail(Check.PROVIDER_CAPACITY, Reason.CAPACITY_PROOF_OTHER_IDENTITY)


def _evaluate(req: _Request) -> AdmissionDecision:
    failures: list[Failure] = []

    def fail(check: Check, reason: Reason, *, item=None, expected=None) -> None:
        failures.append(Failure(check, reason, item, expected))

    freeze, observed = _freeze_check(req, fail)
    try:
        sections = parse_evidence_document(req.evidence)
    except EvidenceError:  # its text may quote the supplied envelope: never retained
        fail(Check.EVIDENCE, Reason.INVALID_EVIDENCE_FORMAT)
        sections = None
    if sections is not None:
        if freeze is not None:
            _freeze_checks(req, freeze, sections, fail)
        _credentials(req, sections, fail)
    if req.role in PROVIDER_BACKED:
        _capacity(req, freeze, fail)
        ledger = req.ledger
        for problem in ledger.problems:
            fail(Check.LEDGER, problem)
        if not ledger.problems and not admits_reservation(ledger.spent, ledger.cap):
            # spend + $0.25 exceeds the frozen cap; the spend is never retained
            fail(Check.BUDGET, Reason.BUDGET_EXCEEDED, expected=f"{ledger.cap}")
    else:
        ledger = None
    failures.sort(key=lambda f: (CHECK_ORDER.index(f.check), f.render()))
    return AdmissionDecision(
        role=req.role,
        subject=req.subject,
        anchor=req.anchors[0] if len(set(req.anchors)) == 1 else None,
        observed_freeze_sha256=observed,
        credential_rule=req.credential_rule,
        ledger=ledger,
        failures=tuple(failures),
    )


# --- campaign admission (Phase A, do-nothing) ------------------------------------------------


def _aware(now: object) -> datetime:
    try:
        return require_aware(now)
    except EvidenceError as exc:
        raise AdmissionError(str(exc)) from None


def evaluate_campaign_admission(
    state: CampaignState,
    reservation_id: str,
    *,
    campaign_dir: Path,
    evidence: object,
    capacity_proofs: tuple[bytes, ...],
    now: datetime,
) -> AdmissionDecision:
    """Decide the admission of the pending reservation `reservation_id` of a final-campaign
    manifest. Raises AdmissionError, deciding nothing, unless the state is eligible: anchored,
    open, not terminated, no STOP required or unresolved, no rebuild obligation, and that
    reservation pending in stage `reserved` (never an earlier acceptance)."""
    now = _aware(now)
    if not isinstance(state, CampaignState):
        raise AdmissionError("state must be a reconstructed CampaignState")
    if not state.anchored:
        raise AdmissionError("not a final-campaign manifest: campaign_opened has no freeze anchor")
    if state.closed is not None or state.terminated_by is not None:
        raise AdmissionError("the campaign is closed or terminated: nothing is admitted")
    if state.stopped():
        raise AdmissionError("a STOP is required or unresolved: nothing is admitted")
    if state.obligation is not None:
        raise AdmissionError("a rebuild obligation is outstanding: nothing is admitted")
    pending = state.pending()
    if pending is None or pending.reservation_id != reservation_id:
        raise AdmissionError(f"{reservation_id!r} is not the pending reservation")
    if pending.stage is not Stage.RESERVED:
        raise AdmissionError(
            f"reservation {reservation_id} is {pending.stage.value}; only a fresh reservation is"
            " admitted, never an earlier acceptance"
        )
    role = AdmissionRole.PHASE_A if pending.role is Role.PHASE_A else AdmissionRole.DO_NOTHING
    rule = (
        CredentialRule.FIRST_PHASE_A
        if role is AdmissionRole.PHASE_A and not state.phase_a_attempt_started
        else CredentialRule.VALID_UNEXPIRED
    )
    return _evaluate(
        _Request(
            role=role,
            subject=reservation_id,
            anchors=(state.freeze_sha256,),
            campaign_dir=Path(campaign_dir),
            evidence=evidence,
            capacity_proofs=capacity_proofs,
            ledger=phase_a_ledger(state) if role is AdmissionRole.PHASE_A else None,
            unit=(pending.position, pending.unit),
            opened=state.opened,  # the reservation's commit and model equal it (state.py)
            credential_rule=rule,
            now=now,
        )
    )


def _at(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _stop_detail(events: list, req, decision: AdmissionDecision | None) -> str:
    """The retained detail of a required STOP, under the retained-detail rule: the refusal's own
    `detail()` for an admission refusal, a fixed code for a cost overrun, and otherwise only
    the STOP's reasons and its trigger's kind and seq (all from the manifest)."""
    trigger = events[req.trigger_seq]
    kind = EventKind(trigger["kind"])
    if kind is EventKind.ADMISSION_REFUSED:
        if (
            decision is None
            or decision.accepted
            or decision.refusal_code.value != trigger["check"]
            or decision.subject != trigger["reservation_id"]
        ):
            raise AdmissionError("an admission refusal's STOP is recorded with its own decision")
        return decision.detail()
    if decision is not None:
        raise AdmissionError("only an admission refusal's STOP carries an admission decision")
    reasons = ",".join(r.value for r in req.reasons)
    text = f"required STOP ({reasons}) at {kind.value} {req.trigger_seq}"
    if kind is EventKind.ATTEMPT_ACCOUNTED:
        text += f": {Reason.COST_OVERRUN.value} expected<={RESERVATION_USD}"
    return _bounded(text)


def _required_stop_event(
    raw: bytes,
    *,
    at: str,
    qualification_run_ids: frozenset,
    decision: AdmissionDecision | None,
) -> dict:
    """The `campaign_stopped` event the log `raw` currently requires (the earliest required
    STOP: its reasons, trigger and unit exactly), with its detail built here under the
    retained-detail rule, never taken from a caller. Builds; publishes nothing."""
    state = load(raw, qualification_run_ids=qualification_run_ids)
    req = state.required_stop
    if req is None:
        raise AdmissionError("no STOP is required")
    events = list(parse_manifest(raw))
    detail = _stop_detail(events, req, decision)
    return make_event(
        EventKind.CAMPAIGN_STOPPED,
        len(events),
        at,
        reasons=[r.value for r in req.reasons],
        trigger_seq=req.trigger_seq,
        role=None if req.unit is None else req.unit[0].value,
        position=None if req.unit is None else req.unit[1],
        detail=detail,
    )


def record_required_stop(
    manifest_path: Path,
    old: bytes,
    *,
    at: str,
    qualification_run_ids: frozenset,
    decision: AdmissionDecision | None = None,
) -> bytes:
    """Append the `campaign_stopped` event the manifest currently requires (the earliest
    required STOP: its reasons, trigger and unit exactly). Returns the new bytes. Its detail is
    built here under the retained-detail rule, never taken from a caller: an admission
    refusal's STOP needs that refusal's `decision`, and any other STOP takes none."""
    event = _required_stop_event(
        old, at=at, qualification_run_ids=qualification_run_ids, decision=decision
    )
    return append(Path(manifest_path), old, event, qualification_run_ids=qualification_run_ids)


@dataclass(frozen=True)
class Admission:
    decision: AdmissionDecision
    raw: bytes  # the manifest's bytes after recording


def admit(
    manifest_path: Path,
    old: bytes,
    reservation_id: str,
    *,
    campaign_dir: Path,
    evidence: object,
    capacity_proofs: tuple[bytes, ...],
    now: datetime,
    qualification_run_ids: frozenset,
) -> Admission:
    """Evaluate and record the admission of the pending reservation. A refusal is recorded with
    its M14B-2 code, and the STOP it requires (condition 5 and/or 6) follows it in the same
    atomic whole-manifest publication (A19.5): two ordered events, both durable or neither."""
    state = load(old, qualification_run_ids=qualification_run_ids)
    decision = evaluate_campaign_admission(
        state,
        reservation_id,
        campaign_dir=campaign_dir,
        evidence=evidence,
        capacity_proofs=capacity_proofs,
        now=now,
    )
    at = _at(_aware(now))
    seq = len(parse_manifest(old))
    if decision.accepted:
        event = make_event(EventKind.ADMISSION_ACCEPTED, seq, at, reservation_id=reservation_id)
        raw = append(Path(manifest_path), old, event, qualification_run_ids=qualification_run_ids)
        return Admission(decision, raw)
    refusal = make_event(
        EventKind.ADMISSION_REFUSED,
        seq,
        at,
        reservation_id=reservation_id,
        check=decision.refusal_code.value,
    )
    # The refusal-extended log exists only in memory: its required STOP is derived from it by
    # the same builder record_required_stop uses, then both are published at once (A19.5).
    staged = old + serialize_event(refusal)
    stop = _required_stop_event(
        staged, at=at, qualification_run_ids=qualification_run_ids, decision=decision
    )
    raw = staged + serialize_event(stop)
    publish(
        Path(manifest_path),
        old,
        raw,
        lambda new: load(new, qualification_run_ids=qualification_run_ids),
    )
    return Admission(decision, raw)


# --- qualification admission (decided here; recorded by M14B-3) ------------------------------


def evaluate_qualification_admission(
    *,
    attempt_id: str,
    unit: tuple,
    qualification_anchor: str,
    campaign_dir: Path,
    evidence: object,
    capacity_proofs: tuple[bytes, ...],
    ledger_entries: object,
    now: datetime,
    campaign_state: CampaignState | None = None,
) -> AdmissionDecision:
    """Decide one qualification admission. `qualification_anchor` is the `freeze_sha256` the
    qualification manifest retains in its opening event (A18.2); where a final-campaign manifest
    exists too, its anchor must agree. Credentials need only be valid and unexpired; the ledger
    is the qualification's own ($1.00). Records nothing and counts no attempt (A18.5)."""
    now = _aware(now)
    if type(attempt_id) is not str or _UUID.fullmatch(attempt_id) is None:
        raise AdmissionError(f"{attempt_id!r} is not a qualification attempt id")
    if type(qualification_anchor) is not str or HEX64.fullmatch(qualification_anchor) is None:
        raise AdmissionError("the qualification manifest's freeze anchor is malformed")
    anchors = [qualification_anchor]
    entry_ids = qualification_entry_ids(ledger_entries)
    if attempt_id in entry_ids:
        raise AdmissionError(f"qualification attempt {attempt_id} is already accounted")
    if campaign_state is not None:
        if not isinstance(campaign_state, CampaignState) or not campaign_state.anchored:
            raise AdmissionError("the campaign manifest is not a final-campaign manifest")
        anchors.append(campaign_state.freeze_sha256)
        campaign_ids = set(campaign_state.reservations) | campaign_state.run_ids
        crossed = sorted(({attempt_id} | entry_ids) & campaign_ids)
        if crossed:
            raise AdmissionError(f"identifiers {crossed} are campaign reservations or runs")
    return _evaluate(
        _Request(
            role=AdmissionRole.QUALIFICATION,
            subject=attempt_id,
            anchors=tuple(anchors),
            campaign_dir=Path(campaign_dir),
            evidence=evidence,
            capacity_proofs=capacity_proofs,
            ledger=qualification_ledger(ledger_entries),
            unit=tuple(unit) if type(unit) in (tuple, list) else (unit,),
            opened=None,
            credential_rule=CredentialRule.VALID_UNEXPIRED,
            now=now,
        )
    )
