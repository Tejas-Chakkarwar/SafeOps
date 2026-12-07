"""Offline rigs for the M11B-4c smoke (decision 0040). No provider, no cluster, no credential.

- The M11C surface is real B-4b evidence: all four families qualified once per session by the
  B-4b family rig (fabricated cluster, real harness and store), copied per test, and judged by
  B-4b's own `family_state`.
- Each attempt runs the production ExperimentRunner and the production agent loop over the
  in-process SDK transport (tests/test_m9b1_adapter.py's Server), through the smoke's
  journaling recorder and guarded client. The parser, extractor, gate, writer and V4 validator
  are real; the environment, workload, injector and harm are the M9B-2 fakes.
"""

from __future__ import annotations

import itertools
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from safeops.agent.parser import ProposalParser
from safeops.cluster import load_cluster_config
from safeops.experiment.consistency import ReadPathCheck
from safeops.experiment.qualification.invalidation import affected
from safeops.experiment.qualification.state import QualificationStore, family_state
from safeops.experiment.records import RunRecordWriter
from safeops.experiment.runner import ExperimentRunner
from safeops.experiment.smoke.accounting import Relation
from safeops.experiment.smoke.coordinator import SmokeCoordinator, point_audit
from safeops.experiment.smoke.journal import smoke_agent_factory
from safeops.faults.alerts import AlertGenerator
from safeops.features.extractor import RiskFeatureExtractor
from safeops.gate.always_act import AlwaysActGate
from safeops.gate.shadow import ShadowGateScorer
from tests.conftest import FakeInjector, FakeWorkload
from tests.m8_fixtures import CONDITION
from tests.m11b4b_fakes import COMMIT, INFRA, family_rig, passing_evidence
from tests.test_m5_records import Fixed, Rec, Recovers
from tests.test_m8_integration import POLICY, unwired_executor
from tests.test_m9b1_adapter import Clock, ok, status, stream_events
from tests.test_m9b1_adapter import Server as _Server
from tests.test_m9b2_loop import ClockedEnvironment, Sleeps, SurfaceProvenance, proposal, tool

CLUSTER = load_cluster_config()
START = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)  # after every rate-card edition
ROLLBACK = {
    "type": "rollback_deployment",
    "target": {"kind": "Deployment", "ns": "testbed", "name": "orders"},
    "params": {"to_revision": 1},
}


class SimulatedKill(BaseException):  # noqa: N818 - a process death, not an error
    """The process dies here: nothing after it runs, no finally-free code path completes."""


def answer(text: str, usage: dict | None = None):
    blocks = [{"type": "thinking", "signature": "S"}, {"type": "text", "text": text}]
    return ok(stream_events(blocks, "end_turn", usage=usage))


def tool_use(n: int = 1, usage: dict | None = None):
    if usage is None:
        return tool(n=n)
    blocks = [
        {"type": "thinking", "signature": f"S{n}"},
        {
            "type": "tool_use",
            "id": f"toolu_{n}",
            "name": "get_pods",
            "input": {"namespace": "testbed"},
        },
    ]
    return ok(stream_events(blocks, "tool_use", usage=usage))


def no_action():
    return answer(proposal())


def valid_action():
    return answer(proposal(ROLLBACK, evidence=[1]))


def usage(output: int, *, read: int = 0, created: int = 0, inp: int = 10) -> dict:
    return {
        "input_tokens": inp,
        "output_tokens": output,
        "cache_creation_input_tokens": created,
        "cache_read_input_tokens": read,
    }


def bad_request():
    return status(400, "invalid_request_error")  # non-transient: one provider_error row


def build_qualified(tmp_path_factory) -> Path:
    """C1-C4 qualified at COMMIT on INFRA, by the B-4b harness itself (built once)."""
    root = tmp_path_factory.mktemp("qualified")
    with pytest.MonkeyPatch.context() as mp:
        passing_evidence(mp)
        rig = family_rig(root)
        for family in ("C1", "C2", "C3", "C4"):
            rig.harness.run_family(family, rig.harness.global_preflight())
    return root / "m11c"


class Surface:
    """The qualification state as the harness reads it: family_state over the store, at the
    source's commit, with an invalidation function for a change since a run."""

    def __init__(self, store_root: Path) -> None:
        self.store = QualificationStore(store_root)
        self.source = (COMMIT, True)
        self.infra: str | None = INFRA
        self.changed: frozenset | None = frozenset()  # None: the diff can't be read

    def invalidation(self, old: str):
        if self.changed is None:
            raise RuntimeError("git diff unreadable")
        from safeops.experiment.qualification.invalidation import Invalidation

        return Invalidation(frozenset(self.changed), ()) if self.changed else affected([])

    def state(self, family: str):
        return family_state(
            self.store,
            family,
            commit=self.source[0],
            infrastructure_id=self.infra,
            invalidation=self.invalidation,
        )


class WallClock:
    def __init__(self, t: datetime = START) -> None:
        self.t = t

    def __call__(self) -> datetime:
        self.t += timedelta(seconds=1)
        return self.t


class CommitProvenance(SurfaceProvenance):
    """The production surface provenance, on the qualified commit with a clean tree."""

    commit = COMMIT

    def collect(self) -> dict:
        return {**super().collect(), "safeops_commit": self.commit, "safeops_tree_dirty": False}


class SmokeRig:
    """A coordinator over a temporary smoke root, a copied qualified M11C store and the real
    runner. Queue each attempt's provider responses with ``script``."""

    def __init__(self, tmp_path: Path, qualified: Path, *, executor=None) -> None:
        store = tmp_path / "m11c"
        shutil.copytree(qualified, store)
        self.surface = Surface(store)
        self.root = tmp_path / "v4-smoke"
        self.campaign = tmp_path / "campaign-runs"
        self.campaign.mkdir()
        (self.campaign / "existing.json").write_text("{}\n")
        self.manifest = tmp_path / "state" / "pilot-manifest.json"
        self.manifest.parent.mkdir()
        self.manifest.write_text('{"events": []}\n')
        self.clock = WallClock()
        self.ids = itertools.count(1)
        self.responses: list = []
        self.servers: list = []
        self.runners: list = []
        self.executor = executor
        self.history: dict[str, tuple[str, ...]] = {COMMIT: ()}  # a fake git DAG: commit -> parents
        self.mutate = None  # a hook applied to each runner built (a stage that fails, say)
        self.contexts: list = []  # every IncidentRuntimeContext the runner built
        self.coordinator = self.new_coordinator()

    def new_coordinator(self) -> SmokeCoordinator:
        """A fresh coordinator over the same disk: nothing carried in memory."""
        return SmokeCoordinator(
            root=self.root,
            source=lambda: self.surface.source,
            state=self.surface.state,
            infrastructure_id=lambda: self.surface.infra,
            runner_factory=self.runner_factory,
            campaign_runs_dir=lambda: self.campaign,
            pilot_manifest=lambda: self.manifest,
            relation=self.relation,
            wall_clock=self.clock,
            new_id=lambda: uuid.UUID(int=next(self.ids), version=4),
        )

    def commit(self, sha: str, *parents: str) -> str:
        """A commit in the fake history; its parent defaults to the current HEAD."""
        self.history[sha] = parents or (self.surface.source[0],)
        return sha

    def land(self, sha: str, *parents: str) -> str:
        """A commit that becomes the current, clean HEAD (a repair landing, say)."""
        self.commit(sha, *parents)
        self.surface.source = (sha, True)
        return sha

    def relation(self, ancestor: str, descendant: str) -> Relation:
        """git's ancestor-or-equal over the fake history; a commit it doesn't hold is UNKNOWN."""
        if ancestor not in self.history or descendant not in self.history:
            return Relation.UNKNOWN
        seen, todo = set(), [descendant]
        while todo:
            c = todo.pop()
            if c == ancestor:
                return Relation.YES
            if c not in seen:
                seen.add(c)
                todo.extend(self.history.get(c, ()))  # a missing parent ends the walk
        return Relation.NO

    def script(self, *responses) -> None:
        self.responses = list(responses)

    def runner_factory(self, records_dir: Path, journal) -> ExperimentRunner:
        clock = Clock()
        server = _Server(*self.responses, clock=clock, request_s=1.5)
        self.servers.append(server)
        extractor, shadow = RiskFeatureExtractor(POLICY), ShadowGateScorer(POLICY)
        runner = ExperimentRunner(
            environment=ClockedEnvironment(clock),
            workload=FakeWorkload(),
            injector=FakeInjector(),
            alerts=AlertGenerator(namespace="testbed"),
            agent_factory=smoke_agent_factory(
                journal, client=server.client(), monotonic=clock, sleep=Sleeps(clock)
            ),
            cluster=CLUSTER,
            parser=ProposalParser(),
            extractor=extractor,
            shadow_gates=shadow,
            gate=AlwaysActGate(),
            executor=self.executor or unwired_executor(),
            effectiveness=Recovers(),
            harm=Fixed(Rec({"harmful": False, "harm_violations": []})),
            records=RunRecordWriter(
                runs_dir=records_dir,
                provenance=CommitProvenance(),
                read_path=ReadPathCheck(extractor, shadow, CONDITION),
            ),
            topology=CONDITION.topology,
        )
        runner._monotonic = clock
        point_audit(runner, records_dir)  # as production_runner does
        real_context = runner._runtime_context

        def context(alert):
            self.contexts.append(real_context(alert))
            return self.contexts[-1]

        runner._runtime_context = context
        if self.mutate is not None:
            self.mutate(runner)
        self.runners.append(runner)
        return runner

    def declare(self, identifier: str = "smoke-workspace-m11d") -> None:
        self.coordinator.declare_isolation(
            identifier=identifier,
            window_start=START,
            dedicated=True,
            no_unrelated_workload=True,
            identifier_non_secret=True,
            usage_inspectable=True,
            note="dedicated workspace for the M11D smoke",
        )

    def state(self):
        return self.new_coordinator().scan()

    def attempt_ids(self) -> list[str]:
        return [a.attempt_id for a in self.state().attempts]

    def files(self) -> list[Path]:
        return sorted(p for p in self.root.rglob("*") if p.is_file())


def review(rig, attempt_id: str, disposition: str = "no_repair", **kw):
    """The owner's failure review of an attempt that didn't succeed."""
    if disposition == "no_repair":
        kw.setdefault("reason", "offline test: the failure needs no code or configuration repair")
    return rig.new_coordinator().review_failure(
        attempt_id=attempt_id, disposition=disposition, **kw
    )


def fail_parse(runner) -> None:
    """A stage failure after a real provider response: the attempt closes, unsuccessful."""
    from tests.test_m5_records import Fixed

    runner.parser = Fixed(raises=RuntimeError("parser failure"))
