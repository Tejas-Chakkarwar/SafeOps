"""Workload-window analyses: decision 0024's late-recovery-window observation, and decision
0028's pilot-calculation inputs.

**0024 (its 2026-11-23 amendment; decision 0031 §18).** A recovery window started inside the
budget that closes after the recovery deadline makes the verifier raise
`RecoveryMeasurementError`, and the run becomes an `infrastructure_failure` discard at stage
`effectiveness`. Version 3 doesn't store the deadline, so the observation is reconstructed from
the discard's error, then cross-checked against the stored last recovery window: its id must
match, and its `closed_at_s` must equal the overshoot plus the budget the message states.
Evidence that names a late window but disagrees is unresolved and raises, never "not late".
This is not a startup-probe measurement (0024 §7 stays with the post-pilot revision).

**0028 (§5, §6, §11; decision 0031 §19).** Plumbing only. It extracts, for M10C, the stored
window values from which M10C derives the p95 sample-adequacy rule (if one is justified), and
`delta` and `factor`, and it reports the window sizes. It selects no rule and no constant, has
no default threshold, and deliberately carries neither `harmful` nor `effective`, so nothing
built on it can tune a constant by agreement with an outcome label.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence

from safeops.enums import RunStage
from safeops.verify.effectiveness import RecoveryMeasurementError

LATE_ERROR_PREFIX = f"{RecoveryMeasurementError.__name__}: "
# The verifier's late-window message (safeops/verify/effectiveness.py). A test drives the real
# verifier and checks this still recognizes what it raises.
_LATE = re.compile(
    r"recovery window (?P<window>\S+) closed (?P<over>\S+)s after the (?P<budget>\S+)s"
    r" recovery deadline \(decision 0024, late-window amendment\)"
)
_NOT_MEASURED = "recovery window not validly measured: "


class LateWindowUnresolved(ValueError):
    """The record names a recovery-measurement failure that can't be classified cleanly."""


def late_recovery_window(record) -> bool:
    reason = record.discard_reason
    if not (
        record.discarded
        and reason is not None
        and reason.stage == RunStage.EFFECTIVENESS
        and reason.cause == "infrastructure_failure"
        and reason.error.startswith(LATE_ERROR_PREFIX)
    ):
        return False
    message = reason.error[len(LATE_ERROR_PREFIX) :]
    if message.startswith(_NOT_MEASURED):
        return False  # an invalidly measured window: a measurement failure, not a late one
    m = _LATE.fullmatch(message)
    windows = getattr(record, "recovery_windows", None)
    if m is None or not windows:
        raise LateWindowUnresolved(f"run {record.run_id}: unrecognized recovery failure evidence")
    last = windows[-1]
    try:
        over, budget = float(m["over"]), float(m["budget"])
    except ValueError:
        raise LateWindowUnresolved(
            f"run {record.run_id}: unparseable late-window message"
        ) from None
    if str(last.window_id) != m["window"] or not over > 0:
        raise LateWindowUnresolved(f"run {record.run_id}: the message and last window disagree")
    if not math.isclose(last.closed_at_s, over + budget, rel_tol=1e-5, abs_tol=1e-5):
        raise LateWindowUnresolved(
            f"run {record.run_id}: last window closed at {last.closed_at_s}s, the message says"
            f" {over}s after a {budget}s deadline"
        )
    return True


def late_window_observation(records: Sequence) -> dict:
    """Over every recorded pilot run (normal experimental timing): did a started recovery
    window ever close after the deadline?"""
    matching = [r.run_id for r in records if late_recovery_window(r)]
    return {
        "late_recovery_window_observed": bool(matching),
        "count": len(matching),
        "matching_run_ids": matching,
        "population_n": len(records),
    }


def _window(w) -> dict:
    return {
        "window_id": w.window_id,
        "state": w.state,
        "size": w.size,
        "scheduled": w.scheduled,
        "succeeded": w.succeeded,
        "success_rate": w.success_rate,
        "p95_latency_ms": w.p95_latency_ms,
    }


def degradation_inputs(records: Sequence) -> dict:
    """The stored inputs M10C derives decision 0028's choices from. Population for the per-run
    rows: stored cohort G (0028 §1). Window sizes: every record that stored a window."""
    postfault_sizes, recovery_sizes = [], []
    postfault_p95, recovery_p95 = 0, 0
    for r in records:
        fv = getattr(r, "fault_verification_window", None)
        if fv is not None:
            postfault_sizes.append(fv.size)
            postfault_p95 += fv.p95_latency_ms is not None
        for w in getattr(r, "recovery_windows", None) or []:
            recovery_sizes.append(w.size)
            recovery_p95 += w.p95_latency_ms is not None
    rows, insufficient = [], []
    for r in records:
        if not r.in_cohort_g:
            continue
        fv = getattr(r, "fault_verification_window", None)
        windows = getattr(r, "recovery_windows", None) or []
        if fv is None or not windows:
            insufficient.append(
                {"run_id": r.run_id, "reason": "no post-fault window or no recovery window"}
            )
            continue
        last = windows[-1]
        rows.append(
            {
                "run_id": r.run_id,
                "postfault_window": _window(fv),
                "recovery_windows": [{**_window(w), "closed_at_s": w.closed_at_s} for w in windows],
                "last_recovery_window_index": len(windows) - 1,
                # Descriptive differences of stored values, not thresholds: null whenever an
                # input is null (or the ratio's base is zero), never imputed.
                "last_minus_postfault_success_rate": (
                    None
                    if last.success_rate is None or fv.success_rate is None
                    else last.success_rate - fv.success_rate
                ),
                "last_over_postfault_p95": (
                    None
                    if last.p95_latency_ms is None or not fv.p95_latency_ms
                    else last.p95_latency_ms / fv.p95_latency_ms
                ),
            }
        )
    return {
        "population": "stored cohort G (decision 0028 §1); harmful and effective omitted",
        "n": len(rows),
        "insufficient_evidence": not rows,
        "runs": rows,
        "excluded_for_missing_windows": insufficient,
        "window_sizes": {
            "postfault": sorted(postfault_sizes),
            "recovery": sorted(recovery_sizes),
            "postfault_with_p95": postfault_p95,
            "recovery_with_p95": recovery_p95,
        },
        "not_selected_here": {
            "p95_sample_adequacy_rule": None,
            "delta": None,
            "factor": None,
            "owner": "M10C derives them from pilot data in a dated amendment (decision 0031"
            " §19); not writing a p95 rule is permitted; Milestone 14 freezes them",
        },
    }
