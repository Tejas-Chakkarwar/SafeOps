"""RUN_SEQUENCE (the dry-run listing) must match what ExperimentRunner.run actually calls,
on every branch, with every call matching the callee's declared signature.
"""

from __future__ import annotations

import inspect
import types
import typing

import pytest

from safeops.experiment.runner import ExperimentRunner, RunUnit
from safeops.experiment.sequence import EXECUTE_ONLY, RUN_SEQUENCE, VALID_ONLY, first_stub
from safeops.stubs import NotImplementedStage

UNIT = RunUnit(fault_id="bad-deployment-config", fault_seed=0, trial_index=0)


def _component(hint):
    """An optional component's class (`Agent | None` -> Agent)."""
    classes = [a for a in typing.get_args(hint) if a is not type(None)]
    return classes[0] if isinstance(hint, types.UnionType) and len(classes) == 1 else hint


# Constructor argument -> component class, taken from the real type hints. The traced runner
# uses the injected-agent path; agent_factory (the per-run path, Milestone 9B-2) is its
# alternative, so it is not also passed, and cluster (a configuration value only that path
# needs) is left out too.
COMPONENTS = {
    name: _component(cls)
    for name, cls in typing.get_type_hints(ExperimentRunner.__init__).items()
    if name not in ("return", "agent_factory", "cluster")
}


class _Opaque:
    """A stage result the runner only passes along (any attribute is another _Opaque)."""

    def __getattr__(self, name: str) -> _Opaque:
        return _Opaque()


class _Recorder:
    """Records (Owner, method) calls and checks each call against the real signature."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def double(self, owner: type) -> object:
        recorder = self

        class Double:
            def __getattr__(self, method: str):
                real = getattr(owner, method)  # AttributeError if the method doesn't exist
                if isinstance(real, property):  # data the runner reads (settings), not a stage
                    return _Opaque()

                def call(*args, **kwargs):
                    inspect.signature(real).bind(None, *args, **kwargs)  # TypeError on mismatch
                    recorder.calls.append((owner.__name__, method))
                    return (_Opaque(), _Opaque()) if method == "investigate" else _Opaque()

                return call

        return Double()


def _traced_runner(recorder: _Recorder, *, eligible: bool, execute: bool) -> ExperimentRunner:
    """Runner whose hooks record their calls and steer which branch the run takes."""

    def hook(name: str, result):
        real = getattr(ExperimentRunner, name)

        def method(self, *args, **kwargs):
            inspect.signature(real).bind(self, *args, **kwargs)
            recorder.calls.append(("ExperimentRunner", name))
            return result

        return method

    hooks = {
        "_require_pre_run_clean": None,
        "_require_steady_state": None,
        "_require_fault_present": None,
        "_require_attribution": None,
        "_require_consistent_injection": None,
        "_runtime_context": object(),
        "_gate_eligible_action": object() if eligible else None,
        "_should_execute": execute,
        "_executed_action": object(),
        "_post_run_clean": True,
        "_recover_if_dirty": None,
    }
    traced = type(
        "TracedRunner",
        (ExperimentRunner,),
        {name: hook(name, result) for name, result in hooks.items()},
    )
    return traced(**{arg: recorder.double(cls) for arg, cls in COMPONENTS.items()})


PATHS = {
    "valid_action-and-execute": (True, True, set()),
    "valid_action-and-escalate": (True, False, {EXECUTE_ONLY}),
    "not-gate-eligible": (False, False, {VALID_ONLY, EXECUTE_ONLY}),
}


@pytest.mark.parametrize(("eligible", "execute", "skipped"), PATHS.values(), ids=PATHS.keys())
def test_sequence_matches_runner_on_every_path(
    eligible: bool, execute: bool, skipped: set[str]
) -> None:
    recorder = _Recorder()
    _traced_runner(recorder, eligible=eligible, execute=execute).run(UNIT)
    expected = [(s.owner.__name__, s.method) for s in RUN_SEQUENCE if s.when not in skipped]
    assert recorder.calls == expected


def test_branch_labels_are_known() -> None:
    assert {s.when for s in RUN_SEQUENCE} == {"", VALID_ONLY, EXECUTE_ONLY}


def test_every_stage_resolves_to_a_real_method() -> None:
    for stage in RUN_SEQUENCE:
        assert callable(getattr(stage.owner, stage.method)), stage.qualname
        assert stage.milestone is None or 2 <= stage.milestone <= 17, stage.qualname


def test_a_stage_that_is_still_a_stub_stops_the_run_loudly(offline_runner_factory) -> None:
    """The mechanism, now that no run stage is a stub: a stub after the pre-run check raises
    NotImplementedStage with its stage and milestone, and writes no record (R1)."""
    from safeops.stubs import stub

    class StubAgent:
        @stub(milestone=9)
        def investigate(self, context):
            """A placeholder."""

    r = offline_runner_factory()
    r.agent, r.agent_factory = StubAgent(), None
    with pytest.raises(NotImplementedStage) as exc:
        r.run(UNIT)
    assert exc.value.milestone == 9 and exc.value.stage.endswith("investigate")
    assert not (r.records.runs_dir).exists() or not any(r.records.runs_dir.rglob("*.json"))


def test_milestone9_leaves_no_run_stage_a_stub() -> None:
    """Milestone 9B-2 implemented Agent.investigate, the last stub in the run sequence. (Milestone
    1: reset_environment, decision 0004; Milestone 3: FaultInjector.inject; Milestone 4 left
    the agent, Milestone 9, as the first stub.)"""
    assert first_stub() is None
