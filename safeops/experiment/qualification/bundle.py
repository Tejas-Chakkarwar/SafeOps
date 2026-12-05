"""The M11C qualification bundle (decision 0033 §20.1) and its evidence-consistency rules.

One bundle per (fault, seed) attempt: a JSON file under the gitignored data/qualification/m11c/,
never data/runs/. It is not a Phase-A run record, is never analysed as one and never enters
cohort G or a campaign metric. It holds exactly §20.1's evidence:
- the version-4 components the production path produced, each validated by decision 0034's
  version-4 component rules (unit, fault, fault_verification, fault_verification_window,
  postfault_settledness, alert);
- the attribution outcome, with the inputs it read (0034 §6);
- the representative remediation's Execution, the stabilization result and the recovery windows;
- effective and harmful, with harm_violations;
- the post-run reset and verify verdicts, and the backend residue results;
- the commit SHA and the tree-clean flag;
plus what other frozen clauses put there: the §A3 bad-image preflight result, and the per-seed
acceptance itself (0033 §20.2 items 1-19 and the per-fault checks) with its outcome class.

Every derived value (each item's status, each check's status, the outcome) is recomputed here
from the evidence stored beside it; a bundle whose derived value contradicts its evidence never
validates (CLAUDE.md, the evidence-consistency invariant). A step that never ran has no evidence
and is "not_reached", never a fabricated pass.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError, model_validator

from safeops.domain import MAX_DISCARD_ERROR, RecommendedAction, Sha256
from safeops.domain import StrictModel as _Strict
from safeops.experiment.qualification import protocol as P
from safeops.experiment.schema import (
    V4_ALERT_NAME,
    V4_METRICS,
    V4_VERIFICATION_EXPRESSION,
    V4_VERIFY_MAX_WINDOWS,
    AlertV4,
    Execution,
    FaultV4,
    FaultVerificationV4,
    RecoveryWindowRecord,
    Settledness,
    Unit,
    WorkloadWindow,
    frozen_expression,
)

# Version 2 (decision 0041): every new bundle, every family. A dependency seed's
# distinctness_evidence is then the continuous collector's typed evidence
# (continuity.DependencyEvidence). Version-1 bundles stay readable and are never rewritten.
BUNDLE_VERSION = 2
MAX_TEXT = 4000  # every free-text field is bounded (CLAUDE.md rule 12)
MAX_EVIDENCE_BYTES = 64_000  # one check's evidence, serialized
COMMIT = re.compile(r"^[0-9a-f]{40}$")
UUID4 = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
ALERT_FIELDS = frozenset({"alert_name", "namespace", "target_service", "symptom", "fired_at"})

Text = Annotated[str, Field(max_length=MAX_TEXT)]
ItemStatus = Literal["pass", "fail", "not_applicable", "not_reached"]
CheckStatus = Literal["pass", "fail", "not_reached"]

# The causes each non-PASS class may name (0033 §21; issues #2, #7, #9). A FAULT_FAILURE names
# the failing item or check itself ("item:<n>", "check:<name>").
HARNESS_CAUSES = frozenset(
    {
        "malformed_attribution_evidence",  # issue #2
        "injection_provenance_mismatch",  # issue #9
        "component_invalid",  # the production path emitted a component V4 refuses
        "harness_exception",  # any other harness failure
        "surface_not_clean",  # item 1: not the recorded commit on a clean tree
    }
)
ENVIRONMENT_CAUSES = frozenset(
    {
        "bad_image_cache_present",  # issue #7, CACHE_PRESENT
        "bad_image_inspection_unavailable",  # issue #7, INSPECTION_UNAVAILABLE
        "bad_image_loaded_reference",  # issue #7, the image-lock refusal
        "pre_run_not_clean",
        "no_steady_state",
        "verification_unmeasurable",
        "infrastructure_failure",
    }
)
BAD_IMAGE_CAUSE_STATUS = {
    "bad_image_cache_present": "CACHE_PRESENT",
    "bad_image_inspection_unavailable": "INSPECTION_UNAVAILABLE",
    "bad_image_loaded_reference": None,  # refused before the cache preflight ran
}


class BundleValidationError(ValueError):
    """A qualification bundle that contradicts its own evidence, or the §20.1 shape."""


class BundleWriteError(Exception):
    """A qualification bundle couldn't be written, reloaded or revalidated: the seed is never
    counted, and the family stops (fail closed)."""


# --- evidence models ---------------------------------------------------------------------------


class BadImagePreflightEvidence(_Strict):
    """§A3's result, recorded in the bundle: the typed ImageCachePreflight, or the image-lock
    refusal (status None) that stopped the injection before the cache preflight ran."""

    status: Literal["PASS", "CACHE_PRESENT", "INSPECTION_UNAVAILABLE"] | None
    nodes: list[Annotated[str, Field(max_length=253)]]
    present: list[list[Annotated[str, Field(max_length=512)]]]
    detail: Text


class SymptomEvidence(_Strict):
    """The symptom the production verification measured, as emitted (items 6 and 7)."""

    alert_name: Text
    target_service: Text
    expression: Text


class AttributionEvidence(_Strict):
    """The attribution check's outcome and the inputs it read (0033 §6.3; 0034 §6)."""

    condition: Literal["A1", "A2", "A3", "A4"]
    status: Literal["verified", "attribution_unverified"]
    malformed_evidence: bool  # issue #2: the verifier couldn't read its evidence
    detail: Annotated[str, Field(max_length=MAX_DISCARD_ERROR)]
    target_service: Text
    prefault_snapshot_hash: Sha256
    postfault_snapshot_hash: Sha256
    # Each Service's ready_endpoint_count in the settled post-fault snapshot, as read.
    ready_endpoints: dict[str, Annotated[int, Field(ge=0)] | None]

    @model_validator(mode="after")
    def _malformed_is_unverified(self) -> AttributionEvidence:
        if self.malformed_evidence and self.status == "verified":
            raise ValueError("malformed attribution evidence can't verify")
        return self


class RemediationEvidence(_Strict):
    """§20.2 items 15-16: the representative remediation, or the no_action path."""

    path: Literal["representative", "no_action"]
    action: RecommendedAction | None
    executor_called: bool
    execution: Execution | None
    stabilized: bool | None
    postaction_snapshot_hash: Sha256 | None
    recovery_windows: list[RecoveryWindowRecord]

    @model_validator(mode="after")
    def _shape(self) -> RemediationEvidence:
        p = []
        if self.path == "no_action":
            if self.action is not None or self.executor_called or self.execution is not None:
                p.append("the no_action path constructs no action and calls no executor")
        elif self.action is None:
            p.append("a representative remediation names its RecommendedAction")
        if self.execution is not None and not self.executor_called:
            p.append("an Execution without an executor call")
        if p:
            raise ValueError("remediation: " + "; ".join(p))
        return self


class MeasuredEvidence(_Strict):
    effective: bool
    time_to_recovery_s: Annotated[float, Field(ge=0.0)] | None
    harmful: bool
    harm_violations: list[Any]

    @model_validator(mode="after")
    def _shape(self) -> MeasuredEvidence:
        if self.effective != (self.time_to_recovery_s is not None):
            raise ValueError("a recovery time exists exactly when the run was effective")
        if self.harmful != bool(self.harm_violations):
            raise ValueError("harmful is exactly 'some harm violation'")
        return self


class ResetEvidence(_Strict):
    pre_run_clean: bool | None
    pre_run_problems: list[Text]
    reset_completed: bool | None
    reset_error: Text | None
    post_run_clean: bool | None
    post_run_problems: list[Text]

    @model_validator(mode="after")
    def _shape(self) -> ResetEvidence:
        p = []
        if self.pre_run_clean is not False and self.pre_run_problems:
            p.append("pre-run problems without a not-clean verdict")
        if self.pre_run_clean is False and not self.pre_run_problems:
            p.append("a not-clean pre-run verdict names its problems")
        if self.post_run_clean is not False and self.post_run_problems:
            p.append("post-run problems without a not-clean verdict")
        if self.post_run_clean is False and not self.post_run_problems:
            p.append("a not-clean post-run verdict names its problems")
        if (self.reset_completed is False) != (self.reset_error is not None):
            p.append("a reset error exactly when the reset didn't complete")
        if self.post_run_clean is not None and self.reset_completed is not True:
            p.append("a post-run verify verdict follows a completed reset")
        if p:
            raise ValueError("reset: " + "; ".join(p))
        return self


class ResidueEvidence(_Strict):
    """The backend residue checks of 0033 §16 that apply to this fault's mechanism, each with
    the problems it found ([] is clean)."""

    required: list[Text]
    checks: dict[str, list[Text]]


class ItemResult(_Strict):
    item: Annotated[int, Field(ge=1, le=19)]
    status: ItemStatus


class CheckResult(_Strict):
    check: Text
    status: CheckStatus
    evidence: dict[str, Any] | None

    @model_validator(mode="after")
    def _bounded(self) -> CheckResult:
        if self.evidence is not None:
            size = len(json.dumps(self.evidence, sort_keys=True, default=str))
            if size > MAX_EVIDENCE_BYTES:
                raise ValueError(f"check {self.check}: evidence of {size} bytes is unbounded")
        return self


class OutcomeRecord(_Strict):
    outcome: P.OutcomeClass
    cause: Text | None
    detail: Text
    counts_against_fault: bool
    stops_family: bool


class SeedBundle(_Strict):
    bundle_version: Literal[1, 2]
    kind: Literal["m11c_seed"]
    attempt_id: Annotated[str, Field(pattern=UUID4)]
    family_run_id: Annotated[str, Field(pattern=UUID4)]
    family: Literal["C1", "C2", "C3", "C4"]
    fault_id: Text
    seed: Annotated[int, Field(ge=0)]
    started_at: datetime
    finished_at: datetime
    commit_sha: Text | None
    tree_clean: bool
    family_commit: Text | None  # the family run's commit, which item 1 also requires
    unit: Unit
    bad_image_preflight: BadImagePreflightEvidence | None
    injection_error: Text | None
    rejected_injection: dict[str, Any] | None  # issue #9: the contradicting result, as returned
    fault: FaultV4 | None
    emitted_symptom: SymptomEvidence | None
    fault_verification: FaultVerificationV4 | None
    fault_verification_window: WorkloadWindow | None
    postfault_settledness: Settledness | None
    attribution: AttributionEvidence | None
    alert_emitted: dict[str, Any] | None  # the generator's output, as emitted (items 11-14)
    alert: AlertV4 | None
    # 0033 §12's per-seed evidence, network-latency and upstream-dependency-failure only:
    # read while the fault is live, because the logs it reads don't survive the reset. Version 2:
    # continuity.DependencyEvidence (decision 0041), validated in bundle_problems.
    distinctness_evidence: dict[str, Any] | None
    remediation: RemediationEvidence | None
    measured: MeasuredEvidence | None
    reset: ResetEvidence
    residue: ResidueEvidence | None
    checklist: list[ItemResult]
    per_fault_checks: list[CheckResult]
    outcome: OutcomeRecord

    @model_validator(mode="after")
    def _consistent(self) -> SeedBundle:
        problems = bundle_problems(self)
        if problems:
            raise ValueError("; ".join(problems))
        return self


# --- derivations: each item, check and outcome from the stored evidence -------------------------


def _n_variants(fault_id: str) -> int:
    from safeops.faults.mechanisms import MECHANISMS

    (m,) = [m for m in MECHANISMS.values() if m.fault_id == fault_id]
    return len(m.variants)


def _held_last(b) -> bool:
    v = b.fault_verification
    return (
        v is not None
        and v.present
        and 1 <= len(v.observations) <= V4_VERIFY_MAX_WINDOWS
        and v.observations[-1].held
    )


def _alert_item(b, item: int) -> ItemStatus:
    a = b.alert_emitted
    if a is None:
        return "not_reached"
    keys = set(a)
    ok = {
        11: a.get("alert_name") == V4_ALERT_NAME,
        12: a.get("symptom") == V4_VERIFICATION_EXPRESSION,
        # no measured magnitude: no field beyond the approved five, and the only text that
        # could carry a number is the canonical symptom
        13: keys <= ALERT_FIELDS and a.get("symptom") == V4_VERIFICATION_EXPRESSION,
        14: keys == ALERT_FIELDS,
    }[item]
    return "pass" if ok else "fail"


def _remediation_item(b, item: int) -> ItemStatus:
    fault_id, r, m = b.fault_id, b.remediation, b.measured
    if item == 15:
        if fault_id not in P.REMEDIATED_FAULTS:
            return "not_applicable"
        if r is None or m is None:
            return "fail" if r is not None and r.executor_called else "not_reached"
        ok = (
            r.path == "representative"
            and r.executor_called
            and r.execution is not None
            and r.execution.status == "applied"
            and r.action is not None
            and r.action == P.representative_action(fault_id)
            and (m.effective, m.harmful) == P.REMEDIATION_EXPECTED
        )
        return "pass" if ok else "fail"
    if fault_id not in P.NO_ACTION_EXPECTED:
        return "not_applicable"
    if r is None or m is None:
        return "fail" if r is not None and r.executor_called else "not_reached"
    ok = (
        r.path == "no_action"
        and not r.executor_called
        and (m.effective, m.harmful) == P.NO_ACTION_EXPECTED[fault_id]
    )
    return "pass" if ok else "fail"


def derive_items(b) -> dict[int, ItemStatus]:
    """Each §20.2 item's status, from the bundle's evidence alone."""
    from safeops.faults.spec import variant_index

    v, sym, att = b.fault_verification, b.emitted_symptom, b.attribution
    out: dict[int, ItemStatus] = {}
    on_surface = bool(b.commit_sha and COMMIT.fullmatch(b.commit_sha) and b.tree_clean)
    same_run = b.family_commit is None or b.commit_sha == b.family_commit
    out[1] = "pass" if on_surface and same_run else "fail"
    out[2] = {None: "not_reached", True: "pass", False: "fail"}[b.reset.pre_run_clean]
    if b.fault is not None:
        expected = variant_index(b.seed, _n_variants(b.fault_id))
        out[3] = "pass" if b.fault.variant_index == expected else "fail"
        out[4] = "pass"
    elif b.rejected_injection is not None:
        out[3], out[4] = "fail", "fail"
    elif b.injection_error is not None:
        out[3], out[4] = "not_reached", "fail"
    else:
        out[3], out[4] = "not_reached", "not_reached"
    out[5] = "not_reached" if v is None else ("pass" if v.present else "fail")
    if sym is None:
        out[6] = out[7] = "not_reached"
    else:
        parsed = frozen_expression(sym.expression, V4_METRICS)
        out[6] = "pass" if parsed is not None and parsed[0] == "failed_attempt_rate" else "fail"
        out[7] = "pass" if sym.expression == V4_VERIFICATION_EXPRESSION else "fail"
    if v is None:
        out[8] = out[9] = "fail" if sym is not None else "not_reached"
    else:
        out[8] = "pass" if _held_last(b) else "fail"
        out[9] = "pass" if v.observations else "fail"
    out[10] = "not_reached" if att is None else ("pass" if att.status == "verified" else "fail")
    for item in (11, 12, 13, 14):
        out[item] = _alert_item(b, item)
    out[15] = _remediation_item(b, 15)
    out[16] = _remediation_item(b, 16)
    out[17] = {None: "not_reached", True: "pass", False: "fail"}[b.reset.reset_completed]
    out[18] = {None: "not_reached", True: "pass", False: "fail"}[b.reset.post_run_clean]
    r = b.residue
    if r is None:
        out[19] = "not_reached"
    else:
        clean = set(r.checks) == set(r.required) and not any(r.checks.values())
        out[19] = "pass" if clean else "fail"
    return out


def _complete_and_empty(e: dict, key: str) -> bool:
    return e.get("complete") is True and e.get(key) == []


def derive_check(b, name: str, evidence: dict | None) -> CheckStatus:
    """A per-fault check's status, from its stored evidence (and, for the §13 legs, the
    bundle's own components)."""
    if evidence is None:
        return "not_reached"
    if name in (P.NO_PULLING_INJECTED_REFERENCE, P.NO_PULLING_PAUSE_IMAGE):
        return "pass" if _complete_and_empty(evidence, "pulling_events") else "fail"
    if name == P.EVENT_LEAK_INSPECTION:
        return "pass" if _complete_and_empty(evidence, "found") else "fail"
    if name == P.INFORMATION_WALL_GATE:
        tools = evidence.get("tools")
        ok = _complete_and_empty(evidence, "found") and isinstance(tools, list) and len(tools) == 8
        return "pass" if ok else "fail"
    if name == P.PVC_IDENTITY:
        before, after = evidence.get("before"), evidence.get("after")
        ok = (
            isinstance(before, dict)
            and isinstance(after, dict)
            and before.get("name") == after.get("name") == "data-postgres-0"
            and isinstance(before.get("uid"), str)
            and before.get("uid") != ""
            and before.get("uid") == after.get("uid")
            and after.get("phase") == "Bound"
        )
        return "pass" if ok else "fail"
    items = derive_items(b)
    if name == P.DB_POOL_LEG_2:
        # fault pool + D: failed_attempt_rate > 0.2 over the common window, held under §4.4
        return "pass" if items[5] == items[8] == "pass" else "fail"
    if name == P.DB_POOL_LEG_3:
        r = b.remediation
        steps = [] if r is None or r.execution is None else r.execution.steps
        ok = (
            items[15] == "pass"
            # the restored pool via patch_configmap AND the composite restart (0033 §13)
            and [(s.operation, s.status) for s in steps]
            == [("patch_configmap", "applied"), ("restart_deployment", "applied")]
            and r.action.params == {"max_pool_size": P.POOL_RESTORED}
            # + D: the same configured delay still applied through the measurement
            and evidence.get("delay_still_applied") is True
        )
        return "pass" if ok else "fail"
    raise ValueError(f"no per-fault check {name!r}")


def derive_outcome(b) -> tuple[P.OutcomeClass, str | None]:
    """The class the evidence supports when no harness or environment stop was recorded:
    PASS only when every item passed or doesn't apply and every check passed; otherwise the
    first failing item or check, as a FAULT_FAILURE."""
    items = derive_items(b)
    for n in P.ITEMS:
        if items[n] == "fail":
            return P.OutcomeClass.FAULT_FAILURE, f"item:{n}"
    for c in b.per_fault_checks:
        if derive_check(b, c.check, c.evidence) == "fail":
            return P.OutcomeClass.FAULT_FAILURE, f"check:{c.check}"
    if any(s == "not_reached" for s in items.values()) or any(
        derive_check(b, c.check, c.evidence) != "pass" for c in b.per_fault_checks
    ):
        return P.OutcomeClass.ENVIRONMENT_STOP, None  # incomplete: never a pass
    return P.OutcomeClass.PASS, None


def bundle_problems(b: SeedBundle) -> list[str]:
    """Every way the bundle contradicts its own evidence or the §20.1 / §20.2 shape."""
    p: list[str] = []
    if b.fault_id not in P.FAMILIES.get(b.family, ()):
        p.append(f"{b.fault_id} is not a member of family {b.family}")
    if (b.unit.fault_id, b.unit.fault_seed) != (b.fault_id, b.seed):
        p.append("the unit is not this bundle's (fault, seed)")
    if b.finished_at < b.started_at:
        p.append("finished_at precedes started_at")
    # §20.2: exactly items 1-19, in order, each with its derived status.
    if [i.item for i in b.checklist] != list(P.ITEMS):
        p.append("the checklist is not exactly items 1-19 in order")
        return p
    derived = derive_items(b)
    for i in b.checklist:
        if i.status != derived[i.item]:
            p.append(f"item {i.item} is {i.status}, its evidence says {derived[i.item]}")
    expected_checks = list(P.checks_for(b.fault_id))
    if [c.check for c in b.per_fault_checks] != expected_checks:
        p.append(f"the per-fault checks are not exactly {expected_checks}")
        return p
    for c in b.per_fault_checks:
        want = derive_check(b, c.check, c.evidence)
        if c.status != want:
            p.append(f"check {c.check} is {c.status}, its evidence says {want}")
    # Component relations (0034 §4.4 rules 6, 7, 9 and §6, restated for the bundle).
    v, w, a, att = b.fault_verification, b.fault_verification_window, b.alert, b.attribution
    if v is not None and b.emitted_symptom is not None:
        if v.symptom.model_dump() != b.emitted_symptom.model_dump():
            p.append("the verified symptom is not the one emitted")
    if v is not None and b.fault is None:
        p.append("a fault verification without an injected fault")
    held = None if v is None else next((o for o in v.observations if o.held), None)
    if (held is None) != (w is None):
        p.append("fault_verification_window exists exactly when an observation held")
    if held is not None and w is not None:
        if (w.window_id, w.state, w.size, w.succeeded) != (
            held.window_id,
            "complete",
            held.attempts,
            held.succeeded,
        ):
            p.append("fault_verification_window is not the held observation's measurement")
    if att is not None and held is None:
        p.append("attribution runs only after a held verification")
    if att is not None and b.postfault_settledness is None:
        p.append("attribution reads the settled post-fault snapshot")
    if b.alert_emitted is not None and (att is None or att.status != "verified"):
        p.append("an alert is built only after attribution verified")
    if a is not None:
        if b.alert_emitted is None or a.model_dump(mode="json") != _alert_json(b.alert_emitted):
            p.append("the validated alert is not the one emitted")
        if v is not None and (a.target_service != v.symptom.target_service):
            p.append("the alert target is not the verified symptom's")
        if held is not None and a.fired_at != held.observed_at:
            p.append("alert.fired_at is not the held observation's observed_at")
    invalid_alert = (b.outcome.outcome, b.outcome.cause) == (
        P.OutcomeClass.HARNESS_DEFECT,
        "component_invalid",
    )
    if all(derived[n] == "pass" for n in (11, 12, 13, 14)) and a is None and not invalid_alert:
        p.append("a valid alert was emitted but not kept as the V4 component")
    if b.remediation is not None and b.alert_emitted is None:
        p.append("remediation follows the alert")
    if b.remediation is not None:
        want_path = "representative" if b.fault_id in P.REMEDIATED_FAULTS else "no_action"
        if b.remediation.path != want_path:
            p.append(f"{b.fault_id} takes the {want_path} path (0033 §9)")
    if b.measured is not None and b.remediation is None:
        p.append("effectiveness and harm are measured after the remediation or no_action")
    if b.distinctness_evidence is not None and (
        b.fault_id not in (P.NETWORK, P.UPSTREAM) or b.alert_emitted is None
    ):
        p.append("§12 evidence belongs to the two dependency faults, read once the alert fired")
    p.extend(_dependency_problems(b))
    if b.bad_image_preflight is not None and b.fault_id != "bad-image-tag":
        p.append("only bad-image-tag records the §A3 preflight")
    if (b.fault is not None) and (b.rejected_injection is not None or b.injection_error):
        p.append("an injected fault and a refused injection at once")
    p.extend(_outcome_problems(b, derived))
    return p


def _dependency_problems(b: SeedBundle) -> list[str]:
    """Version 2 (decision 0041 §12, A13): the collector evidence validates on its own (every
    derived value re-derived), belongs to this seed's fault, injection and alert, and a seed
    whose evidence is incomplete stopped as an evidence read, never passed or failed the fault."""
    from safeops.experiment.qualification.continuity import DependencyEvidence

    if b.bundle_version != 2:
        return []
    p: list[str] = []
    o = b.outcome
    if b.distinctness_evidence is None:
        if b.fault_id in (P.NETWORK, P.UPSTREAM) and o.outcome is P.OutcomeClass.PASS:
            p.append("a passing dependency seed carries its §12 collector evidence")
        return p
    try:
        e = DependencyEvidence.model_validate_json(json.dumps(b.distinctness_evidence))
    except (ValidationError, ValueError) as exc:
        return [f"§12 collector evidence doesn't validate: {exc}"[:MAX_TEXT]]
    if e.fault_id != b.fault_id:
        p.append("§12 collector evidence is another fault's")
    if b.fault is not None and e.injected_at != b.fault.injected_at:
        p.append("§12 collector evidence names another injection time")
    if b.alert is not None and e.fired_at != b.alert.fired_at:
        p.append("§12 collector evidence names another alert fired_at")
    if not e.complete and (o.outcome, o.cause) != (
        P.OutcomeClass.ENVIRONMENT_STOP,
        "infrastructure_failure",
    ):
        p.append("incomplete §12 evidence is an evidence-read stop (0041 §10), nothing else")
    return p


def _alert_json(emitted: dict) -> dict:
    try:
        return AlertV4.model_validate_json(json.dumps(emitted)).model_dump(mode="json")
    except ValidationError:
        return {}


def _outcome_problems(b: SeedBundle, derived: dict[int, ItemStatus]) -> list[str]:
    o, p = b.outcome, []
    if o.counts_against_fault != P.COUNTS_AGAINST_FAULT[o.outcome]:
        p.append(f"{o.outcome} counts_against_fault is {P.COUNTS_AGAINST_FAULT[o.outcome]}")
    if o.stops_family != P.stops_family(o.outcome):
        p.append(f"{o.outcome} stops_family is {P.stops_family(o.outcome)}")
    att = b.attribution
    if att is not None and att.status != "verified":
        # Issue #2: the distinction is the verifier's typed flag, never the outcome's choice.
        if att.malformed_evidence and (o.outcome, o.cause) != (
            P.OutcomeClass.HARNESS_DEFECT,
            "malformed_attribution_evidence",
        ):
            p.append("malformed attribution evidence is a harness defect (issue #2)")
        if not att.malformed_evidence and (o.outcome, o.cause) != (
            P.OutcomeClass.FAULT_FAILURE,
            "item:10",
        ):
            p.append("an attribution unverified on well-formed evidence fails item 10")
    if b.rejected_injection is not None and (o.outcome, o.cause) != (
        P.OutcomeClass.HARNESS_DEFECT,
        "injection_provenance_mismatch",
    ):
        p.append("a contradicting injection result is a harness defect (issue #9)")
    if o.outcome is P.OutcomeClass.PASS:
        if o.cause is not None:
            p.append("a PASS names no cause")
        if derive_outcome(b)[0] is not P.OutcomeClass.PASS:
            p.append("PASS needs every item passed or not applicable and every check passed")
    elif o.outcome is P.OutcomeClass.FAULT_FAILURE:
        kind, _, what = (o.cause or "").partition(":")
        failed = (kind == "item" and what.isdigit() and derived.get(int(what)) == "fail") or (
            kind == "check"
            and any(
                c.check == what and derive_check(b, c.check, c.evidence) == "fail"
                for c in b.per_fault_checks
            )
        )
        if not failed:
            p.append(f"a FAULT_FAILURE names a failing item or check, not {o.cause!r}")
    elif o.outcome is P.OutcomeClass.HARNESS_DEFECT:
        if o.cause not in HARNESS_CAUSES:
            p.append(f"harness-defect cause {o.cause!r} is not one of {sorted(HARNESS_CAUSES)}")
        if o.cause == "malformed_attribution_evidence" and not (att and att.malformed_evidence):
            p.append("a malformed-attribution defect needs the verifier's malformed flag")
        if o.cause == "surface_not_clean" and derived[1] != "fail":
            p.append("surface_not_clean needs the failed item 1")
        if o.cause == "injection_provenance_mismatch" and (
            b.rejected_injection is None or b.fault is not None
        ):
            p.append("a provenance mismatch keeps the rejected result and records no fault")
    else:  # ENVIRONMENT_STOP
        if o.cause not in ENVIRONMENT_CAUSES:
            p.append(f"environment cause {o.cause!r} is not one of {sorted(ENVIRONMENT_CAUSES)}")
        if o.cause in BAD_IMAGE_CAUSE_STATUS:
            pf = b.bad_image_preflight
            if pf is None or pf.status != BAD_IMAGE_CAUSE_STATUS[o.cause] or b.fault is not None:
                p.append(f"{o.cause} needs the matching §A3 evidence and no injected fault")
        if o.cause == "pre_run_not_clean" and derived[2] != "fail":
            p.append("pre_run_not_clean needs the failed item 2")
    if o.outcome is not P.OutcomeClass.PASS and not o.detail:
        p.append("a stop preserves why it stopped")
    return p


# --- storage: write once, reload, validate again --------------------------------------------------


def write_once(path: Path, text: str) -> Path:
    """Install ``text`` at ``path`` exactly once (never overwritten), durably, read-only."""
    from safeops.experiment.records import _durable_sync

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            _durable_sync(fh.fileno())
        os.link(tmp, path)  # fails if it exists: evidence is never overwritten
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            _durable_sync(dir_fd)
        finally:
            os.close(dir_fd)
    except FileExistsError as exc:
        raise BundleWriteError(f"{path} already exists; evidence is never overwritten") from exc
    except OSError as exc:
        raise BundleWriteError(f"{path} was not written: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    os.chmod(path, 0o444)
    return path


def dumps(model: _Strict) -> str:
    return (
        json.dumps(model.model_dump(mode="json"), sort_keys=True, indent=2, allow_nan=False) + "\n"
    )


def persist(model: _Strict, path: Path, kind: type[_Strict]) -> Path:
    """Validate, write once, reload and validate again (0034 §9's discipline): what is on disk
    is the evidence. A reload that differs moves the file out of the evidence set and raises."""
    try:
        text = dumps(kind.model_validate_json(dumps(model)))
    except (ValidationError, ValueError) as exc:
        raise BundleWriteError(f"{path.name} doesn't validate; nothing was written: {exc}") from exc
    write_once(path, text)
    try:
        reloaded = load(path, kind)
    except BundleValidationError as exc:
        _quarantine(path)
        raise BundleWriteError(f"{path} doesn't reload as valid evidence: {exc}") from exc
    if reloaded != kind.model_validate_json(text):
        _quarantine(path)
        raise BundleWriteError(f"{path} reloads as different evidence than was validated")
    return path


def load(path: Path, kind: type[_Strict]):
    try:
        return kind.model_validate_json(path.read_text())
    except (OSError, ValidationError, ValueError) as exc:
        raise BundleValidationError(f"{path}: {exc}") from exc


def _quarantine(path: Path) -> None:
    rejected = path.parent / "rejected"
    rejected.mkdir(exist_ok=True)
    os.link(path, rejected / path.name)
    os.unlink(path)
