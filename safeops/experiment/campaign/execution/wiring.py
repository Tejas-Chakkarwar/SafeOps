"""The A11 runner lifecycle and the final record path (decision 0047 A11, A2, §8, §11).

**Conditions once per process, a fresh runner per attempt (A11).** `ProcessConditions` loads
and binds the frozen cluster configuration, policy, topology condition and adapter provenance
exactly once per process (decision 0025's topology-once rule; a new process binds again). Every
admitted attempt gets a fresh `ExperimentRunner` from `runner.wire_runner` over those
already-bound objects: no client-holding component is ever reused across attempts, rebuilds or
restarts, and no configuration file is read again.

**The final record path (A2, Q-A).** This module is the only place in SafeOps that writes
`is_pilot_run = false`: the dedicated campaign command family's path (§8, D6). Ordinary
`safeops run` still goes through `runner.build_runner()` with `is_pilot_run = true`. The
qualification uses this same final path (Q-A); its records are routed to its own qualification
directory, and its qualification identity is its own manifest, never this flag.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from safeops.experiment.runner import (
    BoundConditions,
    ExperimentRunner,
    bind_conditions,
    wire_runner,
)


class WiringError(RuntimeError):
    """A runner that isn't a fresh, correctly routed final-path runner for this attempt."""


class ProcessConditions:
    """The frozen conditions, bound once per process (A11)."""

    def __init__(self, bind: Callable[[], BoundConditions] = bind_conditions) -> None:
        self._bind = bind
        self._bound: BoundConditions | None = None
        self.binds = 0

    def bound(self) -> BoundConditions:
        if self._bound is None:
            self._bound = self._bind()
            self.binds += 1
        return self._bound


@dataclass(frozen=True)
class AttemptWiring:
    """What one attempt's fresh runner is wired with: its reserved run id, where its record and
    its executor audit go, and its journaled, marker-guarded agent factory."""

    run_id: str
    records_dir: Path
    audit_root: Path
    agent_factory: Callable


def final_runner(conditions: ProcessConditions, wiring: AttemptWiring) -> ExperimentRunner:
    """A fresh runner for one attempt on the final record path (0047 §8, A2, A11)."""
    return wire_runner(
        conditions.bound(),
        is_pilot_run=False,
        runs_dir=wiring.records_dir,
        audit_root=wiring.audit_root,
        agent_factory=wiring.agent_factory,
    )


class RunnerLifecycle:
    """Builds one fresh runner per attempt and refuses any runner that is reused, routed
    elsewhere, not on the final record path, or not holding this attempt's agent factory."""

    def __init__(self, factory: Callable[[AttemptWiring], ExperimentRunner]) -> None:
        self._factory = factory
        self._seen: list[ExperimentRunner] = []  # kept alive, so identity can't be recycled
        self.built = 0

    def runner_for(self, wiring: AttemptWiring) -> ExperimentRunner:
        runner = self._factory(wiring)
        self.built += 1
        if any(runner is old for old in self._seen):
            raise WiringError("a runner was reused across attempts (A11: a fresh runner each)")
        self._seen.append(runner)
        records = runner.records
        if Path(records.runs_dir) != Path(wiring.records_dir):
            raise WiringError("the attempt's record would not go to its own record directory")
        if getattr(records.provenance, "is_pilot_run", None) is not False:
            raise WiringError("the attempt's runner is not on the final record path (A2)")
        if runner.agent_factory is not wiring.agent_factory:
            raise WiringError("the runner's agent stage is not this attempt's guarded factory")
        return runner
