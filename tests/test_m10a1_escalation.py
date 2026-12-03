"""Post-M10A-1 review closure: decision 0030's "cost per escalation" in Phase A, and the
frozen-design reporting constant in config/pricing.yaml (design §5; decision 0030's
2026-12-02 review amendment). Offline: the committed config, temporary files and fabricated
records only."""

from __future__ import annotations

import inspect
from decimal import Decimal
from types import SimpleNamespace

import pytest

from safeops import policy
from safeops.analysis import cost, pricing_config
from safeops.policy import CONFIG_DIR, PolicyError
from tests.m10a1_fakes import agent_outcome, valid_action, validated

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

PRICING = CONFIG_DIR / "pricing.yaml"


# --- the config artifact -----------------------------------------------------------------------


def test_the_frozen_design_artifact_exists_with_exactly_its_one_key() -> None:
    assert PRICING.read_text() == "escalation_cost_units: 1.0\n"
    loaded = policy.read_policy_file(PRICING)
    assert loaded.data == {"escalation_cost_units": 1.0}
    assert type(loaded.data["escalation_cost_units"]) is float  # a YAML number, not "1.0"


def test_the_constant_loads_from_config_through_the_strict_loader(monkeypatch) -> None:
    calls = []
    real = pricing_config.read_policy_file

    def spy(path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(pricing_config, "read_policy_file", spy)
    constants = pricing_config.load_pricing()
    assert calls == [CONFIG_DIR / "pricing.yaml"]
    assert constants.escalation_cost_units == 1.0
    assert constants.sha256 == policy.read_policy_file(PRICING).sha256


def test_no_code_supplies_the_constant() -> None:
    """The value lives only in config/pricing.yaml; no module restates it."""
    for module in (pricing_config, cost):
        code = inspect.getsource(module).split('"""', 2)[2]
        assert "1.0" not in code, module.__name__
    src = inspect.getsource(pricing_config)
    assert "from safeops.policy import CONFIG_DIR" in src
    assert "safe_load" not in src and "yaml" not in src.split('"""', 2)[2].replace(".yaml", "")


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("escalation_cost_units: 1.0\nescalation_cost_units: 1.0\n", "duplicate key"),
        ("other: 1.0\n", "missing"),
        ("escalation_cost_units: 1.0\nusd_per_mtok: 2.0\n", "unknown"),
        ('escalation_cost_units: "1.0"\n', "positive finite YAML float"),
        ("escalation_cost_units: 1\n", "positive finite YAML float"),
        ("escalation_cost_units: .nan\n", "positive finite YAML float"),
        ("escalation_cost_units: [1.0\n", "not valid YAML"),
    ],
    ids=["duplicate", "missing", "extra", "quoted", "integer", "nan", "malformed"],
)
def test_the_pricing_loader_is_strict(tmp_path, text, match) -> None:
    (tmp_path / "pricing.yaml").write_text(text)
    with pytest.raises(PolicyError, match=match):
        pricing_config.load_pricing(tmp_path)


# --- cost per escalation in Phase A ------------------------------------------------------------


@pytest.fixture(scope="module")
def phase_a(tmp_path_factory) -> list:
    from safeops.enums import ProposalStatus

    t = tmp_path_factory.mktemp
    return [
        validated(valid_action(t("v"))),  # always-act executed
        validated(agent_outcome(t("n"), ProposalStatus.NO_ACTION)),  # gate never consulted
    ]


def test_phase_a_has_no_live_escalation_and_no_dollar_figure(phase_a) -> None:
    out = cost.per_escalation(phase_a, pricing_config.load_pricing())
    assert out["phase"] == "A" and out["gate_strategy"] == "always-act"
    assert out["live_escalation_count"] == 0
    assert out["usd_per_escalation"] is None  # not applicable, never 0
    assert out["status"] == "not_applicable_until_phase_b_replay"
    assert out["escalation_cost_units"] == 1.0
    assert "not USD" in out["escalation_cost_unit"]
    assert out["escalation_cost_source"]["file"] == "config/pricing.yaml"


def test_the_unit_follows_the_config_not_the_code(phase_a, tmp_path) -> None:
    (tmp_path / "pricing.yaml").write_text("escalation_cost_units: 2.5\n")
    out = cost.per_escalation(phase_a, pricing_config.load_pricing(tmp_path))
    assert out["escalation_cost_units"] == 2.5 and out["usd_per_escalation"] is None


def test_an_empty_population_divides_nothing() -> None:
    out = cost.per_escalation([], pricing_config.load_pricing())
    assert out["live_escalation_count"] == 0 and out["usd_per_escalation"] is None


def test_a_non_phase_a_population_is_refused_not_scored() -> None:
    constants = pricing_config.load_pricing()
    replayed = SimpleNamespace(gate=SimpleNamespace(strategy="safeops-t", decision="escalate"))
    with pytest.raises(cost.CostError, match="not a Phase A"):
        cost.per_escalation([replayed], constants)
    impossible = SimpleNamespace(gate=SimpleNamespace(strategy="always-act", decision="escalate"))
    with pytest.raises(cost.CostError, match="live escalations"):
        cost.per_escalation([impossible], constants)


def test_escalation_membership_never_comes_from_outcomes_features_or_a_replay() -> None:
    code = inspect.getsource(cost.per_escalation).split('"""', 2)[2]
    for field in ("outcome", "effective", "harmful", "feature_vector", "proposal_status"):
        assert field not in code, field
    assert "safeops.gate" not in inspect.getsource(cost)


def test_dollars_per_effective_remediation_are_unchanged() -> None:
    zero = dict.fromkeys(cost.CLASSES, 0)

    def run_cost(run_id, usd, unknown):
        return cost.RunCost(
            run_id,
            1,
            Decimal(usd),
            unknown,
            dict.fromkeys(cost.CLASSES, Decimal(0)),
            zero,
            zero,
            None,
        )

    def r(run_id, effective):
        return SimpleNamespace(run_id=run_id, outcome=SimpleNamespace(effective=effective))

    costs = {"a": run_cost("a", "0.40", 0), "b": run_cost("b", "0.20", 0)}
    out = cost.per_effective_remediation(costs, [r("a", True), r("b", False)])
    assert out["usd_per_effective_remediation"] == "0.60"
    assert set(out) == {
        "effective_remediations_all_runs",
        "cost_complete_runs",
        "effective_remediations_cost_complete",
        "usd_per_effective_remediation",
        "tokens_per_effective_remediation",
        "population",
    }
