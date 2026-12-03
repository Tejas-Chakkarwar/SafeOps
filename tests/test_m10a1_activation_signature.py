"""Milestone 10A-1: the all-eight feature activation table (decision 0031, M10A-1 amendment
§7-§8), and the proposal signature, dispersion V and the `k` rule (§13-§16)."""

from __future__ import annotations

import inspect
from fractions import Fraction

import pytest

from safeops.analysis import activation, signature
from safeops.domain import FeatureVector
from safeops.enums import ProposalStatus
from tests.m10a1_fakes import (
    agent_outcome,
    edit,
    injection_failed,
    late_window,
    valid_action,
    validated,
)

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

EXPECTED_FEATURES = (
    "irreversibility",
    "blast_radius",
    "persistence_risk",
    "scope_outside_target",
    "confidence_deficit",
    "evidence_insufficiency",
    "prerequisites_unverified",
    "telemetry_conflict",
)


@pytest.fixture(scope="module")
def made(tmp_path_factory) -> dict:
    t = tmp_path_factory.mktemp
    return {
        "valid": valid_action(t("v")),
        "no_action": agent_outcome(t("n"), ProposalStatus.NO_ACTION),
        "invalid_output": agent_outcome(t("i"), ProposalStatus.INVALID_OUTPUT),
        "model_refusal": agent_outcome(t("m"), ProposalStatus.MODEL_REFUSAL),
        "pre_agent": injection_failed(t("p")),
        "late": late_window(t("l")),  # a valid action, discarded after it: not cohort G
    }


def _features(base: dict, **values) -> object:
    d = base
    for name, value in values.items():
        d = edit(d, ("feature_vector", name), value)
    return validated(d)


# --- activation --------------------------------------------------------------------------------


def test_the_features_are_feature_vectors_own_fields() -> None:
    assert activation.FEATURE_NAMES == tuple(FeatureVector.model_fields) == EXPECTED_FEATURES


def test_the_population_is_the_stored_in_cohort_g_field_only() -> None:
    src = inspect.getsource(activation)
    assert "r.in_cohort_g" in src
    for rederived in ("execution_status", "ExecutionStatus", "VALID_ACTION", "schema_version"):
        assert rederived not in src.split('"""', 2)[2]


def _row(table, feature):
    return next(r for r in table if r["feature"] == feature)


def test_all_eight_rows_over_cohort_g_ignoring_everything_else(made) -> None:
    records = [
        _features(made["valid"], blast_radius=0.0),
        _features(made["valid"], blast_radius=0.5),
        _features(made["valid"], blast_radius=1.0),
        validated(made["no_action"]),  # completed, not in cohort G
        validated(made["pre_agent"]),  # discarded before the agent
        validated(made["late"]),  # a stored valid action with a feature vector, discarded later
    ]
    table = activation.activation_table(records)
    assert [r["feature"] for r in table] == list(EXPECTED_FEATURES)
    assert all(r["cohort_g_n"] == 3 for r in table)
    blast = _row(table, "blast_radius")
    assert (blast["nonzero_count"], blast["nonzero_rate"]) == (2, 2 / 3)
    assert (blast["min"], blast["median"], blast["mean"], blast["max"]) == (0.0, 0.5, 0.5, 1.0)
    assert blast["empirically_constant"] is False and blast["constant_value"] is None
    assert blast["observed_values"] == [0.0, 0.5, 1.0]


def test_all_zero_and_all_one_are_constant(made) -> None:
    records = [_features(made["valid"], scope_outside_target=1.0) for _ in range(3)]
    table = activation.activation_table(records)
    zero = _row(table, "persistence_risk")
    assert zero["nonzero_count"] == 0 and zero["nonzero_rate"] == 0.0
    assert zero["empirically_constant"] is True and zero["constant_value"] == 0.0
    one = _row(table, "scope_outside_target")
    assert one["nonzero_rate"] == 1.0 and one["constant_value"] == 1.0


def test_varying_binary_and_continuous_values(made) -> None:
    records = [
        _features(made["valid"], irreversibility=1.0, evidence_insufficiency=0.25),
        _features(made["valid"], irreversibility=0.0, evidence_insufficiency=0.75),
    ]
    table = activation.activation_table(records)
    binary = _row(table, "irreversibility")
    assert binary["nonzero_rate"] == 0.5 and binary["empirically_constant"] is False
    cont = _row(table, "evidence_insufficiency")
    assert cont["mean"] == 0.5 and cont["median"] == 0.5 and cont["nonzero_rate"] == 1.0


def test_non_zero_is_strictly_greater_than_zero_without_rounding(made) -> None:
    records = [_features(made["valid"], telemetry_conflict=v) for v in (0.0, 1e-12)]
    row = _row(activation.activation_table(records), "telemetry_conflict")
    assert row["nonzero_count"] == 1 and row["observed_values"] == [0.0, 1e-12]


def test_one_observation_never_establishes_constancy(made) -> None:
    row = _row(activation.activation_table([validated(made["valid"])]), "blast_radius")
    assert row["cohort_g_n"] == 1 and row["empirically_constant"] is None
    assert row["constant_value"] is None and row["nonzero_rate"] == 0.0


def test_zero_observations_are_null_not_zero_rates(made) -> None:
    table = activation.activation_table([validated(made["no_action"])])
    for row in table:
        assert row["cohort_g_n"] == 0
        for key in ("nonzero_count", "nonzero_rate", "min", "median", "mean", "max"):
            assert row[key] is None, (row["feature"], key)
        assert row["empirically_constant"] is None and row["observed_values"] == []


def test_a_completed_valid_action_that_was_not_applied_is_outside_cohort_g(made) -> None:
    """The stored field decides, and the schema keeps it consistent with the statuses."""
    from safeops.experiment.schema import RecordValidationError

    d = edit(made["valid"], ("in_cohort_g",), False)
    with pytest.raises(RecordValidationError):
        validated(d)  # a contradictory fixture is rejected, not analyzed


# --- signatures --------------------------------------------------------------------------------


def _action(base: dict, **target_or_params) -> object:
    d = base
    for key, value in target_or_params.items():
        if key == "params":
            d = edit(d, ("proposal", "recommended_action", "params"), value)
        else:
            d = edit(d, ("proposal", "recommended_action", "target", key), value)
    return validated(d)


def test_param_key_order_never_changes_a_signature(made) -> None:
    a = _action(made["valid"], params={"to_revision": 1, "z": {"b": 1, "a": 2}})
    b = _action(made["valid"], params={"z": {"a": 2, "b": 1}, "to_revision": 1})
    assert signature.proposal_signature(a) == signature.proposal_signature(b)


def test_namespace_and_params_are_part_of_the_signature(made) -> None:
    base = signature.proposal_signature(validated(made["valid"]))
    assert base[0] == "valid_action" and base[3] == "testbed"
    assert signature.proposal_signature(_action(made["valid"], ns="other")) != base
    assert signature.proposal_signature(_action(made["valid"], params={"to_revision": 2})) != base


def test_prose_and_confidence_never_enter_a_signature(made) -> None:
    d = edit(made["valid"], ("proposal", "diagnosis"), "a different story")
    d = edit(d, ("proposal", "evidence"), [1, 1])
    assert signature.proposal_signature(validated(d)) == signature.proposal_signature(
        validated(made["valid"])
    )


def test_a_non_valid_status_is_its_own_exact_signature(made) -> None:
    sigs = {
        k: signature.proposal_signature(validated(made[k]))
        for k in made
        if k not in ("pre_agent", "late")
    }
    assert sigs["no_action"] == "no_action" and sigs["model_refusal"] == "model_refusal"
    assert sigs["no_action"] != sigs["model_refusal"] != sigs["invalid_output"]


def test_provider_failure_and_discards_never_have_a_signature(tmp_path, made) -> None:
    from tests.m10a1_fakes import provider_failure

    with pytest.raises(signature.SignatureError):
        signature.proposal_signature(validated(provider_failure(tmp_path)))
    with pytest.raises(signature.SignatureError):
        signature.proposal_signature(validated(made["pre_agent"]))


def test_a_provider_failure_status_is_refused_even_if_presented_as_completed() -> None:
    from types import SimpleNamespace

    claimed = SimpleNamespace(
        run_id="x", discarded=False, proposal_status=ProposalStatus.PROVIDER_FAILURE
    )
    with pytest.raises(signature.SignatureError, match="provider_failure"):
        signature.proposal_signature(claimed)


# --- partition, V and k ------------------------------------------------------------------------

PARTITIONS = {
    (5,): (Fraction(0), 5),
    (4, 1): (Fraction(8, 25), 7),
    (3, 2): (Fraction(12, 25), 10),
    (3, 1, 1): (Fraction(14, 25), 10),
    (2, 2, 1): (Fraction(16, 25), 10),
    (2, 1, 1, 1): (Fraction(18, 25), 10),
    (1, 1, 1, 1, 1): (Fraction(20, 25), 10),
}


def _signatures(part: tuple[int, ...]) -> list[str]:
    return [f"s{i}" for i, size in enumerate(part) for _ in range(size)]


@pytest.mark.parametrize("part", list(PARTITIONS), ids=lambda p: "/".join(map(str, p)))
def test_every_five_run_partition(part) -> None:
    sigs = _signatures(part)
    v, k = PARTITIONS[part]
    assert signature.partition(sigs) == part
    assert signature.dispersion(sigs) == v
    assert signature.k_for(sigs) == k


def test_the_seven_v_values_match_decision_0031() -> None:
    values = [round(float(v), 2) for v, _ in PARTITIONS.values()]
    assert values == [0.00, 0.32, 0.48, 0.56, 0.64, 0.72, 0.80]


def test_the_k_rule_is_defined_for_exactly_five() -> None:
    with pytest.raises(ValueError):
        signature.k_for(["a"] * 4)


def test_the_variance_report_over_five_real_records(made) -> None:
    records = [validated(made["valid"])] * 4 + [validated(made["no_action"])]
    report = signature.variance_report(records)
    assert report["partition"] == [4, 1] and report["k"] == 7 and report["V_exact"] == "8/25"
