"""Milestone 9B-1: the run-record consequences of decision 0027 §4 (CF3), the provider-latency
nesting (CF1) and the operator-abort lifecycle (CF5), before the investigation loop exists.

Every rule is tested in both directions: an impossible record is refused, and the legitimate
record of every lifecycle path the rule could touch still validates. A wrong validator is
worse than none: it would refuse real campaign records.
"""

from __future__ import annotations

import copy
import json

import pytest

from safeops.agent.output import MAX_STEPS, AgentOutput, Termination
from safeops.experiment.runner import PostAgentDiscard
from safeops.experiment.schema import LATENCY_ROUNDING_S, validate_record_json
from safeops.tools.canonical import result_digest
from tests.test_m5_records import (
    STEP,
    UNIT,
    Agent,
    _check,
    _records,
    _runner,
    _set,
    steps_at_limit,
)
from tests.test_m9a_records import (
    V2_FILES,
    _rejects,
    after_tool,
    agent_outcome,
    call,
    err,
    provider_failed,
    with_calls,
)


@pytest.fixture
def good(tmp_path) -> dict:
    """test_m9a_records' fabricated completed version-3 run (one step, valid_action)."""
    _runner(tmp_path / "good").run(UNIT)
    (rec,) = _records(tmp_path / "good")
    return rec


LIMIT = "step_limit ends after exactly 15 trajectory steps"
PLUS_ONE = "at least one more attempt than steps"


def tools(n: int, start: int = 0) -> list[dict]:
    return [call(i, stop="tool_use") for i in range(start, start + n)]


def limited(base: dict) -> dict:
    """A step_limit outcome: 15 dispatched steps (agent_outcome builds them)."""
    rec = agent_outcome(base, "step_limit")
    assert [s["step"] for s in rec["trajectory"]] == list(range(1, MAX_STEPS + 1))
    return rec


def with_steps(rec: dict, n: int) -> dict:
    return _set(rec, ("trajectory",), [{**STEP.to_record(), "step": i} for i in range(1, n + 1)])


def crashed(tmp_path) -> dict:
    """Case C (the 9A review amendment): the agent stage raised, so no trajectory."""
    r = _runner(tmp_path / "crash", agent=Agent(raises=RuntimeError("non-transient: 401")))
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    (rec,) = _records(tmp_path / "crash")
    assert rec["trajectory"] is None and rec["discard_reason"]["stage"] == "agent"
    return rec


def parse_discard(tmp_path, steps: int = 1) -> dict:
    """A trajectory, then a discard at parse: no proposal_status, so no stop-reason route
    applies and only the counting rules judge the ledger."""
    from tests.test_m8_routing import _runner as routed

    r = routed(tmp_path / "parse", AgentOutput(Termination.ANSWER, "{}", 2), [STEP])
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    (rec,) = _records(tmp_path / "parse")
    assert rec["discard_reason"]["stage"] == "parse" and rec["proposal_status"] is None
    return with_steps(rec, steps)


# --- MAX_STEPS lives in one neutral place -------------------------------------------------------


def test_max_steps_is_the_one_neutral_constant_the_schema_uses() -> None:
    from safeops.agent import output
    from safeops.experiment import schema

    assert output.MAX_STEPS == 15 and output.MAX_PROVIDER_ATTEMPTS == 4
    assert schema.MAX_STEPS is output.MAX_STEPS  # imported, not redefined
    assert schema.MAX_PROVIDER_ATTEMPTS is output.MAX_PROVIDER_ATTEMPTS


# --- CF3, rule 1: step_limit => exactly 15 trajectory steps (0027 §4) ---------------------------


def test_step_limit_with_exactly_fifteen_steps_validates(good) -> None:
    rec = limited(good)
    _check(rec)  # a fabricated agent: no provider attempt, the count still holds
    _check(with_calls(rec, [*tools(MAX_STEPS), call(MAX_STEPS, stop="tool_use")]))


@pytest.mark.parametrize("n", [0, 1, 14])
def test_step_limit_with_fewer_than_fifteen_steps_is_rejected(good, n) -> None:
    rec = with_steps(limited(good), n)
    _rejects(rec, LIMIT)
    _rejects(with_calls(rec, [*tools(n + 1)]), LIMIT)  # whatever the ledger says


@pytest.mark.parametrize("n", [16, 20])
def test_step_limit_with_more_than_fifteen_steps_is_rejected(good, n) -> None:
    """The 16th request is never dispatched, so it is never a step."""
    rec = with_steps(limited(good), n)
    _rejects(rec, LIMIT)
    _rejects(with_calls(rec, [*tools(n + 1)]), LIMIT)


def test_the_exact_count_rule_is_only_step_limits(good) -> None:
    for status in ("no_action", "invalid_output", "model_refusal"):
        rec = agent_outcome(good, status)
        if status == "no_action":
            rec = _set(rec, ("proposal",), {**good["proposal"], "recommended_action": None})
        _check(with_steps(rec, 3))
        _check(with_steps(rec, MAX_STEPS))


def test_the_stored_step_count_still_agrees_with_the_trajectory(good, tmp_path) -> None:
    """There is no separate stored trajectory_steps field: the count is the trajectory's
    length, numbered 1..n (version 1), and the loop's declared count is checked against the
    recorded trajectory at stage parse (runner, TrajectoryCountMismatch)."""
    rec = limited(good)
    rec = _set(rec, ("trajectory", 14, "step"), 16)  # 15 steps, but numbered 1..14, 16
    _rejects(rec, "numbered 1..n")
    from tests.test_m8_routing import _runner as routed

    out = AgentOutput(Termination.STEP_LIMIT, None, MAX_STEPS)
    r = routed(tmp_path / "count", out, steps_at_limit()[:-1])  # 14, numbered 1..14
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    (rec,) = _records(tmp_path / "count")
    assert rec["discard_reason"]["stage"] == "parse"
    assert "declared 15 trajectory steps, the loop recorded 14" in rec["discard_reason"]["error"]


def test_versions_1_and_2_have_no_exact_count_rule() -> None:
    (raw,) = [r for r in (json.loads(p.read_text()) for p in V2_FILES) if not r["discarded"]]
    rec = copy.deepcopy(raw)
    for key in ("proposal", "feature_vector", "shadow_gates", "gate", "execution"):
        rec[key] = None
    rec.update(proposal_status="step_limit", action_attempted=False, in_cohort_g=False)
    rec["outcome"]["category"] = None
    assert len(rec["trajectory"]) != MAX_STEPS
    validate_record_json(json.dumps(rec))


# --- CF3, rule 2: at least one more provider attempt than steps (0027 §4) -----------------------


def test_zero_steps_one_call_validates(good) -> None:
    refused = _set(agent_outcome(good, "model_refusal"), ("trajectory",), [])
    _check(with_calls(refused, [call(0, stop="refusal", category=None)]))


def test_one_step_two_calls_is_the_exact_minimum(good) -> None:
    _check(with_calls(good, after_tool(call(0))))


def test_retries_add_attempts_and_still_validate(good) -> None:
    _check(with_calls(good, [*tools(1), err(1), err(2), call(3)]))
    _check(with_calls(good, [err(0), err(1), *tools(1, 2), err(3), call(4)]))


def test_one_call_one_step_is_rejected(good, tmp_path) -> None:
    rec = parse_discard(tmp_path)
    _check(with_calls(rec, [*tools(2)]))  # one more call than steps: legal
    _rejects(with_calls(rec, tools(1)), PLUS_ONE)


def test_fifteen_calls_fifteen_steps_is_rejected_sixteen_accepted(good) -> None:
    """The step_limit case every other rule accepts: the last response is tool_use and steps
    don't exceed tool requests. Only the +1 rule sees the missing 16th request."""
    rec = limited(good)
    _rejects(with_calls(rec, tools(MAX_STEPS)), PLUS_ONE)
    _check(with_calls(rec, tools(MAX_STEPS + 1)))


def test_an_unknown_tool_rejected_before_dispatch_adds_a_call_not_a_step(good) -> None:
    rejected, dispatched = call(0, stop="tool_use"), call(1, stop="tool_use")
    _check(with_calls(good, [rejected, dispatched, call(2)]))  # 3 calls, 1 step


def test_a_dispatched_call_with_invalid_arguments_is_a_step(good) -> None:
    """0027 §14.2 amendment: a known tool with bad arguments is dispatched, returns
    invalid_argument, consumes its step; the next response still makes the extra call."""
    result = {
        "status": "error",
        "error": {"kind": "invalid_argument", "message": "PodsArgs: bad namespace"},
    }
    rec = _set(good, ("trajectory", 0, "args"), {"namespace": "Not_A_Label"})
    rec = _set(rec, ("trajectory", 0, "result"), result)
    rec = _set(rec, ("trajectory", 0, "result_digest"), result_digest(result))
    _check(with_calls(rec, after_tool(call(0))))
    _rejects(with_calls(rec, tools(1)), "ends on a response with")


def test_retry_exhaustion_with_and_without_steps_validates(good) -> None:
    exhausted = [err(0), err(1), err(2), err(3)]
    _check(with_calls(provider_failed(good, steps=False), exhausted))  # 4 calls, 0 steps
    one_step = provider_failed(good)
    _check(with_calls(one_step, [*tools(1), *(err(i) for i in range(1, 5))]))  # 5 calls, 1 step
    two_steps = with_steps(one_step, 2)
    _check(with_calls(two_steps, [*tools(2), *(err(i) for i in range(2, 6))]))  # 6 for 2


def test_a_non_transient_error_after_steps_is_case_c_and_validates(tmp_path) -> None:
    """A non-transient error makes investigate raise, so the trajectory never lands: Case C.
    Two dispatched tools and the failed third attempt: three calls, no trajectory."""
    rec = crashed(tmp_path)
    _check(with_calls(rec, [*tools(2), err(2)]))


def test_case_c_is_untouched_even_when_calls_equal_dispatched_tools(tmp_path) -> None:
    """A raise between a dispatched tool and the next provider call: as many calls as tools
    were dispatched. Legal only because the trajectory never landed; the +1 rule's premise is
    a returned trajectory."""
    rec = crashed(tmp_path)
    _check(with_calls(rec, tools(1)))
    _check(with_calls(rec, tools(MAX_STEPS)))


@pytest.mark.parametrize("path", V2_FILES, ids=lambda p: p.stem)
def test_versions_1_and_2_have_no_ledger_rule(path) -> None:
    raw = json.loads(path.read_text())
    assert "model_calls" not in raw
    validate_record_json(path.read_text())


# --- CF1: provider latency lies inside agent_seconds (0026 §6.2, 9B-1 amendment) -----------------


def test_provider_latency_fits_inside_agent_seconds(good) -> None:
    calls = after_tool(call(0, latency_ms=951.0))  # 1.902 s of provider time
    rec = with_calls(good, calls)
    _check(_set(rec, ("totals", "agent_seconds"), 2.0))
    _check(_set(rec, ("totals", "agent_seconds"), 1.902))  # exactly equal
    _check(_set(rec, ("totals", "agent_seconds"), 1.902 - LATENCY_ROUNDING_S / 2))  # rounding
    _rejects(_set(rec, ("totals", "agent_seconds"), 1.9), "more than agent_seconds")
    _rejects(_set(rec, ("totals", "agent_seconds"), 0.0), "more than agent_seconds")


def test_failed_attempts_count_toward_the_nesting(good) -> None:
    calls = [err(0), *tools(1, 1), call(2)]  # 30 s + 0.951 + 0.951
    rec = with_calls(good, calls)
    _check(_set(rec, ("totals", "agent_seconds"), 32.0))
    _rejects(_set(rec, ("totals", "agent_seconds"), 31.0), "more than agent_seconds")


def test_the_nesting_is_vacuous_while_agent_seconds_is_null(good) -> None:
    rec = with_calls(good, after_tool(call(0, latency_ms=10_000_000.0)))
    assert rec["totals"]["agent_seconds"] is None
    _check(rec)


def test_the_tolerance_is_only_float_rounding() -> None:
    assert 0 < LATENCY_ROUNDING_S <= 1e-6


# --- CF5: a pre-R2 operator abort writes no record (owner decision, 2026-11-30) -----------------


def test_an_abort_at_the_agent_stage_writes_no_record(tmp_path) -> None:
    r = _runner(tmp_path, agent=Agent(raises=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        r.run(UNIT)
    assert _records(tmp_path) == []


def test_an_operator_abort_record_with_a_ledger_and_no_trajectory_is_refused(tmp_path) -> None:
    """The validator side of the same contract: operator_abort exists only under R2."""
    rec = crashed(tmp_path)
    aborted = _set(rec, ("discard_reason", "cause"), "operator_abort")
    _rejects(with_calls(aborted, [*tools(1), err(1)]), "only under R2")
    _check(with_calls(rec, [*tools(1), err(1)]))  # the infrastructure_failure Case C is fine
