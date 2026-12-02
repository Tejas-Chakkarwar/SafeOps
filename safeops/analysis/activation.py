"""All-eight risk-feature activation over cohort G (decision 0031, M10A-1 amendment §7).

The feature names are `FeatureVector`'s own fields, never a hand-kept list. The population is
the given records whose **stored** `in_cohort_g` is true: the schema validates that field
against `proposal_status` and `execution_status` in every version, so analysis never re-derives
the predicate and has no version-specific fallback.

- non-zero: the stored value is exactly greater than zero (no epsilon, no rounding first);
- empirically constant: every observed value is exactly the same stored number; with fewer
  than two observations it is null (insufficient sample);
- with no observation, every rate and statistic is null, never zero.

Measurement only. Nothing here changes a feature, a weight or `gate_feature_version`; removal
is Milestone 12's, under the amendment's two-part rule (§8).
"""

from __future__ import annotations

from collections.abc import Sequence

from safeops.analysis._stats import describe
from safeops.domain import FeatureVector

FEATURE_NAMES: tuple[str, ...] = tuple(FeatureVector.model_fields)


class ActivationError(ValueError):
    """A cohort-G record without a feature vector: the record contract is broken."""


def cohort_g(records: Sequence) -> list:
    return [r for r in records if r.in_cohort_g]


def feature_row(feature: str, values: Sequence[float]) -> dict:
    n = len(values)
    nonzero = sum(1 for v in values if v > 0)
    constant = None if n < 2 else len(set(values)) == 1
    return {
        "feature": feature,
        "cohort_g_n": n,
        "nonzero_count": None if n == 0 else nonzero,
        "nonzero_rate": None if n == 0 else nonzero / n,
        **describe(values),
        "empirically_constant": constant,
        "constant_value": values[0] if constant else None,
        "observed_values": sorted(values),
    }


def activation_table(records: Sequence) -> list[dict]:
    """One row per feature, over the records' stored cohort-G members."""
    members = cohort_g(records)
    for r in members:
        if r.feature_vector is None:
            raise ActivationError(f"cohort-G run {r.run_id} has no feature_vector")
    return [
        feature_row(name, [getattr(r.feature_vector, name) for r in members])
        for name in FEATURE_NAMES
    ]
