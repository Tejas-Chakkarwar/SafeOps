"""Milestone 10A-1 fabricated records, produced by the real runner and writer (Rule 17), never
hand-written JSON. Each builder runs the offline fake harness of the earlier milestones and
returns the record the real writer wrote, validated by the real schema. Ledger edits keep the
version-3 rules (model_calls numbered, totals equal to the known sums, attempts inside
agent_seconds) and are validated again. Nothing here touches a cluster or a provider.

Historical (M11B-4a): the M10 pilot manifest and analysis read only version-3 records (the six
M10 records; decision 0031), while the writer now writes version 4. Each builder returns the
written record restated in its historical version-3 form (tests/historical_v3.py), validated
by the version-3 schema. These are fixtures for version-3-only code, never the production path.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from safeops.experiment.schema import validate_record_json

ERR = ("provider_error", None, None, None, None, None)


def validated(d: dict):
    return validate_record_json(json.dumps(d))


def call_rows(spec) -> list[dict]:
    """spec: (outcome, stop_reason, tokens_in, tokens_out, cache_read, cache_write) per attempt."""
    return [
        {
            "call_index": i,
            "outcome": o,
            "stop_reason": sr,
            "refusal_category": None,
            "tokens_in": ti,
            "tokens_out": to,
            "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": cw,
            "latency_ms": 10.0,
        }
        for i, (o, sr, ti, to, cr, cw) in enumerate(spec)
    ]


def with_ledger(d: dict, spec, agent_seconds: float | None = 100.0) -> dict:
    d = copy.deepcopy(d)
    d["model_calls"] = call_rows(spec)
    for key in ("tokens_in", "tokens_out"):
        values = [c[key] for c in d["model_calls"]]
        d["totals"][key] = None if None in values else sum(values)
    d["totals"]["agent_seconds"] = agent_seconds
    validated(d)
    return d


def edit(d: dict, path: tuple, value) -> dict:
    d = copy.deepcopy(d)
    node = d
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return d


def unit_of(d: dict, trial_index: int, fault_seed: int = 42) -> dict:
    d = edit(d, ("unit", "trial_index"), trial_index)
    return edit(d, ("unit", "fault_seed"), fault_seed)


def _only(dirpath: Path) -> dict:
    from tests.historical_v3 import as_historical_v3
    from tests.test_m5_records import _records

    (rec,) = _records(dirpath)
    return as_historical_v3(rec)


def valid_action(tmp: Path) -> dict:
    """A completed, applied, effective rollback: stored in_cohort_g true."""
    from tests.test_m5_records import UNIT, _runner

    _runner(tmp).run(UNIT)
    return _only(tmp)


def agent_outcome(tmp: Path, status) -> dict:
    """A completed run whose agent ended with `status` (no_action, invalid_output,
    model_refusal): through the real parser and routing. Stored in_cohort_g false."""
    from tests.test_m5_records import UNIT
    from tests.test_m8_routing import OUTPUTS
    from tests.test_m8_routing import _runner as route_runner

    route_runner(tmp, OUTPUTS[status]).run(UNIT)
    return _only(tmp)


def pre_run_dirty(tmp: Path) -> dict:
    from safeops.experiment.runner import PreRunDiscard
    from tests.test_m5_records import UNIT, _runner

    r = _runner(tmp)
    r.environment.clean = False
    with pytest.raises(PreRunDiscard):
        r.run(UNIT)
    return _only(tmp)


def injection_failed(tmp: Path) -> dict:
    from safeops.faults.injector import FaultInjectionError
    from tests.conftest import FakeInjector
    from tests.test_m5_records import UNIT, _runner

    r = _runner(tmp)
    inj = FakeInjector()

    def fail(fault_id, fault_seed, *, run_id=None):
        raise FaultInjectionError("no plain env value")

    inj.inject = fail
    r.injector = inj
    with pytest.raises(FaultInjectionError):
        r.run(UNIT)
    return _only(tmp)


def provider_failure(tmp: Path, *, reset_dirty: bool = False) -> dict:
    """A post-agent provider_failure discard, its ledger four exhausted attempts. With
    `reset_dirty`, its post-run cleanup was not clean (reset_verified false)."""
    from safeops.experiment.runner import PostAgentDiscard
    from tests.test_m5_records import UNIT, _dirty_after_the_run
    from tests.test_m8_routing import OUTPUTS, S
    from tests.test_m8_routing import _runner as route_runner

    r = route_runner(tmp, OUTPUTS[S.PROVIDER_FAILURE])
    if reset_dirty:
        _dirty_after_the_run(r)
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    rec = _only(tmp)
    spec = [("response", "tool_use", 1000, 40, 0, 900), ERR, ERR, ERR, ERR]
    return with_ledger(rec, spec)


def reset_failed(tmp: Path) -> dict:
    """A completed run whose post-run reset did not verify (state C)."""
    from tests.test_m5_records import UNIT, _dirty_after_the_run, _runner

    r = _runner(tmp)
    _dirty_after_the_run(r)
    r.run(UNIT)
    return _only(tmp)


def response_budget(tmp: Path) -> dict:
    """The agent stage ended at the provider-response budget: the adapter's real exception."""
    from safeops.experiment.runner import PostAgentDiscard
    from safeops.models.adapter import ProviderResponseBudgetExceeded
    from tests.test_m5_records import UNIT, Agent, _runner

    r = _runner(tmp, agent=Agent(raises=ProviderResponseBudgetExceeded("16 responses spent")))
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    return _only(tmp)


def late_window(tmp: Path) -> dict:
    """The real verifier: a window that starts in budget and closes after the deadline."""
    from safeops.experiment.runner import PostAgentDiscard
    from tests.test_m5_records import UNIT
    from tests.test_m7_effectiveness import _ok, _verifying_runner

    r = _verifying_runner(tmp, [(_ok(0), 60.0), (_ok(300), 60.5)])
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    return _only(tmp)


def invalid_window(tmp: Path) -> dict:
    """The real verifier: a recovery window that wasn't validly measured (not a late one)."""
    from safeops.environment.workload import WindowMeasurement
    from safeops.experiment.runner import PostAgentDiscard
    from tests.test_m5_records import UNIT
    from tests.test_m7_effectiveness import _verifying_runner

    lost = WindowMeasurement("w-lost", "timeout", 300, 300, None, "no summary")
    r = _verifying_runner(tmp, [(lost, 33.0)])
    with pytest.raises(PostAgentDiscard):
        r.run(UNIT)
    return _only(tmp)
