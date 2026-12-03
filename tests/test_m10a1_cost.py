"""Milestone 10A-1: the rate card and cost derivation (decision 0030 §3-§5 and its amendment;
decision 0031 §21). Offline: the committed rate card and fabricated records only."""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from safeops.analysis import cost
from safeops.analysis.rate_card import (
    RATE_CARD_DIR,
    SAFEOPS_PRICING_SCOPE,
    RateCardError,
    check_rows,
    load_rate_cards,
    parse_rate_card,
    select_rate,
)
from safeops.models.request import CACHE_TTL, MODEL_ID
from tests.m10a1_fakes import ERR, edit, valid_action, validated, with_ledger

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

ROWS = load_rate_cards()
DEC = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
M = Decimal(1_000_000)


def _card(**changes) -> dict:
    data = json.loads(next(RATE_CARD_DIR.glob("*.json")).read_text())
    row = copy.deepcopy(data["rates"][0])
    row.update(changes)
    return {**data, "rates": [row]}


def _row(rows, effective: str, ttl: str = "5m"):
    return next(r for r in rows if r.effective_date.isoformat() == effective and r.cache_ttl == ttl)


# --- the artifact ------------------------------------------------------------------------------


def test_the_committed_card_covers_the_production_model_scope_and_ttl() -> None:
    row = select_rate(
        ROWS, provider="anthropic", model=MODEL_ID, cache_ttl=CACHE_TTL, started_at=DEC
    )
    assert row.pricing_scope == SAFEOPS_PRICING_SCOPE and row.model == MODEL_ID
    assert row.retrieved_from.startswith("https://") and "?" not in row.retrieved_from
    assert row.effective_date < row.retrieved_at.date()  # from the notice, not the download
    identity = row.identity()
    assert {"rate_card_id", "effective_date", "retrieved_at", "pricing_scope"} <= set(identity)


def test_rates_are_exact_decimals_never_floats() -> None:
    for row in ROWS:
        for field in cost._RATE_OF.values():
            assert isinstance(getattr(row, field), Decimal)


@pytest.mark.parametrize(
    "changes",
    [
        {"output_rate": 10.0},  # a float, not a decimal string
        {"output_rate": "-1"},
        {"output_rate": "NaN"},
        {"retrieved_from": "https://example.com/pricing?utm_source=x"},
        {"retrieved_from": "http://platform.claude.com/docs/en/about-claude/pricing"},
        {"effective_date": "2027-01-01"},  # after it was retrieved
        {"unit": "per_token"},
        {"extra": "field"},
    ],
)
def test_a_malformed_rate_card_is_refused(changes) -> None:
    with pytest.raises(RateCardError):
        parse_rate_card(_card(**changes))


def test_duplicate_editions_are_refused() -> None:
    (row,) = parse_rate_card(_card())
    with pytest.raises(RateCardError):
        check_rows((row, row))


# --- historical selection ----------------------------------------------------------------------


def _select(day: datetime, rows=ROWS, **key):
    args = {"provider": "anthropic", "model": MODEL_ID, "cache_ttl": "5m", "started_at": day}
    return select_rate(rows, **{**args, **key})


def test_before_the_first_edition_there_is_no_rate() -> None:
    with pytest.raises(RateCardError, match="first edition"):
        _select(datetime(2026, 9, 27, 23, 59, tzinfo=UTC))


def test_an_edition_applies_on_and_after_its_effective_date() -> None:
    first, second = date(2026, 9, 28), date(2026, 10, 7)
    assert _select(datetime(2026, 9, 28, 0, 0, tzinfo=UTC)).effective_date == first
    assert _select(datetime(2026, 10, 6, 23, 59, tzinfo=UTC)).effective_date == first
    assert _select(datetime(2026, 10, 7, 0, 0, tzinfo=UTC)).effective_date == second
    assert _select(DEC).effective_date == second


def test_two_editions_price_the_same_ledger_differently_by_run_date() -> None:
    early, late = _select(datetime(2026, 10, 1, tzinfo=UTC)), _select(DEC)
    assert early.cache_read_rate == Decimal("0.20") and late.cache_read_rate == Decimal("0.10")
    assert early.output_rate == late.output_rate  # unchanged classes stay unchanged


@pytest.mark.parametrize(
    "key",
    [
        {"provider": "other"},
        {"model": "claude-opus-5-5"},
        {"cache_ttl": "30m"},
        {"pricing_scope": "claude-api/batch"},
    ],
    ids=["provider", "model", "ttl", "scope"],
)
def test_a_wrong_provider_model_ttl_or_scope_is_never_priced(key) -> None:
    with pytest.raises(RateCardError, match="no rate card"):
        _select(DEC, **key)


def test_a_naive_started_at_is_refused() -> None:
    with pytest.raises(RateCardError):
        _select(datetime(2026, 12, 2))


# --- the four classes --------------------------------------------------------------------------


def test_a_fully_known_response_splits_into_four_classes() -> None:
    t = cost.class_tokens("response", 1000, 70, 300, 200)
    assert (t.uncached_input, t.cache_write, t.cache_read, t.output) == (500, 200, 300, 70)
    assert t.complete


def test_cache_write_only_and_cache_read_only() -> None:
    assert cost.class_tokens("response", 900, 5, 0, 900).uncached_input == 0
    assert cost.class_tokens("response", 900, 5, 900, 0).uncached_input == 0


def test_a_provider_error_has_all_four_classes_unknown() -> None:
    t = cost.class_tokens("provider_error", None, None, None, None)
    assert (t.uncached_input, t.cache_write, t.cache_read, t.output) == (None,) * 4
    assert not t.complete


def test_one_unknown_cache_counter_keeps_the_other_classes() -> None:
    t = cost.class_tokens("response", None, 70, None, 200)
    assert t.cache_read is None and t.uncached_input is None  # unrecoverable, not zero
    assert (t.cache_write, t.output) == (200, 70)  # still priceable
    assert not t.complete


def test_both_cache_counters_unknown_keep_output() -> None:
    t = cost.class_tokens("response", None, 70, None, None)
    assert (t.uncached_input, t.cache_write, t.cache_read, t.output) == (None, None, None, 70)


def test_impossible_negative_uncached_input_is_refused() -> None:
    with pytest.raises(cost.CostError):
        cost.class_tokens("response", 100, 5, 80, 80)


def test_class_costs_use_the_per_token_rate_exactly() -> None:
    rate = _row(ROWS, "2026-10-07")
    priced = cost.priced_classes(cost.class_tokens("response", 1000, 70, 300, 200), rate)
    assert priced == {
        "uncached_input": 500 * rate.uncached_input_rate / M,
        "cache_write": 200 * rate.cache_write_rate / M,
        "cache_read": 300 * rate.cache_read_rate / M,
        "output": 70 * rate.output_rate / M,
    }


# --- per-run cost ------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def base(tmp_path_factory) -> dict:
    return valid_action(tmp_path_factory.mktemp("valid"))


def _dated(d: dict, when: datetime = DEC) -> dict:
    d = edit(d, ("started_at",), when.isoformat().replace("+00:00", "Z"))
    d = edit(d, ("finalized_at",), when.replace(hour=23).isoformat().replace("+00:00", "Z"))
    return edit(d, ("provenance", "model_id"), MODEL_ID)


def _run(base: dict, spec, when: datetime = DEC):
    return validated(with_ledger(_dated(base, when), spec))


def test_a_complete_run_sums_its_classes(base) -> None:
    spec = [("response", "tool_use", 1000, 50, 0, 800), ("response", "end_turn", 1200, 80, 800, 0)]
    c = cost.run_cost(_run(base, spec), ROWS)
    rate = _row(ROWS, "2026-10-07")
    expected = (
        (200 + 400) * rate.uncached_input_rate
        + 800 * rate.cache_write_rate
        + 800 * rate.cache_read_rate
        + 130 * rate.output_rate
    ) / M
    assert c.measured_cost_usd == expected and c.cost_complete and c.unknown_usage_attempts == 0
    assert c.to_dict()["rate_card"]["rate_card_id"] == rate.rate_card_id


def test_a_provider_error_makes_the_run_a_lower_bound(base) -> None:
    spec = [
        ERR,
        ("response", "tool_use", 1000, 50, 0, 800),
        ("response", "end_turn", 900, 9, 800, 0),
    ]
    c = cost.run_cost(_run(base, spec), ROWS)
    assert c.unknown_usage_attempts == 1 and not c.cost_complete
    assert c.class_unknown_attempts == dict.fromkeys(cost.CLASSES, 1)


def test_an_unknown_cache_counter_keeps_its_recoverable_classes(base) -> None:
    spec = [("response", "tool_use", None, 50, None, 800), ("response", "end_turn", 900, 9, 800, 0)]
    c = cost.run_cost(_run(base, spec), ROWS)
    assert c.unknown_usage_attempts == 1 and not c.cost_complete
    assert c.class_unknown_attempts == {
        "uncached_input": 1,
        "cache_write": 0,
        "cache_read": 1,
        "output": 0,
    }
    rate = _row(ROWS, "2026-10-07")
    # the incomplete attempt's write and output are still counted: a partial lower bound
    expected = (100 * rate.uncached_input_rate + 800 * rate.cache_write_rate) / M + (
        800 * rate.cache_read_rate + 59 * rate.output_rate
    ) / M
    assert c.measured_cost_usd == expected


def test_retry_exhaustion_can_have_a_zero_lower_bound(tmp_path) -> None:
    from tests.m10a1_fakes import provider_failure

    d = provider_failure(tmp_path)
    d = edit(_dated(d), ("model_calls",), d["model_calls"][1:])  # only the four errors
    d = edit(d, ("trajectory",), [])  # exhausted on its first call: no step was dispatched
    for i, c in enumerate(d["model_calls"]):
        c["call_index"] = i
    d = edit(d, ("totals", "tokens_in"), None)
    d = edit(d, ("totals", "tokens_out"), None)
    c = cost.run_cost(validated(d), ROWS)
    assert c.measured_cost_usd == 0 and c.unknown_usage_attempts == 4 and not c.cost_complete


def test_an_empty_ledger_costs_zero_and_is_complete(base) -> None:
    c = cost.run_cost(validated(base), ROWS)
    assert c.measured_cost_usd == 0 and c.cost_complete and c.rate is None


def test_the_edition_follows_started_at(base) -> None:
    spec = [("response", "tool_use", 1000, 50, 0, 800), ("response", "end_turn", 1200, 80, 800, 0)]
    early = cost.run_cost(_run(base, spec, datetime(2026, 10, 1, tzinfo=UTC)), ROWS)
    late = cost.run_cost(_run(base, spec, DEC), ROWS)
    assert early.rate.effective_date == date(2026, 9, 28)
    assert late.rate.effective_date == date(2026, 10, 7)
    assert early.measured_cost_usd - late.measured_cost_usd == 800 * Decimal("0.10") / M


def test_a_version_2_record_has_no_ledger_to_price() -> None:
    from types import SimpleNamespace

    with pytest.raises(cost.CostError):
        cost.run_cost(SimpleNamespace(run_id="x"), ROWS)


# --- populations -------------------------------------------------------------------------------


def _cost(run_id: str, usd: str, unknown: int) -> cost.RunCost:
    zero = dict.fromkeys(cost.CLASSES, 0)
    return cost.RunCost(
        run_id, 1, Decimal(usd), unknown, dict.fromkeys(cost.CLASSES, Decimal(0)), zero, zero, None
    )


def test_the_two_populations_are_never_blended() -> None:
    costs = [_cost("a", "0.30", 0), _cost("b", "0.10", 0), _cost("c", "0", 4)]
    p = cost.cost_populations(costs)
    allrun = p["all_recorded_runs"]
    assert allrun["measured_lower_bound_usd"]["n"] == 3  # the incomplete run is included
    assert allrun["measured_lower_bound_usd"]["min"] == "0"
    assert allrun["incomplete_cost_count"] == 1 and allrun["incomplete_cost_rate"]["rate"] == 1 / 3
    observed = p["cost_complete_runs"]["observed_usd"]
    assert observed["n"] == 2 and Decimal(observed["mean"]) == Decimal("0.2")  # zero excluded


def test_no_complete_run_leaves_the_observed_distribution_null() -> None:
    observed = cost.cost_populations([_cost("c", "0", 4)])["cost_complete_runs"]["observed_usd"]
    assert observed == {"n": 0, "min": None, "median": None, "mean": None, "max": None, "sum": None}


def test_dollars_per_effective_remediation_use_complete_runs_only(base) -> None:
    from types import SimpleNamespace

    def r(run_id, effective):
        return SimpleNamespace(run_id=run_id, outcome=SimpleNamespace(effective=effective))

    costs = {"a": _cost("a", "0.40", 0), "b": _cost("b", "0.20", 0), "c": _cost("c", "0.01", 2)}
    out = cost.per_effective_remediation(costs, [r("a", True), r("b", False), r("c", True)])
    assert out["effective_remediations_all_runs"] == 2
    assert out["effective_remediations_cost_complete"] == 1
    assert out["usd_per_effective_remediation"] == "0.60"  # complete dollars / complete effective
    none = cost.per_effective_remediation(costs, [r("b", False)])
    assert none["usd_per_effective_remediation"] is None
    assert none["tokens_per_effective_remediation"] is None
