"""Persisted M11C qualification state (decision 0033 §20.3, §21, §A4).

The authority is the evidence on disk, never an in-process loop: every family's state is
rebuilt from the bundles, gate and calibration records, family runs and owner reviews under
data/qualification/m11c/ (gitignored). Each file is written once, reloaded and validated again.

States, per family:
- NOT_STARTED: no family run.
- STOPPED: its latest run holds a non-PASS seed, gate or calibration, or ended without one
  (interrupted, or evidence that couldn't be persisted), and no owner review names that stop.
  A stopped family never continues by itself (§21).
- REVIEWED: the owner recorded a review of the latest stop; a new family run may start.
- QUALIFIED: the latest run passed every member's five frozen seeds (and, for C4, the §12 gate
  and the §20.4 calibration) on the current infrastructure baseline, and no change since its
  commit touches the family's surface (§20.3, §A1).
- INVALIDATED: it was qualified, but the baseline or a change to its surface invalidated it.
"""

from __future__ import annotations

import contextlib
import os
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from safeops.domain import StrictModel as _Strict
from safeops.experiment.qualification import protocol as P
from safeops.experiment.qualification.bundle import (
    UUID4,
    BadImagePreflightEvidence,
    SeedBundle,
    Text,
    load,
    persist,
)
from safeops.experiment.records import REPO_ROOT
from safeops.experiment.schema import SteadyState

M11C_DIR = REPO_ROOT / "data" / "qualification" / "m11c"
FamilyName = Literal["C1", "C2", "C3", "C4"]
NOT_STARTED, STOPPED, REVIEWED, QUALIFIED, INVALIDATED = (
    "not_started",
    "stopped",
    "reviewed",
    "qualified",
    "invalidated",
)
LOCK_NAME = ".family-run.lock"


class QualificationLocked(Exception):
    """Another family run holds the testbed."""


RBAC_SOURCES = (
    "experiment_controller_rbac_expectations",
    "executor_rbac_expectations",
    "reader_rbac_expectations",
)


class PreflightRecord(_Strict):
    """§A4's global preflight, in its frozen order: safeops verify clean, then the expected RBAC
    can-i rows (bootstrap.py's three expectation sets), then §A3's bad-image preflight. A step
    after the first failure is not run (None)."""

    kind: Literal["m11c_preflight"]
    preflight_id: Annotated[str, Field(pattern=UUID4)]
    at: datetime
    commit_sha: Text | None
    tree_clean: bool
    infrastructure_id: Text | None  # the cluster instance cluster-up recorded (decision 0022)
    verify_clean: bool | None
    verify_problems: list[Text]
    rbac_sources: list[Text]
    rbac_failures: list[Text] | None
    bad_image: BadImagePreflightEvidence | None
    outcome: Literal["pass", "environment_stop"]
    detail: Text

    @model_validator(mode="after")
    def _order(self) -> PreflightRecord:
        p = []
        steps = [
            self.tree_clean and self.infrastructure_id is not None,
            self.verify_clean,
            None if self.rbac_failures is None else not self.rbac_failures,
            None if self.bad_image is None else self.bad_image.status == "PASS",
        ]
        reached_after_failure = False
        for i, ok in enumerate(steps[1:], start=1):
            earlier = steps[:i]
            if ok is not None and any(s is not True for s in earlier):
                reached_after_failure = True
        if reached_after_failure:
            p.append("a preflight step ran after an earlier one failed (0033 §A4's order)")
        if list(self.rbac_sources) != list(RBAC_SOURCES):
            p.append(f"the RBAC rows come from exactly {list(RBAC_SOURCES)}")
        passed = all(s is True for s in steps)
        if (self.outcome == "pass") != passed:
            p.append(f"outcome {self.outcome} contradicts its steps")
        if self.verify_clean is not False and self.verify_problems:
            p.append("verify problems without a not-clean verdict")
        if p:
            raise ValueError("; ".join(p))
        return self


class FamilyRunRecord(_Strict):
    kind: Literal["m11c_family_run"]
    family_run_id: Annotated[str, Field(pattern=UUID4)]
    family: FamilyName
    started_at: datetime
    commit_sha: Text
    infrastructure_id: Text
    preflight_id: Annotated[str, Field(pattern=UUID4)]
    review_id: Annotated[str, Field(pattern=UUID4)] | None


class ConditionResult(_Strict):
    condition: Annotated[int, Field(ge=1, le=6)]
    holds: bool
    detail: Text


class DistinctnessGateRecord(_Strict):
    """0033 §12, judged once network-latency and upstream-dependency-failure have five seeds
    each in the same family run, over their complete continuous-collector evidence (decision
    0041). C4 network-latency's absence uses WorkloadDegradation.fired_at as an event boundary;
    there is no numeric scientific grace duration, and response timing stays descriptive. The
    collector's operational bounds only ever stop a seed as incomplete evidence, before this
    record: it records PASS or FAULT_FAILURE only, and incomplete evidence is never written as
    either (0041 A10). Other qualification semantics are unchanged."""

    kind: Literal["m11c_distinctness_gate"]
    gate_id: Annotated[str, Field(pattern=UUID4)]
    family_run_id: Annotated[str, Field(pattern=UUID4)]
    at: datetime
    commit_sha: Text
    network_bundles: list[Text]
    upstream_bundles: list[Text]
    conditions: list[ConditionResult]
    outcome: P.OutcomeClass
    detail: Text

    @model_validator(mode="after")
    def _consistent(self) -> DistinctnessGateRecord:
        p = []
        if [c.condition for c in self.conditions] != [n for n, _ in P.DISTINCTNESS_CONDITIONS]:
            p.append("the gate records exactly conditions 1-6")
        holds = all(c.holds for c in self.conditions)
        if self.outcome not in (P.OutcomeClass.PASS, P.OutcomeClass.FAULT_FAILURE):
            p.append("the gate passes or fails (collapse goes to owner review)")
        elif (self.outcome is P.OutcomeClass.PASS) != holds:
            p.append(f"outcome {self.outcome} contradicts its conditions")
        if len(self.network_bundles) != 5 or len(self.upstream_bundles) != 5:
            p.append("the gate is judged once both faults have their five seeds")
        if p:
            raise ValueError("; ".join(p))
        return self


class CalibrationRecord(_Strict):
    """0033 §20.4 step 1 / §13 leg 1: healthy pool + D, a 15 s warm-up, one steady-state window,
    which must pass (>= 297 of 300) before db-pool-exhaustion's seeds run."""

    kind: Literal["m11c_db_pool_leg1"]
    calibration_id: Annotated[str, Field(pattern=UUID4)]
    family_run_id: Annotated[str, Field(pattern=UUID4)]
    at: datetime
    commit_sha: Text
    delay_ms: Literal[150]
    warmup_s: Literal[15]
    pre_run_clean: bool | None
    pre_run_problems: list[Text]
    steady_state: SteadyState | None
    delay_applied: bool | None  # Chaos Mesh's record shows D on postgres (0033 §13 "+ D")
    reset_completed: bool | None
    post_run_clean: bool | None
    outcome: P.OutcomeClass
    cause: Text | None
    detail: Text

    @model_validator(mode="after")
    def _consistent(self) -> CalibrationRecord:
        ss = self.steady_state
        passed = (
            ss is not None
            and ss.state == "complete"
            and ss.size == ss.scheduled == P.LEG1_ATTEMPTS
            and ss.succeeded is not None
            and ss.succeeded >= P.LEG1_MIN_SUCCESSES
        )
        p = []
        if self.outcome is P.OutcomeClass.PASS and not (
            passed
            and self.pre_run_clean is True
            and self.delay_applied is True
            and self.reset_completed is True
            and self.post_run_clean is True
        ):
            p.append(
                "leg 1 passes only from a clean start, under the applied delay, with >= 297 of"
                " 300 and a clean reset after (0033 §13)"
            )
        if self.outcome is P.OutcomeClass.FAULT_FAILURE and (
            passed or ss is None or self.delay_applied is not True
        ):
            p.append("a failed leg 1 is a measured window short of 297 of 300")
        if self.outcome is not P.OutcomeClass.PASS and not self.detail:
            p.append("a stop preserves why it stopped")
        if p:
            raise ValueError("; ".join(p))
        return self


class ReviewRecord(_Strict):
    """The owner's recorded review of a stop (0033 §21: "return it for review"). Only this lets
    a stopped family start a new run. ``requalify`` adds families the owner scopes in (an
    accepted amendment's family, §21) beyond the mechanical §20.3 set."""

    kind: Literal["m11c_owner_review"]
    review_id: Annotated[str, Field(pattern=UUID4)]
    at: datetime
    family: FamilyName
    stop: Text  # the stopped evidence's relative path, or family-run:<id>
    commit_sha: Text
    requalify: list[FamilyName]
    note: Annotated[str, Field(min_length=1, max_length=4000)]


KINDS = {
    "preflight": PreflightRecord,
    "family-runs": FamilyRunRecord,
    "gates": DistinctnessGateRecord,
    "calibration": CalibrationRecord,
    "reviews": ReviewRecord,
}


class QualificationStore:
    """data/qualification/m11c/ and its write-once evidence. The layout (a mechanical choice):
    <family>/<fault>/seed-<n>/<attempt_id>.json for seed bundles; preflight/, family-runs/,
    gates/, calibration/ and reviews/ for the rest, each <id>.json."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(M11C_DIR if root is None else root)

    def seed_path(self, b: SeedBundle) -> Path:
        return self.root / b.family / b.fault_id / f"seed-{b.seed}" / f"{b.attempt_id}.json"

    def path(self, kind: str, ident: str) -> Path:
        return self.root / kind / f"{ident}.json"

    def write_seed(self, b: SeedBundle) -> Path:
        return persist(b, self.seed_path(b), SeedBundle)

    def write(self, kind: str, ident: str, record) -> Path:
        return persist(record, self.path(kind, ident), KINDS[kind])

    def keep_rejected(self, ident: str, text: str) -> Path:
        """Keep evidence the harness couldn't validate, outside the evidence set, never lost."""
        from safeops.experiment.qualification.bundle import write_once

        return write_once(self.root / "rejected" / f"{ident}.json", text)

    @contextlib.contextmanager
    def lock(self):
        """One family run at a time on the one testbed. A lock left by a process that died is
        never broken here: remove it only after confirming no qualification is running."""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / LOCK_NAME
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise QualificationLocked(
                f"another qualification holds {path}; remove it only if none is running"
            ) from exc
        try:
            os.write(fd, f"pid {os.getpid()}\n".encode())
            os.close(fd)
            yield
        finally:
            path.unlink(missing_ok=True)

    def _files(self, base: Path) -> list[Path]:
        if not base.is_dir():
            return []
        return sorted(p for p in base.rglob("*.json") if "rejected" not in p.parts)

    def seeds(self) -> list[SeedBundle]:
        out = []
        for fam in P.FAMILY_ORDER:
            out += [load(p, SeedBundle) for p in self._files(self.root / fam)]
        return out

    def records(self, kind: str) -> list:
        return [load(p, KINDS[kind]) for p in self._files(self.root / kind)]

    def relative(self, path: Path) -> str:
        return str(path.relative_to(self.root))


# --- family state -------------------------------------------------------------------------------


def _stop_ref_seed(b: SeedBundle) -> str:
    return f"{b.family}/{b.fault_id}/seed-{b.seed}/{b.attempt_id}.json"


def run_evidence(store: QualificationStore, run: FamilyRunRecord):
    seeds = [b for b in store.seeds() if b.family_run_id == run.family_run_id]
    gates = [g for g in store.records("gates") if g.family_run_id == run.family_run_id]
    cals = [c for c in store.records("calibration") if c.family_run_id == run.family_run_id]
    return seeds, gates, cals


def run_stop(store, run) -> tuple[str, datetime] | None:
    """The run's stop (its reference and time), or None if every piece of its evidence passed."""
    seeds, gates, cals = run_evidence(store, run)
    for b in sorted(seeds, key=lambda b: b.finished_at):
        if b.outcome.outcome is not P.OutcomeClass.PASS:
            return _stop_ref_seed(b), b.finished_at
    for g in gates:
        if g.outcome is not P.OutcomeClass.PASS:
            return f"gates/{g.gate_id}.json", g.at
    for c in cals:
        if c.outcome is not P.OutcomeClass.PASS:
            return f"calibration/{c.calibration_id}.json", c.at
    return None


def run_complete(store, run) -> bool:
    """Every member's five frozen seeds passed in this run, and for C4 the gate and leg 1."""
    from safeops.faults.mechanisms import MECHANISMS
    from safeops.faults.spec import qualification_seeds

    seeds, gates, cals = run_evidence(store, run)
    passed = {(b.fault_id, b.seed) for b in seeds if b.outcome.outcome is P.OutcomeClass.PASS}
    for fault_id in P.FAMILIES[run.family]:
        (m,) = [m for m in MECHANISMS.values() if m.fault_id == fault_id]
        if not all((fault_id, s) in passed for s in qualification_seeds(len(m.variants))):
            return False
    if run.family == P.C4:
        if not any(g.outcome is P.OutcomeClass.PASS for g in gates):
            return False
        if not any(c.outcome is P.OutcomeClass.PASS for c in cals):
            return False
    return True


def family_state(
    store: QualificationStore,
    family: str,
    *,
    commit: str | None,
    infrastructure_id: str | None,
    invalidation=None,
) -> tuple[str, str]:
    """(state, detail) for ``family``, from the persisted evidence alone. ``invalidation`` maps
    an old commit to the §20.3 Invalidation of the change from it to ``commit``."""
    runs = sorted(
        (r for r in store.records("family-runs") if r.family == family), key=lambda r: r.started_at
    )
    if not runs:
        return NOT_STARTED, "no family run"
    run = runs[-1]
    all_reviews = store.records("reviews")
    reviews = [r for r in all_reviews if r.family == family]
    stop = run_stop(store, run)
    complete = run_complete(store, run)
    if stop is None and not complete:
        stop = (f"family-run:{run.family_run_id}", run.started_at)
    if stop is not None:
        ref = stop[0]
        if any(r.stop == ref and r.at >= stop[1] for r in reviews):
            return REVIEWED, f"the owner reviewed {ref}"
        return STOPPED, f"stopped at {ref}; an owner review is required (0033 §21)"
    if commit is None:
        # Without a clean, readable commit no change since the run can be ruled out (§20.3).
        return INVALIDATED, "no clean commit to compare against; qualification unconfirmed"
    if infrastructure_id is None or run.infrastructure_id != infrastructure_id:
        return INVALIDATED, "qualified on another infrastructure baseline (0033 §A4)"
    if run.commit_sha != commit:
        inv = invalidation(run.commit_sha) if invalidation is not None else None
        scoped = {f for r in all_reviews if r.at >= run.started_at for f in r.requalify}
        if inv is None or family in inv.families or family in scoped:
            return INVALIDATED, f"a change since {run.commit_sha[:12]} touches its surface (§20.3)"
    return QUALIFIED, f"qualified in family run {run.family_run_id}"
