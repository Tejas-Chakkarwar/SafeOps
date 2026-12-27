"""Campaign opening and the coherent checkout observation (decision 0047 §9, §19, A18.2, A19.1;
owner ruling for M14B-3a Repair 1; the B3a focused review's N-R3). M14B-3b-1.

**One observation (N-R3).** `CheckoutObservation` is HEAD and the clean-tree state, captured once
(execution/checkout.py's `observe_checkout`: one `git rev-parse HEAD` and one read of the shared
clean-tree argv `source_tree.STATUS_ARGV`, issue #11's one semantics). Every layer that
needs them is fed from that one object: the qualification-side provenance surface
(`family_surface`, for B3a's `provenance_gate`/`precheck`) and M14B-2's admission evidence
(`source_section`, the evidence document's `source`). Sampled once, they cannot diverge, so
B3a's defensive "two observations of one fact disagree" refusal (qualification.admit) can never
be reached through this wiring; that defensive check itself is untouched.

**Opening, in the frozen order (A19.1: successful qualification, then the pinned exact clean
checkout, then campaign opening, then the first Phase-A unit).**
1. The freeze is read once (M14B-2's `opening_fields`: `read_freeze`, then `parse_freeze` of those
   same bytes); `freeze_sha256` is the SHA-256 computed from exactly the bytes validated. No
   caller supplies a hash, a commit or a run id; there is no parameter for any of them.
2. Qualification authority is `require_qualification_success` (B3a) under that anchor, and
   nothing else: a retained, closed successful qualification whose every started attempt is
   RECONCILED, with no UNRESOLVED accounting, no required or unresolved qualification STOP, no
   termination, the $1.00 cap not exhausted (spend >= $1.00 is exhausted, as reviewed), and its
   reconciliation evidence consistent (owner ruling for Repair 1). Its refusal refuses opening.
3. The pinned exact clean checkout, from the one observation: the observation's `source_section`
   must be valid M14B-2 source evidence, and B3a's `provenance_gate` must pass for it against the
   freeze's own campaign commit (HEAD readable and equal to it, a clean tree).
4. Exactly one `campaign_opened`, whose fields are `opening_fields`' (the freeze's commit, model
   and schedule hashes, the cluster instance, and the anchor), appended through B1's `append`.
Opening ends there: no reservation, no attempt, no rebuild, no review, no close.

**Frozen requirements only.** The image lock, cluster credentials, provider capacity and
topology are §9's per-admission checks (§16, A8, A18.1, A18.3), enforced by M14B-2 at every
admission from the first Phase-A unit on (with A8's 24-hour minimum there); the frozen methodology
does not make them opening requirements, and opening adds none.

**Idempotency (B1).** A manifest that already exists is never extended by an opening: if its
`campaign_opened` carries exactly the fields this opening would retain (the anchor included), the
existing state is returned unchanged; any difference fails closed. A later change of the
qualification never rewrites the retained opening.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from safeops.experiment.campaign.evidence import EvidenceError, parse_source
from safeops.experiment.campaign.freeze import FreezeError, opening_fields
from safeops.experiment.campaign.manifest import (
    FREEZE_ANCHOR_FIELD,
    EventKind,
    ManifestError,
    make_event,
)
from safeops.experiment.campaign.oplock import campaign_function
from safeops.experiment.campaign.qualification import (
    FamilySurface,
    QualificationError,
    QualificationRefused,
    provenance_gate,
    require_qualification_success,
)
from safeops.experiment.campaign.state import CampaignState, append, load


class OpeningRefused(Exception):
    """The campaign is not opened now. Nothing was written."""


@dataclass(frozen=True)
class CheckoutObservation:
    """HEAD and the clean-tree state of the checkout, observed once."""

    head_commit: object  # 40 hex, or None if unreadable
    tree_clean: object  # True only when the shared clean-tree read (STATUS_ARGV) printed nothing

    def family_surface(self, *, evaluated_commit: object, families: tuple) -> FamilySurface:
        """The qualification-side surface (B3a), fed from this one observation."""
        return FamilySurface(
            head_commit=self.head_commit,
            tree_clean=self.tree_clean,
            evaluated_commit=evaluated_commit,
            families=families,
        )

    def source_section(self) -> dict:
        """M14B-2's admission-evidence `source` section, fed from this one observation."""
        return {"commit": self.head_commit, "tree_clean": self.tree_clean}


@dataclass(frozen=True)
class Opened:
    raw: bytes
    state: CampaignState
    created: bool  # False: an identical earlier opening, returned unchanged
    trusted_run_ids: frozenset[str]  # the qualification's, from its retained manifest


@campaign_function  # B3b-2a N-8: under the exclusive campaign operation lock
def open_campaign(
    *,
    manifest_path: Path,
    campaign_dir: Path,
    qualification_root: Path,
    observation: CheckoutObservation,
    cluster_instance: str,
    at: str,
) -> Opened:
    """Open the final campaign in the frozen order (see the module docstring). Raises
    OpeningRefused, writing nothing, unless every frozen opening requirement holds."""
    manifest_path = Path(manifest_path)
    try:
        fields = opening_fields(Path(campaign_dir), cluster_instance=cluster_instance)
    except FreezeError:
        raise OpeningRefused("the freeze is unreadable or invalid") from None
    anchor = fields[FREEZE_ANCHOR_FIELD]
    try:
        trusted = require_qualification_success(Path(qualification_root), anchor)
    except (QualificationRefused, QualificationError) as exc:
        raise OpeningRefused(f"no qualification authority: {exc}") from None
    if not isinstance(observation, CheckoutObservation):
        raise OpeningRefused("no checkout observation")
    try:
        parse_source(observation.source_section())
    except EvidenceError:
        raise OpeningRefused("the checkout observation is not valid source evidence") from None
    problems = provenance_gate(
        observation.family_surface(evaluated_commit=None, families=()),
        frozen_commit=fields["campaign_commit"],
    )
    if problems:
        raise OpeningRefused("not the pinned exact clean checkout: " + ", ".join(problems))
    try:
        event = make_event(EventKind.CAMPAIGN_OPENED, 0, at, **fields)
    except ManifestError:
        raise OpeningRefused("the opening event is malformed") from None
    if manifest_path.exists() or manifest_path.is_symlink():
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise OpeningRefused("the campaign manifest path is not a regular file")
        raw = manifest_path.read_bytes()
        try:
            existing = load(raw, qualification_run_ids=trusted)
        except ManifestError:
            raise OpeningRefused("an existing campaign manifest does not load") from None
        opened = existing.opened
        if FREEZE_ANCHOR_FIELD in opened and {k: opened.get(k) for k in fields} == fields:
            return Opened(raw, existing, False, trusted)  # identical: nothing written (B1)
        raise OpeningRefused("a different campaign is already opened here")
    raw = append(manifest_path, None, event, qualification_run_ids=trusted)
    return Opened(raw, load(raw, qualification_run_ids=trusted), True, trusted)
