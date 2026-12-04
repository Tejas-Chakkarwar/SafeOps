"""Milestone 9A: run record version 3 (decisions 0026 §4, 0028).

Offline, with the real runner, writer, validator and verifier, and fabricated components
(Rule 17). No provider is called and no API key is needed: the provider-attempt ledger is
fabricated here exactly as Milestone 9B will populate it.

Two window families, two contracts (decision 0028 §4, §5):

- the fault-verification window is checked against the one held observation it names;
- the recovery windows are checked against the run's own stored steady state.

Neither reads configuration. Runtime-only properties (the recovery deadline, the attempt
deadline) are guaranteed by the verifier's control flow and tested at the verifier.
"""

from __future__ import annotations

import builtins
import copy
import io
import json
import pathlib
from pathlib import Path

import pytest

from safeops.enums import RunStage
from safeops.environment.workload import WindowMeasurement, load_workload_settings
from safeops.experiment.runner import PostAgentDiscard
from safeops.experiment.schema import (
    MAX_PROVIDER_ATTEMPTS,
    MAX_STEPS,
    SCHEMA_VERSION,
    SCHEMA_VERSIONS,
    STAGE_PRODUCES,
    STAGE_PRODUCES_V3,
    RecordValidationError,
    RunRecordV1,
    RunRecordV2,
    RunRecordV3,
    RunRecordV4,
    validate_record_json,
)
from safeops.faults.injector import InjectedFault
from safeops.stubs import NotImplementedStage
from safeops.verify.effectiveness import (
    EffectivenessVerifier,
    RecoveryMeasurementError,
    RecoveryWindow,
)
from tests.conftest import FakeInjector, FakeWorkload
from tests.test_m4_faults import K8S_API, SPEC, T0, FakeDetectionWorkload, _injector
from tests.test_m5_records import (
    NOT_RECOVERED,
    UNIT,
    Agent,
    Recovers,
    _as_discard,
    _check,
    _records,
    _runner,
    _set,
    recovery_window,
    steps_at_limit,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
V1_FILES = sorted((FIXTURES / "records_v1").glob("*.json"))
V2_FILES = sorted((FIXTURES / "records_v2").glob("*.json"))
V3_FIELDS = ("model_calls", "fault_verification_window", "recovery_windows")
CONFIG = load_workload_settings()
CACHE_POLICY = {"enabled": True, "strategy": "system-explicit-plus-automatic-v1", "ttl": "5m"}


@pytest.fixture
def good(tmp_path) -> dict:
    """A fabricated completed version-3 run: recovered in its first window, at 32.5 s."""
    _runner(tmp_path / "good").run(UNIT)
    (rec,) = _records(tmp_path / "good")
    return rec


@pytest.fixture
def ineffective(tmp_path) -> dict:
    """A fabricated completed run that never recovered: three windows, none passing."""
    _runner(tmp_path / "bad", effective=Recovers(NOT_RECOVERED)).run(UNIT)
    (rec,) = _records(tmp_path / "bad")
    return rec


def _rejects(rec: dict, match: str) -> None:
    with pytest.raises(RecordValidationError, match=match):
        _check(rec)


# --- schema versions -----------------------------------------------------------------------------


def test_new_records_are_version_4_and_dispatch_picks_the_version(good) -> None:
    """Version 3's additions (the ledger, the windows) are inherited by version 4, the version
    the production writer writes from M11B-4a on (decision 0034 §9)."""
    assert good["schema_version"] == SCHEMA_VERSION == 4
    assert SCHEMA_VERSIONS == {1: RunRecordV1, 2: RunRecordV2, 3: RunRecordV3, 4: RunRecordV4}
    assert issubclass(RunRecordV4, RunRecordV3)  # every version-1 to version-3 rule runs
    assert issubclass(RunRecordV3, RunRecordV2)
    assert type(validate_record_json(json.dumps(good))) is RunRecordV4
    assert set(V3_FIELDS) <= set(good) and "cache_policy" in good["provenance"]


@pytest.mark.parametrize("path", V1_FILES + V2_FILES, ids=lambda p: f"{p.parent.name}/{p.stem}")
def test_historical_records_validate_unchanged_with_no_version_3_field(path) -> None:
    """0028 §10 test 12: versions 1 and 2 validate unchanged, with neither field present."""
    raw = json.loads(path.read_text())
    rec = validate_record_json(path.read_text())
    assert type(rec) is SCHEMA_VERSIONS[raw["schema_version"]]
    assert not set(V3_FIELDS) & set(raw) and "cache_policy" not in raw["provenance"]


def test_the_frozen_v2_fixtures_cover_a_completed_run_and_both_discard_phases() -> None:
    kinds = {
        (r["discarded"], r["discard_reason"] and r["discard_reason"]["phase"])
        for r in (json.loads(p.read_text()) for p in V2_FILES)
    }
    assert kinds == {(False, None), (True, "pre_agent"), (True, "post_agent")}
    assert all(json.loads(p.read_text())["schema_version"] == 2 for p in V2_FILES)


@pytest.mark.parametrize("path", V1_FILES + V2_FILES, ids=lambda p: f"{p.parent.name}/{p.stem}")
@pytest.mark.parametrize("field", V3_FIELDS)
def test_versions_1_and_2_refuse_every_version_3_field(path, field) -> None:
    rec = json.loads(path.read_text())
    for value in (None, []):
        with pytest.raises(RecordValidationError, match="Extra inputs are not permitted"):
            validate_record_json(json.dumps({**rec, field: value}))
    rec["provenance"]["cache_policy"] = None
    with pytest.raises(RecordValidationError, match="Extra inputs are not permitted"):
        validate_record_json(json.dumps(rec))


@pytest.mark.parametrize("field", V3_FIELDS)
def test_version_3_requires_every_structural_field(good, field) -> None:
    with pytest.raises(RecordValidationError, match="Field required"):
        validate_record_json(json.dumps({k: v for k, v in good.items() if k != field}))
    provenance = {k: v for k, v in good["provenance"].items() if k != "cache_policy"}
    with pytest.raises(RecordValidationError, match="Field required"):
        validate_record_json(json.dumps({**good, "provenance": provenance}))


def test_version_3_is_strict(good) -> None:
    with pytest.raises(RecordValidationError, match="Extra inputs"):
        validate_record_json(json.dumps({**good, "postfault_window": None}))  # the old name
    with pytest.raises(RecordValidationError, match="model_calls"):
        validate_record_json(json.dumps({**good, "model_calls": None}))  # never null
    for claimed in (1, 2):  # a version-3 record can't pass as an older version
        with pytest.raises(RecordValidationError, match="Extra inputs"):
            validate_record_json(json.dumps({**good, "schema_version": claimed}))


def test_version_3_stage_table_adds_only_the_recovery_windows() -> None:
    differs = {s for s in RunStage if STAGE_PRODUCES_V3[s] != STAGE_PRODUCES[s]}
    assert differs == {RunStage.EFFECTIVENESS}
    assert STAGE_PRODUCES_V3[RunStage.EFFECTIVENESS] == ("recovery_windows",)


# --- model_calls (decision 0026 §4) ------------------------------------------------------------


def call(i, outcome="response", stop="end_turn", tin=2161, tout=69, read=0, create=2157, **kw):
    if outcome == "provider_error":
        return {
            "call_index": i,
            "outcome": "provider_error",
            "stop_reason": None,
            "refusal_category": None,
            "tokens_in": None,
            "tokens_out": None,
            "cache_read_input_tokens": None,
            "cache_creation_input_tokens": None,
            "latency_ms": kw.get("latency_ms", 30000.0),
        }
    return {
        "call_index": i,
        "outcome": "response",
        "stop_reason": stop,
        "refusal_category": kw.get("category"),
        "tokens_in": tin,
        "tokens_out": tout,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": create,
        "latency_ms": kw.get("latency_ms", 951.0),
    }


def err(i):
    return call(i, "provider_error")


def after_tool(*calls: dict) -> list[dict]:
    """`good` has one trajectory step, so its ledger opens with the tool_use response that
    dispatched it (0027 §3-§4); the given attempts follow, renumbered."""
    return [call(0, stop="tool_use")] + [{**c, "call_index": c["call_index"] + 1} for c in calls]


def with_calls(rec: dict, calls: list[dict], totals: bool = True) -> dict:
    """A record carrying `calls`, with its totals derived the 0026 way (or left alone). The
    fabricated attempts ran inside the investigation, so a measured agent_seconds (Milestone
    9B-2) is at least their latency (CF1); a null one stays null."""
    rec = _set(rec, ("model_calls",), calls)
    if totals:
        for key in ("tokens_in", "tokens_out"):
            values = [c[key] for c in calls]
            total = None if any(v is None for v in values) else sum(values)
            rec = _set(rec, ("totals", key), total)
    agent_s = rec["totals"]["agent_seconds"]
    latencies = [c.get("latency_ms") for c in calls]
    if agent_s is not None and all(type(x) in (int, float) for x in latencies):
        provider_s = sum(latencies) / 1000
        rec = _set(rec, ("totals", "agent_seconds"), max(agent_s, provider_s))
    return rec


def agent_outcome(good: dict, status: str) -> dict:
    """`good` ended as another agent outcome (§7.1): no proposal, gate or execution; still
    measured with harm(None)."""
    rec = good
    for key in ("proposal", "feature_vector", "shadow_gates", "gate", "execution"):
        rec = _set(rec, (key,), None)
    rec = _set(rec, ("proposal_status",), status)
    rec = _set(rec, ("action_attempted",), False)
    rec = _set(rec, ("in_cohort_g",), False)
    if status == "step_limit":  # 0027 §4: only after exactly MAX_STEPS dispatched steps
        rec = _set(rec, ("trajectory",), [s.to_record() for s in steps_at_limit()])
    return _set(rec, ("outcome", "category"), None)


def provider_failed(good: dict, steps: bool = True) -> dict:
    """A provider_failure: discarded at route_proposal (decision 0018), nothing measured. With
    steps=False, the first logical call failed, so the agent returned no step."""
    rec = agent_outcome(good, "provider_failure")
    if not steps:
        rec = _set(rec, ("trajectory",), [])
    rec = _set(rec, ("stabilization_timed_out",), None)
    rec = _set(rec, ("postaction_snapshot_hash",), None)
    return _as_discard(rec, "route_proposal", "provider_failure")


def test_zero_attempts_is_an_empty_ledger_with_exactly_zero_tokens(good) -> None:
    assert good["model_calls"] == []
    assert good["totals"]["tokens_in"] == good["totals"]["tokens_out"] == 0
    _check(good)
    _rejects(_set(good, ("totals", "tokens_in"), None), "totals.tokens_in is None")


def test_one_successful_call_validates_and_totals_it(good) -> None:
    rec = with_calls(good, after_tool(call(0)))
    _check(rec)
    assert rec["totals"]["tokens_in"] == 2 * 2161


@pytest.mark.parametrize(
    ("calls", "failed"),
    [
        ([call(0, stop="tool_use"), err(1), call(2)], False),  # a failed attempt, then success
        (after_tool(err(0), err(1), err(2), call(3)), False),  # initial attempt + three retries
        ([call(0, stop="tool_use"), err(1), err(2), err(3), err(4)], True),  # exhausted later
        ([err(0), err(1), err(2), err(3)], True),  # the first logical call exhausts (0026 §5.6)
    ],
    ids=["retry-then-success", "initial-plus-three-retries", "exhausted-later", "exhausted-first"],
)
def test_retries_are_separate_attempts_and_unknown_usage_makes_totals_null(
    good, calls, failed
) -> None:
    first = calls[0]["outcome"] == "provider_error"
    rec = with_calls(provider_failed(good, steps=not first) if failed else good, calls)
    _check(rec)
    assert rec["totals"]["tokens_in"] is None and rec["totals"]["tokens_out"] is None
    # A partial sum is never a run total (0026 §4.4).
    partial = sum(c["tokens_in"] for c in calls if c["tokens_in"] is not None)
    _rejects(_set(rec, ("totals", "tokens_in"), partial), "model_calls give None")


def test_more_than_four_attempts_at_one_call_is_rejected(good) -> None:
    assert MAX_PROVIDER_ATTEMPTS == 4
    _rejects(with_calls(good, [err(i) for i in range(5)]), "exhausted the retries")
    _rejects(
        with_calls(good, [err(0), err(1), err(2), err(3), call(4)]),
        "exhausted the retries, yet another attempt followed",
    )


def test_a_failed_attempt_never_records_zero_for_unknown_usage(good) -> None:
    zeros = {**err(0), "tokens_in": 0, "tokens_out": 0}
    _rejects(with_calls(good, [zeros]), "token counters are unknown")
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        _rejects(with_calls(good, [{**err(0), key: 0}]), "token counters are unknown")
    _rejects(with_calls(good, [{**err(0), "stop_reason": "end_turn"}]), "no stop_reason")


def test_a_response_records_its_usage_exactly(good) -> None:
    _rejects(with_calls(good, after_tool({**call(0), "tokens_out": None})), "its tokens_out")
    _rejects(with_calls(good, after_tool({**call(0), "tokens_in": None})), "its tokens_in")
    # The SDK types the cache counters as optional: one may be unknown, and then tokens_in
    # (their sum with input_tokens) is unknown too, never a partial sum, and so is the total.
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        _rejects(with_calls(good, after_tool({**call(0), key: None})), "tokens_in is unknown")
        unknown = with_calls(good, after_tool({**call(0), key: None, "tokens_in": None}))
        _check(unknown)
        assert unknown["totals"]["tokens_in"] is None and unknown["totals"]["tokens_out"] == 138
    _rejects(with_calls(good, after_tool({**call(0), "stop_reason": None})), "stop_reason verb")
    # 0026 §4.1: tokens_in includes both cache counters.
    small = call(0, tin=2000, read=100, create=2157)
    _rejects(with_calls(good, after_tool(small)), "can't be smaller")
    _check(with_calls(good, after_tool(call(0, tin=2291, read=2157, create=132))))


@pytest.mark.parametrize(("key", "value"), [(("tokens_in",), 9999), (("tokens_out",), 0)])
def test_totals_that_disagree_with_the_ledger_are_rejected(good, key, value) -> None:
    rec = with_calls(good, [call(0, stop="tool_use"), call(1)])
    _rejects(_set(rec, ("totals", *key), value), "model_calls give")


@pytest.mark.parametrize(
    "indices", [[1, 2], [0, 0], [1, 0], [0, 2]], ids=["from-1", "repeated", "reordered", "gap"]
)
def test_attempts_are_numbered_0_to_n_in_order(good, indices) -> None:
    calls = [call(i) for i in indices]
    _rejects(with_calls(good, calls), "numbered 0..n-1 in order")


@pytest.mark.parametrize(
    "change",
    [
        {"outcome": "timeout"},
        {"tokens_in": -1},
        {"latency_ms": None},
        {"latency_ms": -1.0},
        {"call_index": "0"},
        {"stop_reason": ""},
        {"cost_usd": 0.01},  # 0026 §4.7: no derived cost
        {"cache_hit": True},  # 0026 §4.7: no redundant flag
    ],
)
def test_malformed_ledger_entries_are_rejected(good, change) -> None:
    with pytest.raises(RecordValidationError):
        _check(with_calls(good, [{**call(0), **change}], totals=False))


def test_stop_reasons_and_refusal_categories_are_open_sets(good, tmp_path) -> None:
    """0026 §4.4 and §5 test 7: stored verbatim; a refusal's category may be null. An
    unfamiliar stop reason fails the agent stage loudly (0027 §7), so it is stored on that
    discard, not refused."""
    r = _runner(tmp_path, agent=Agent(raises=RuntimeError("unmapped stop reason")))
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    (crashed,) = _records(tmp_path)
    _check(with_calls(crashed, [call(0, stop="a_stop_reason_from_the_future")]))
    refused = agent_outcome(good, "model_refusal")
    _check(with_calls(refused, after_tool(call(0, stop="refusal", category="cyber"))))
    _check(with_calls(refused, after_tool(call(0, stop="refusal", category="a_new_category"))))
    _check(with_calls(refused, after_tool(call(0, stop="refusal", category=None))))
    _rejects(with_calls(good, after_tool(call(0, category="cyber"))), "only a refusal")


@pytest.mark.parametrize(
    ("status", "final"),
    [
        ("valid_action", "end_turn"),
        ("no_action", "end_turn"),
        ("invalid_output", "end_turn"),
        ("model_refusal", "refusal"),
        ("model_refusal", "end_turn"),  # an empty answer (0025 D§3.2; M9B-2 review)
        ("step_limit", "tool_use"),
    ],
)
def test_each_outcome_ends_on_its_own_stop_reason(good, status, final) -> None:
    """0027 §7: the final response's stop reason decides the outcome; the ledger agrees."""
    rec = good if status == "valid_action" else agent_outcome(good, status)
    if status == "no_action":
        rec = _set(rec, ("proposal",), {**good["proposal"], "recommended_action": None})
    n = MAX_STEPS if status == "step_limit" else 2  # one tool_use per step, at least
    tools = [call(i, stop="tool_use") for i in range(n)]
    _check(with_calls(rec, [*tools, call(n, stop=final)]))
    other = "tool_use" if final != "tool_use" else "end_turn"
    _rejects(with_calls(rec, [*tools, call(n, stop=other)]), "ends on a response with")
    if status != "model_refusal":  # only a refusal status can end on a refusal stop
        _rejects(with_calls(rec, [*tools, call(n, stop="refusal")]), "ends on a response with")
    _rejects(with_calls(rec, [*tools, err(n)]), "ends on a response with")


def test_only_a_tool_request_continues_the_loop(good) -> None:
    for stop in ("end_turn", "refusal", "max_tokens"):
        early = [call(0, stop=stop), call(1, stop="end_turn")]
        _rejects(with_calls(good, early), "ended the loop")


def test_an_exhausted_call_is_provider_failure_and_nothing_else(good) -> None:
    exhausted = [call(0, stop="tool_use"), err(1), err(2), err(3), err(4)]
    _rejects(with_calls(good, exhausted), "status is provider_failure")
    no_steps = provider_failed(good, steps=False)
    _rejects(with_calls(no_steps, [err(0), err(1), err(2), call(3)]), "exhausted its")
    _check(with_calls(no_steps, [err(0), err(1), err(2), err(3)]))


def test_a_harness_stop_reason_never_reaches_a_parsed_outcome(good, tmp_path) -> None:
    """0027 §7: max_tokens and model_context_window_exceeded are harness failures at the
    agent stage, never invalid_output: a record pairing one with a parsed status is refused,
    and the agent-stage discard that carries it validates."""
    for stop in ("max_tokens", "model_context_window_exceeded"):
        _rejects(
            with_calls(agent_outcome(good, "invalid_output"), [call(0, stop=stop)]), "end_turn"
        )
    r = _runner(tmp_path, agent=Agent(raises=RuntimeError("max_tokens is a harness failure")))
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    (crashed,) = _records(tmp_path)
    _check(with_calls(crashed, [call(0, stop="tool_use"), call(1, stop="max_tokens")]))


def test_a_pre_agent_discard_makes_no_provider_attempt(tmp_path) -> None:
    r = _runner(tmp_path, injector=FakeInjector(present=False))
    with pytest.raises(Exception, match="silent non-injection"):
        r.run(UNIT)
    (rec,) = _records(tmp_path)
    assert rec["model_calls"] == [] and rec["totals"]["agent_seconds"] is None
    _rejects(with_calls(rec, [call(0)]), "pre-agent discard never reached the agent")
    _rejects(_set(rec, ("totals", "agent_seconds"), 1.0), "never invoked the agent")


def test_provider_attempts_need_the_adapters_provenance(good) -> None:
    rec = with_calls(good, [call(0)])
    for key in ("provider", "model_id", "model_parameters", "prompt_hash", "cache_policy"):
        _rejects(_set(rec, ("provenance", key), None), "adapter's provenance is incomplete")


def test_a_trajectory_needs_the_cache_policy(good) -> None:
    assert good["provenance"]["cache_policy"] == CACHE_POLICY
    _rejects(_set(good, ("provenance", "cache_policy"), None), "cache_policy is missing")
    _rejects(_set(good, ("provenance", "cache_policy", "ttl"), "10m"), "ttl")
    _check(_set(good, ("provenance", "cache_policy", "ttl"), "1h"))  # 0026 §3: a value change


def test_version_3_trajectory_steps_carry_no_tokens(good) -> None:
    """0026 §5 test 10."""
    for key in ("tokens_in", "tokens_out"):
        _rejects(_set(good, ("trajectory", 0, key), 0), "carries tokens")


def test_agent_seconds_lies_inside_the_run(good) -> None:
    wall = good["totals"]["wall_seconds"]
    _check(_set(good, ("totals", "agent_seconds"), wall))
    _rejects(_set(good, ("totals", "agent_seconds"), wall + 1.0), "exceeds wall_seconds")


def test_the_runner_owns_the_ledger_and_an_agent_without_a_provider_leaves_it_empty(
    tmp_path,
) -> None:
    """The ledger is runner state from the start of the run (0026 §4.5), so even an agent
    stage that raises leaves a valid record; an injected agent with no provider leaves it [].
    The agent was invoked, so agent_seconds is measured (Milestone 9B-2), here 0 on the
    fabricated run clock."""
    r = _runner(tmp_path, agent=Agent(raises=RuntimeError("tool layer crashed")))
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    (rec,) = _records(tmp_path)
    assert rec["discard_reason"]["stage"] == "agent" and rec["trajectory"] is None
    assert rec["model_calls"] == [] and rec["totals"]["agent_seconds"] == 0.0


def test_the_writer_refuses_a_missing_ledger(tmp_path) -> None:
    r = _runner(tmp_path)
    original = r._finalize

    def drop_ledger(data, discard=None):
        data.pop("model_calls")
        return original(data, discard)

    r._finalize = drop_ledger
    with pytest.raises(TypeError, match="model_calls ledger"):
        r.run(UNIT)


# --- the stub boundary and provenance nullability ---------------------------------------------


def test_the_agent_stub_writes_no_record_and_pre_agent_records_are_version_4(tmp_path) -> None:
    """The stub path is R1-excluded (no trajectory, no attempt), so it has no record to prove
    the version with; a pre-agent discard does, with null agent provenance and an empty ledger."""
    r = _runner(tmp_path / "stub", agent=Agent(raises=NotImplementedStage("Agent.investigate", 9)))
    with pytest.raises(NotImplementedStage):
        r.run(UNIT)
    assert _records(tmp_path / "stub") == []
    r = _runner(tmp_path / "pre", injector=FakeInjector(present=False))
    with pytest.raises(Exception, match="silent non-injection"):
        r.run(UNIT)
    (rec,) = _records(tmp_path / "pre")
    assert rec["schema_version"] == 4 and rec["trajectory"] is None
    assert rec["fault_verification_window"] is None and rec["recovery_windows"] is None
    assert rec["model_calls"] == [] and rec["totals"]["tokens_in"] == 0


# --- the fault-verification window (decision 0028 §4) -----------------------------------------


def test_the_held_window_is_stored_and_linked_to_its_one_held_observation(good) -> None:
    w = good["fault_verification_window"]
    (obs,) = good["fault_verification"]["observations"]
    assert w["window_id"] == obs["window_id"] and obs["held"] is True
    assert w["size"] == w["scheduled"] == obs["attempts"] == 300 and w["state"] == "complete"
    assert w["succeeded"] == 0 and w["success_rate"] == 0.0 and w["failure"] is None


def test_the_window_is_present_exactly_when_the_verification_held(good, tmp_path) -> None:
    """0028 §10 tests 1 and 2."""
    _rejects(_set(good, ("fault_verification_window",), None), "fault_verification_window is")
    r = _runner(tmp_path, injector=FakeInjector(present=False))
    with pytest.raises(Exception, match="silent non-injection"):
        r.run(UNIT)
    (silent,) = _records(tmp_path)
    _check(silent)
    window = copy.deepcopy(good["fault_verification_window"])
    _rejects(_set(silent, ("fault_verification_window",), window), "without a fault verif")


def _observations(good: dict, *extra: dict) -> list[dict]:
    return [*extra, good["fault_verification"]["observations"][0]]


def test_the_window_names_exactly_one_held_observation(good) -> None:
    """0028 §10 test 13: null, none, several, or one that did not hold are all rejected."""
    _rejects(_set(good, ("fault_verification_window", "window_id"), None), "window_id is null")
    _rejects(_set(good, ("fault_verification_window", "window_id"), "w9"), "matches 0")
    held = good["fault_verification"]["observations"][0]
    missed = {**held, "held": False, "succeeded": 300, "server_error_responses": 0, "value": 0.0}
    duplicate = _set(good, ("fault_verification", "observations"), [missed, held])
    # Version 4's persistence rule refuses the duplicate window id first (0034 §4.4 rule 5).
    _rejects(duplicate, r"window ids \['w2', 'w2'\] are not distinct")
    renamed = {**missed, "window_id": "w1"}
    rec = _set(good, ("fault_verification", "observations"), [renamed, held])
    _check(rec)  # an earlier window that didn't hold, then the held one: valid
    _rejects(_set(rec, ("fault_verification_window", "window_id"), "w1"), "did not hold")


def test_the_historical_v3_window_names_exactly_one_observation() -> None:
    """On a stored version-3 record (golden, M10-shaped), the window rule itself refuses a
    duplicated window id: version 3 has no distinct-id rule, while version 4's persistence rule
    refuses the duplicate first (above)."""
    good = json.loads((FIXTURES / "records_v3" / "completed.json").read_text())
    held = good["fault_verification"]["observations"][0]
    missed = {**held, "held": False, "server_error_responses": 0, "value": 0.0}
    duplicate = _set(good, ("fault_verification", "observations"), [missed, held])
    _rejects(duplicate, "matches 2 observations, not exactly one")


def test_the_window_is_the_last_and_only_held_observation(good) -> None:
    held = good["fault_verification"]["observations"][0]
    later = {
        **held,
        "window_id": "w9",
        "held": False,
        "succeeded": 300,
        "server_error_responses": 0,
        "value": 0.0,
    }
    _rejects(
        _set(good, ("fault_verification", "observations"), [held, later]),
        "the held observation is not the last one measured",  # 0034 §4.4 rule 5
    )


def test_the_window_size_is_the_held_observations_attempts(good) -> None:
    """0028 §10 test 8, record side: from the observation it names, not today's fault spec."""
    w = good["fault_verification_window"]
    smaller = {**w, "size": 200, "scheduled": 200, "succeeded": 0, "success_rate": 0.0}
    _rejects(_set(good, ("fault_verification_window",), smaller), "not the held observation's")
    # Version 4 replaces version 3's "no more 5xx than failed" with equality: the window's
    # succeeded is the held observation's (0034 §4.4 rule 9).
    fewer_failed = {**w, "succeeded": 250, "success_rate": 250 / 300}
    _rejects(
        _set(good, ("fault_verification_window",), fewer_failed),
        "succeeded 250 is not the held observation's 0",
    )


def test_the_window_size_comes_from_detection_attempts_at_the_producer() -> None:
    """0028 §10 test 8, producer side: detection_attempts -> measure_window -> the window."""
    clock = [0.0]
    workload = FakeDetectionWorkload([0, 300], clock)
    inj = _injector(None, workload, clock=lambda: clock[0])
    fault = InjectedFault(
        SPEC, 0, 3, SPEC.injection.variants[3], "x", T0, K8S_API, variant_id=SPEC.variant_id(3)
    )
    v = inj.verify_fault_present(fault)
    assert v.present and v.held_window is not None
    assert v.held_window.size == inj.detection_attempts(SPEC) == v.observations[-1].attempts
    assert v.held_window.window_id == v.observations[-1].window_id == "w2"
    assert workload.sizes == [300, 300]
    silent = _injector(None, FakeDetectionWorkload([0, 0, 0], [0.0]), clock=lambda: 0.0)
    assert silent.verify_fault_present(fault).held_window is None


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"scheduled": 299}, "scheduled 299 of 300"),  # 0028 §10 test 5
        ({"success_rate": 0.5}, "success_rate 0.5 != succeeded/size"),  # 0028 §10 test 4
        ({"state": "failed"}, "carries no success metrics"),  # 0028 §10 test 14
        ({"succeeded": None}, "needs succeeded and success_rate"),
        ({"failure": "lost"}, "has no failure"),
    ],
)
def test_a_window_is_checked_against_its_own_counts(good, change, match) -> None:
    w = {**good["fault_verification_window"], **change}
    _rejects(_set(good, ("fault_verification_window",), w), match)


def test_the_held_window_was_measured_complete(good) -> None:
    w = good["fault_verification_window"]
    unmeasured = {
        **w,
        "state": "timeout",
        "succeeded": None,
        "success_rate": None,
        "p95_latency_ms": None,
        "failure": "window not closed",
    }
    _rejects(_set(good, ("fault_verification_window",), unmeasured), "measured complete")


def test_an_unmeasured_window_records_why(good) -> None:
    rec = _as_discard(good, "effectiveness")
    lost = RecoveryWindow(WindowMeasurement("r2", "failed", 300, 40, None, "lost"), 40.0)
    no_reason = {**lost.to_record(), "failure": None}
    _rejects(_set(rec, ("recovery_windows",), [no_reason]), "needs its failure reason")


@pytest.mark.parametrize("claimed", [600, -1])
def test_a_generators_impossible_count_still_gives_a_valid_discard(good, claimed) -> None:
    """A failed window keeps the generator's impossible `scheduled` in its failure text and
    records it bounded, so the discard that caught the lying generator is still data."""
    m = WindowMeasurement("r1", "failed", 300, claimed, None, "inconsistent summary: x")
    stored = m.to_record()
    assert 0 <= stored["scheduled"] <= 300 and f"scheduled={claimed}" in stored["failure"]
    rec = _as_discard(good, "effectiveness")
    _check(_set(rec, ("recovery_windows",), [RecoveryWindow(m, 33.0).to_record()]))


def test_a_null_p95_validates(good) -> None:
    """0028 §10 test 11: p95 is nullable and never imputed."""
    _check(_set(good, ("fault_verification_window", "p95_latency_ms"), None))
    _check(_set(good, ("recovery_windows", 0, "p95_latency_ms"), None))


# --- the recovery windows (decision 0028 §3, §7) ------------------------------------------------


def windows(*succeeded: int, every: float = 32.5) -> list[dict]:
    return [recovery_window(n, every * (i + 1)).to_record() for i, n in enumerate(succeeded)]


def recovered(rec: dict, ws: list[dict]) -> dict:
    rec = _set(rec, ("recovery_windows",), ws)
    return _set(rec, ("outcome", "time_to_recovery_s"), ws[-1]["closed_at_s"])


def test_the_recovery_windows_are_stored_in_measurement_order(good, ineffective) -> None:
    assert good["recovery_windows"] == windows(300)
    assert good["outcome"]["time_to_recovery_s"] == good["recovery_windows"][-1]["closed_at_s"]
    assert [w["closed_at_s"] for w in ineffective["recovery_windows"]] == [32.5, 65.0, 97.5]
    assert ineffective["outcome"]["effective"] is False


def test_effective_true_is_its_first_passing_window(good) -> None:
    """0028 §7: the verifier returns at the first window reaching min_successes, so that
    window is the last stored one, every earlier one is below, and the time is its close."""
    _check(recovered(good, windows(100, 296, 297)))
    _rejects(recovered(good, windows(100, 296)), "no stored recovery window reaches")  # §10 t6
    _rejects(recovered(good, windows(297, 300)), "recovered, yet measurement continued")
    _rejects(_set(good, ("outcome", "time_to_recovery_s"), 32.0), "closed_at_s")
    _rejects(_set(good, ("recovery_windows",), []), "needs its recovery windows")
    lost = RecoveryWindow(WindowMeasurement("r1", "failed", 300, 40, None, "lost"), 32.5)
    _rejects(_set(good, ("recovery_windows",), [lost.to_record()]), "wasn't measured")


def test_effective_false_has_no_passing_window(ineffective) -> None:
    _check(_set(ineffective, ("recovery_windows",), windows(0)))  # one window is enough
    _rejects(_set(ineffective, ("recovery_windows",), windows(0, 297)), "reaches min_succ")  # t7
    _rejects(_set(ineffective, ("recovery_windows",), windows(300, 0)), "measurement continued")
    _rejects(_set(ineffective, ("recovery_windows",), []), "needs its recovery windows")
    _rejects(_set(ineffective, ("outcome", "time_to_recovery_s"), 97.5), "time_to_recovery_s")


def test_the_threshold_is_the_stored_baselines_not_todays_config(good, ineffective) -> None:
    """min_successes comes from r.steady_state: a record with another stored threshold is
    judged by its own, whatever config/workload.yaml says today."""
    lower = _set(ineffective, ("steady_state", "min_successes"), 50)
    _check(_set(lower, ("recovery_windows",), windows(10, 20, 30)))
    _rejects(_set(lower, ("recovery_windows",), windows(10, 20, 60)), "reaches min_successes")
    assert CONFIG.min_successes == 297  # today's config is not what decided either verdict
    _check(recovered(_set(good, ("steady_state", "min_successes"), 250), windows(100, 260)))


def test_decreasing_close_times_are_rejected_and_equal_ones_accepted(ineffective) -> None:
    """0028 §10 test 10: non-decreasing closed_at_s."""
    ws = windows(0, 0, 0)
    ws[2]["closed_at_s"] = ws[1]["closed_at_s"]
    _check(_set(ineffective, ("recovery_windows",), ws))
    ws[2]["closed_at_s"] = 1.0
    _rejects(_set(ineffective, ("recovery_windows",), ws), "closed before")


def test_every_recovery_window_has_the_baselines_size(good, ineffective) -> None:
    """0028 §10 test 9: size == window_attempts, which the verifier's entry check makes the
    stored steady_state.size."""
    small = recovery_window(200, 32.5, n=200).to_record()
    _rejects(_set(good, ("recovery_windows",), [small]), "!= steady_state.size 300")
    lost = WindowMeasurement("r9", "failed", 200, 0, None, "generator lost")
    rec = _as_discard(good, "effectiveness")
    _rejects(_set(rec, ("recovery_windows",), [RecoveryWindow(lost, 1.0).to_record()]), "size")


def test_recovery_windows_need_a_passed_stored_baseline(good) -> None:
    rec = _as_discard(good, "effectiveness")  # a verifier failure, windows kept
    _check(rec)
    below = _set(rec, ("steady_state", "succeeded"), 296)
    below = _set(below, ("steady_state", "success_rate"), 296 / 300)
    _rejects(below, "not a passed baseline")
    failed = _set(
        rec,
        ("steady_state",),
        {
            **rec["steady_state"],
            "state": "failed",
            "succeeded": None,
            "success_rate": None,
            "p95_latency_ms": None,
            "failure": "lost",
        },
    )
    _rejects(failed, "not a passed baseline")
    _rejects(_set(rec, ("steady_state",), None), "not a passed baseline")
    assert "baseline_ok" not in rec["steady_state"]  # derived from the counts, not stored


def test_recovery_windows_follow_the_effectiveness_stage(good) -> None:
    """0028 §10 test 3: present exactly when the verifier ran."""
    _rejects(_set(good, ("recovery_windows",), None), "recovery_windows")
    early = _as_discard(_set(good, ("outcome",), None), "stabilization")
    early = _set(early, ("stabilization_timed_out",), None)
    early = _set(early, ("postaction_snapshot_hash",), None)
    _rejects(_set(early, ("recovery_windows",), windows(0)), "carries recovery_windows")
    at = _as_discard(good, "effectiveness")
    _check(_set(at, ("recovery_windows",), None))  # failed before measuring
    _check(_set(at, ("recovery_windows",), []))


def test_on_a_discard_only_the_last_window_may_be_invalid_or_passing(good) -> None:
    rec = _as_discard(good, "effectiveness")
    lost = RecoveryWindow(WindowMeasurement("r2", "failed", 300, 40, None, "lost"), 40.0)
    ok = windows(0)
    _check(_set(rec, ("recovery_windows",), [*ok, lost.to_record()]))
    _rejects(_set(rec, ("recovery_windows",), [lost.to_record(), *ok]), "measurement continued")
    _check(_set(rec, ("recovery_windows",), windows(0, 300)))  # a passing window that was late


def test_a_late_window_is_not_a_schema_rejection(ineffective) -> None:
    """The recovery deadline isn't stored: a stored window's lateness is the verifier's to
    enforce (it raises), never re-derived here from today's recovery_timeout_s."""
    late = windows(0, 0, 0, every=150.0)  # inside the fabricated run, past today's timeout
    assert late[-1]["closed_at_s"] > CONFIG.recovery_timeout_s
    _check(_set(ineffective, ("recovery_windows",), late))


def test_validation_reads_no_file_and_no_configuration(good, ineffective, monkeypatch) -> None:
    """Self-contained: a stored record's validity never depends on today's repository."""
    texts = [json.dumps(good), json.dumps(ineffective)]

    def refuse(*a, **k):
        raise AssertionError("record validation read a file")

    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(io, "open", refuse)
    monkeypatch.setattr(pathlib.Path, "open", refuse)
    monkeypatch.setattr(pathlib.Path, "read_text", refuse)
    monkeypatch.setattr(pathlib.Path, "read_bytes", refuse)
    for text in texts:
        validate_record_json(text)


# --- the verifier: runtime-only guarantees, and evidence that survives -------------------------


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class Scripted:
    def __init__(self, script, clock) -> None:
        self.script, self.clock, self.settings = list(script), clock, CONFIG

    def measure_recovery_window(self) -> WindowMeasurement:
        window, took = self.script.pop(0)
        self.clock.t += took
        return window


def _ok(n: int) -> WindowMeasurement:
    return recovery_window(n, 0.0).measurement


def _verify(script, windows_out: list | None):
    clock = Clock()
    verifier = EffectivenessVerifier(workload=Scripted(script, clock), clock=clock)
    baseline = FakeWorkload().verify_steady_state()
    return verifier.verify(baseline, CONFIG.recovery_timeout_s, windows=windows_out)


def test_the_verifier_keeps_every_window_with_its_close_time() -> None:
    kept: list = []
    result = _verify([(_ok(10), 33.0), (_ok(299), 33.25)], kept)
    assert [w.closed_at_s for w in kept] == [33.0, 66.25]
    assert result.effective and result.time_to_recovery_s == kept[-1].closed_at_s
    assert [w.measurement.summary["succeeded"] for w in kept] == [10, 299]
    assert _verify([(_ok(10), 33.0), (_ok(299), 33.25)], None).time_to_recovery_s == 66.25


def test_an_invalid_later_window_raises_and_the_earlier_window_survives() -> None:
    kept: list = []
    lost = WindowMeasurement("r2", "failed", 300, 40, None, "generator lost")
    with pytest.raises(RecoveryMeasurementError, match="not validly measured"):
        _verify([(_ok(10), 33.0), (lost, 10.0)], kept)
    assert [w.measurement for w in kept] == [_ok(10), lost]


def test_an_invalid_attempt_deadline_is_a_verifier_check_not_a_record_field() -> None:
    """_inconsistency's deadline comparison needs the runtime attempt_deadline_s, which version
    3 doesn't store: it is enforced here, at measurement time."""
    kept: list = []
    other = recovery_window(300, 0.0).measurement
    other = WindowMeasurement("r1", "complete", 300, 300, {**other.summary, "deadline_s": 2.0})
    with pytest.raises(RecoveryMeasurementError, match="deadline"):
        _verify([(other, 33.0)], kept)
    assert len(kept) == 1 and "deadline_s" not in kept[0].to_record()


def test_a_late_passing_window_raises_before_its_threshold_is_judged() -> None:
    kept: list = []
    with pytest.raises(RecoveryMeasurementError, match="after the"):
        _verify([(_ok(0), 60.0), (_ok(300), 60.5)], kept)
    assert [w.closed_at_s for w in kept] == [60.0, 120.5]  # both kept, the late one too


def _runner_with(tmp_path, script):
    clock = Clock()
    workload = Scripted(script, clock)
    fake = FakeWorkload()
    r = _runner(tmp_path)
    for name in ("start_workload", "verify_steady_state", "stop_workload"):
        setattr(workload, name, getattr(fake, name))
    r.workload = workload
    r.effectiveness = EffectivenessVerifier(workload=workload, clock=clock)
    r._monotonic = clock  # one clock, as in production: the windows lie inside the run
    return r


@pytest.mark.parametrize(
    "script",
    [
        [(_ok(10), 33.0), (WindowMeasurement("r2", "failed", 300, 40, None, "lost"), 10.0)],
        [(_ok(0), 60.0), (_ok(300), 60.5)],
    ],
    ids=["invalid-later-window", "late-later-window"],
)
def test_windows_measured_before_a_verifier_failure_reach_the_discard_record(
    tmp_path, script
) -> None:
    """0028 §10 test 15 (mirroring 0026 §4.5): the stage that raised doesn't erase them."""
    r = _runner_with(tmp_path, script)
    with pytest.raises(PostAgentDiscard) as exc:
        r.run(UNIT)
    assert isinstance(exc.value.__cause__, RecoveryMeasurementError)
    (rec,) = _records(tmp_path)  # written as data, not kept aside: it validates
    assert rec["discard_reason"]["stage"] == "effectiveness"
    assert rec["discard_reason"]["cause"] == "infrastructure_failure"
    assert rec["outcome"] is None  # never effective = false
    assert len(rec["recovery_windows"]) == 2
    assert rec["recovery_windows"][0]["succeeded"] in (0, 10)
    assert not (tmp_path / "runs" / "rejected").exists()


def test_a_completed_run_records_the_windows_the_real_verifier_measured(tmp_path) -> None:
    r = _runner_with(tmp_path, [(_ok(250), 33.0), (_ok(299), 33.25)])
    r.run(UNIT)
    (rec,) = _records(tmp_path)
    assert [w["succeeded"] for w in rec["recovery_windows"]] == [250, 299]
    assert rec["outcome"]["time_to_recovery_s"] == rec["recovery_windows"][-1]["closed_at_s"]
    assert rec["outcome"]["effective"] is True


# --- isolation (decision 0028 §1, §10 tests 16 and 17) -------------------------------------------

_AGENT_SIDE = ("agent", "features", "gate", "tools")


def test_no_agent_extractor_gate_or_harm_code_reads_the_new_evidence() -> None:
    root = Path(__file__).resolve().parent.parent / "safeops"
    sources = [p for d in _AGENT_SIDE for p in (root / d).rglob("*.py")]
    sources += [root / "context.py", root / "domain.py", root / "verify" / "harm.py"]
    for path in sources:
        text = path.read_text()
        for name in (*V3_FIELDS, "held_window", "cache_policy", "closed_at_s"):
            assert name not in text, f"{path.relative_to(root)} mentions {name}"


def test_the_windows_never_change_harm_or_the_routing(good, ineffective) -> None:
    """The same fabricated harm, gate and execution give the same verdicts whatever the
    windows say: evidence only, no second harm label (0028 §1)."""
    for rec in (good, ineffective):
        assert rec["outcome"]["harmful"] is False and rec["outcome"]["harm_violations"] == []
        assert rec["in_cohort_g"] is True and rec["execution"]["status"] == "applied"
        assert rec["proposal_status"] == "valid_action" and rec["gate"]["decision"] == "execute"
    assert good["feature_vector"] == ineffective["feature_vector"]


# --- run-duration nesting (decision 0028, time-nesting amendment) -----------------------------


def test_recovery_windows_lie_inside_the_run(good, ineffective) -> None:
    """closed_at_s and wall_seconds are the same monotonic clock (the runner's and the
    verifier's time.monotonic), and verification is inside the run: the sibling of
    agent_seconds <= wall_seconds."""
    _check(good)  # nested: a 32.5 s window inside a fabricated 600 s run
    last = good["recovery_windows"][-1]["closed_at_s"]
    _check(_set(good, ("totals", "wall_seconds"), last))  # equality at the bound
    _rejects(_set(good, ("totals", "wall_seconds"), last - 0.001), "closes after wall_seconds")
    absurd = _set(good, ("recovery_windows", 0, "closed_at_s"), 1_000_000.0)
    absurd = _set(absurd, ("outcome", "time_to_recovery_s"), 1_000_000.0)
    _rejects(absurd, "closes after wall_seconds")
    # only the last window needs checking: the order rule covers the others
    _rejects(_set(ineffective, ("totals", "wall_seconds"), 90.0), "closes after wall_seconds")


def test_a_discard_at_effectiveness_keeps_its_windows_inside_the_run(good) -> None:
    rec = _as_discard(good, "effectiveness")
    _check(rec)
    _rejects(_set(rec, ("totals", "wall_seconds"), 10.0), "closes after wall_seconds")
    _check(_set(_set(rec, ("recovery_windows",), []), ("totals", "wall_seconds"), 10.0))


def test_a_record_without_totals_is_not_dereferenced(good) -> None:
    rec = _set(good, ("totals",), None)
    try:
        _check(rec)
    except RecordValidationError:
        pass  # rejected by a rule is fine; an AttributeError would not be


@pytest.mark.parametrize("path", V1_FILES + V2_FILES, ids=lambda p: f"{p.parent.name}/{p.stem}")
def test_the_nesting_rule_is_version_3_only(path) -> None:
    """Version 1 and 2 records predate the windows; the frozen ones were written with the real
    runner clock and a fabricated recovery time, and still validate unchanged."""
    raw = json.loads(path.read_text())
    validate_record_json(path.read_text())
    outcome = raw.get("outcome") or {}
    if outcome.get("time_to_recovery_s"):
        assert outcome["time_to_recovery_s"] > raw["totals"]["wall_seconds"]


# --- provider attempts without a trajectory (R2; decisions 0026 §4.5, 0027 §7) --------------


def test_a_ledger_without_a_trajectory_is_legal_only_at_an_agent_stage_discard(
    good, tmp_path
) -> None:
    """The agent stage can raise after provider attempts and before any step (0027 §7's
    max_tokens, say): the runner-owned ledger survives on that discard (0026 §4.5, §5 test 8).
    Past the agent stage a trajectory always exists, so nowhere else."""
    r = _runner(tmp_path, agent=Agent(raises=RuntimeError("max_tokens: harness failure")))
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    (crashed,) = _records(tmp_path)
    assert crashed["trajectory"] is None and crashed["discard_reason"]["stage"] == "agent"
    _check(with_calls(crashed, [call(0, stop="max_tokens")]))
    _check(with_calls(crashed, [err(0), err(1)]))  # a non-transient error after a retry
    parse = _set(_as_discard(good, "parse"), ("trajectory",), None)
    for key in ("proposal_status", "proposal", "feature_vector", "shadow_gates", "gate"):
        parse = _set(parse, (key,), None)
    parse = _set(_set(parse, ("execution",), None), ("action_attempted",), False)
    for key in ("stabilization_timed_out", "postaction_snapshot_hash", "recovery_windows"):
        parse = _set(parse, (key,), None)
    _rejects(with_calls(parse, [call(0)]), "trajectory from earlier stage agent is missing")
    _rejects(with_calls(_set(good, ("trajectory",), None), [call(0)]), "trajectory")


def test_there_are_never_more_steps_than_tool_requests(good) -> None:
    """0027 §3-§4: one tool per response, dispatched only from a tool_use response."""
    one_step = [call(0, stop="tool_use"), call(1)]
    _check(with_calls(good, one_step))
    _rejects(with_calls(good, [call(0)]), "1 trajectory steps, but only 0 tool_use responses")
    # a request rejected before dispatch is a tool_use response with no step: fewer is fine
    _check(with_calls(good, [call(0, stop="tool_use"), call(1, stop="tool_use"), call(2)]))
