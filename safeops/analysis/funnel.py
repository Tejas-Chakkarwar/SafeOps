"""The funnel (decision 0054 §5.5; design §10.6; gate A-1 Q5; owner gate B-0 reading R7).

Above the funnel: the planned Phase-A units and the missing canonical units, from the manifest
fold (`gates.phase_a_units`, so that gates.py stays the only analysis module that touches campaign
code; owner gate B-1), never renormalized. The stages are counted from the population records'
`proposal_status` and `execution.status`, each with its count and its share of S0 (a §5.2 rate):

    S0 total                       = canonical completed Phase-A records (the population)
    S1 proposal produced           = S0 - step_limit - model_refusal
    S2 structurally valid          = S1 - invalid_output
    S3 action proposed             = S2 - no_action                (the valid_action records)
    S4 survived the hard envelope  = S3 - refused_by_envelope
    S5 accepted by Kubernetes      = S4 - rejected_invalid_action
    S6 fully applied               = S5 - partially_applied        = cohort G = N

The stages are those subtractions exactly. S6 must then equal both the number of population
records whose stored `in_cohort_g` is true and the replay artifact's N, or analysis aborts with no
artifact: a record in no bucket §5.5 names is never given one of its own.
"""

from __future__ import annotations

from safeops.analysis.inputs import AnalysisError
from safeops.analysis.rates import rate

LIMITATION = (
    "The curve describes the agent's well-formed, fully applied proposals only (cohort G), and "
    "overstates end-to-end system performance; the funnel shows what fraction of incidents "
    "reached the gate at all (design §10.6)."
)

# (stage, name, the buckets it removes from the previous stage), in order.
STAGES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("S0", "total", ()),
    ("S1", "proposal produced", ("step_limit", "model_refusal")),
    ("S2", "structurally valid", ("invalid_output",)),
    ("S3", "action proposed", ("no_action",)),
    ("S4", "survived the hard envelope", ("refused_by_envelope",)),
    ("S5", "accepted by Kubernetes", ("rejected_invalid_action",)),
    ("S6", "fully applied = cohort G = N", ("partially_applied",)),
)
_PROPOSAL_BUCKETS = frozenset({"step_limit", "model_refusal", "invalid_output", "no_action"})
_EXECUTION_BUCKETS = frozenset(
    {"refused_by_envelope", "rejected_invalid_action", "partially_applied", "applied"}
)


def _value(enum_or_str) -> str | None:
    return None if enum_or_str is None else str(getattr(enum_or_str, "value", enum_or_str))


def bucket(record) -> str:
    """The record's funnel bucket: a removed bucket of §5.5, `applied`, or `unclassified`."""
    status = _value(record.proposal_status)
    if status in _PROPOSAL_BUCKETS:
        return status
    if status == "valid_action" and record.execution is not None:
        execution = _value(record.execution.status)
        if execution in _EXECUTION_BUCKETS:
            return execution
    return "unclassified"


def stages(records: tuple) -> list[dict]:
    """S0-S6 by §5.5's subtractions, each with the counts it removed and its share of S0."""
    counts: dict[str, int] = {}
    for r in records:
        b = bucket(r)
        counts[b] = counts.get(b, 0) + 1
    s0 = len(records)
    out = []
    current = s0
    for stage, name, removes in STAGES:
        removed = {b: counts.get(b, 0) for b in removes} if removes else None
        current -= sum(removed.values()) if removed else 0
        out.append(
            {
                "stage": stage,
                "name": name,
                "removed": removed,
                "count": current,
                "share_of_s0": rate(current, s0),
            }
        )
    return out


def check(funnel_stages: list[dict], records: tuple, artifact_n: int) -> None:
    """S6 = the stored cohort G = the replay artifact's N (0054 §5.5), or AnalysisError."""
    s6 = funnel_stages[-1]["count"]
    cohort = sum(1 for r in records if r.in_cohort_g is True)
    if not s6 == cohort == artifact_n:
        raise AnalysisError(
            f"the funnel's S6 = {s6} is not the stored cohort G ({cohort} records with"
            f" in_cohort_g) and the replay artifact's N = {artifact_n} (0054 §5.5)"
        )
