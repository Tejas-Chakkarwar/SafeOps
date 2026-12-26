"""Shared fakes for the M14B-4a-2 tests: the do-nothing record, do-nothing execution and the OD-1
platform reader. Offline: no provider, no cluster, no Docker; every file lives under a pytest
tmp_path.

`DFlow` is B3b-2a's PFlow (a fabricated opened final campaign over a retained successful
qualification) whose Phase-A block is fabricated complete with B1's committed event kinds (each
scheduled Phase-A unit reserved, admitted, started, completed and reconciled), so B1's next position
is the do-nothing block. The do-nothing service is the real `DoNothingCampaign` over it; only the
runner's cluster-facing parts (environment, workload, injector, effectiveness measurement) are the
established M9B-2/M14B fakes, and the record writer and strict validator are the real ones. The
B1-only do-nothing fixture (`m14b3b2b2_fakes.resolve_do_nothing`) is never used here: every
do-nothing outcome in these tests is produced by the real do-nothing runner, record writer and
orchestration."""

from __future__ import annotations

import uuid
from pathlib import Path

from m14b3a_fakes import real_runner
from m14b3b2a_fakes import PFlow, SeamEnvironment, _clocked

from safeops.analysis.rate_card import load_rate_cards
from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign.execution import do_nothing as dn
from safeops.experiment.campaign.manifest import EventKind
from safeops.experiment.campaign.schedule import Role, phase_a_positions
from safeops.experiment.campaign.state import load
from safeops.verify.effectiveness import EffectivenessVerifier, RecoveryMeasurementError
from tests.conftest import FakeInjector
from tests.test_m5_records import NOT_RECOVERED, Recovers
from tests.test_m9b1_adapter import Clock

PA = phase_a_positions()


class Tripwire:
    """Any attribute use is a failure: the do-nothing run must never reach this component."""

    def __init__(self, name: str, hits: list) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_hits", hits)

    def __getattr__(self, attr):
        self._hits.append((self._name, attr))
        raise AssertionError(f"the do-nothing run reached {self._name}.{attr}")


def complete_phase_a(flow: PFlow, *, cost: str = "0.04", count: int = len(PA)) -> None:
    """Fabricate the first `count` Phase-A units (default: the whole block) as B1 events (reserve,
    admit, start, completed outcome, reconciled accounting) in schedule order, validated once by
    B1's fold before it is written."""
    raw = flow.w.manifest.read_bytes()
    events = [dict(e) for e in mf.parse_manifest(raw)]
    opened = events[0]
    at = "2027-01-10T00:00:01Z"

    def add(kind, **fields):
        events.append(mf.make_event(kind, len(events), at, **fields))

    for i, p in enumerate(PA[:count]):
        rid = str(uuid.UUID(int=7 * 10**6 + i, version=4))
        run = str(uuid.UUID(int=8 * 10**6 + i, version=4))
        add(
            EventKind.ATTEMPT_RESERVED,
            reservation_id=rid,
            role=Role.PHASE_A.value,
            position=p.position,
            fault_id=p.fault_id,
            fault_seed=p.fault_seed,
            trial_index=p.trial_index,
            attempt_number=1,
            run_id=run,
            campaign_commit=opened["campaign_commit"],
            model_id=opened["model_id"],
            cluster_instance=opened["cluster_instance"],
        )
        add(EventKind.ADMISSION_ACCEPTED, reservation_id=rid)
        add(EventKind.ATTEMPT_STARTED, reservation_id=rid)
        add(
            EventKind.ATTEMPT_OUTCOME,
            reservation_id=rid,
            status="completed",
            record_path=f"runs/{run}.json",
            record_sha256="a" * 64,
            discard=None,
            no_record=None,
            reset_verified=True,
            recovered=False,
        )
        add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled", cost_usd=cost)
    new = b"".join(mf.serialize_event(e) for e in events)
    state = load(new, qualification_run_ids=frozenset({flow.qrid}))  # B1's fold first
    assert state.phase_a_complete() == (count == len(PA))
    flow.w.manifest.write_bytes(new)


class DFlow(PFlow):
    """PFlow with Phase A complete and the real do-nothing service over it. `dn_plan(*behaviours)`
    queues what the next do-nothing attempts do:
    - "recovers": completed, effective (the fabricated verifier recovers in the first window);
    - "no_recovery": completed, never recovered (three windows below min_successes);
    - "real_verifier": completed, measured by the real EffectivenessVerifier on the run's workload;
    - "dirty": pre-run dirty: ("pre_agent", "pre_run_dirty") discard, then the quarantine rebuild;
    - "dirty_post": completed with reset_verified false, then the quarantine rebuild;
    - "silent": silent non-injection: a pre-agent discard;
    - "attribution": the real attribution check fails on the fake snapshots: attribution_unverified;
    - "measure_fails": the recovery measurement raises: ("post_agent", "infrastructure_failure");
    - "provenance_fails": provenance capture raises before anything: no record;
    - "writer_fails": the record writer fails: no record;
    - "interrupt": KeyboardInterrupt during the stabilization wait: no record, the process dies."""

    def __init__(self, tmp_path: Path, *, phase_a: int | None = None, **kw) -> None:
        """`phase_a`: how many Phase-A units to fabricate (None: the whole block)."""
        super().__init__(tmp_path, **kw)
        self.dn_plans: list[str] = []
        self.dn_runners: list = []
        self.hits: list = []  # tripwire hits (must stay empty)
        count = len(PA) if phase_a is None else phase_a
        if count:
            complete_phase_a(self, count=count)
        self.dn = self.dn_service()

    def dn_plan(self, *behaviours: str) -> None:
        self.dn_plans.extend(behaviours)

    def dn_service(self) -> dn.DoNothingCampaign:
        return dn.DoNothingCampaign(
            campaign_dir=self.w.campaign,
            qualification_root=self.qw.root,
            conditions=self.conditions,
            evidence=self.evidence,
            rate_rows=load_rate_cards,
            instance=lambda: self.cluster,
            verifier=self.verifier(),
            runner_factory=self.dn_runner_factory,
            worker_environment=self.worker_environment,
            physical=self.physical,
            environ=self.environ,
            clock=self.wall,
            new_id=self.new_id,
            checkpoint=lambda name: self.checkpoint(name),
        )

    def dn_runner_factory(self, wiring: dn.DoNothingWiring) -> dn.DoNothingRunner:
        behaviour = self.dn_plans.pop(0) if self.dn_plans else "recovers"
        clock = Clock()
        inner = real_runner(wiring.records_dir, wiring.agent_factory, clock, is_pilot_run=False)
        # Everything an agent-side stage would touch is a tripwire: the do-nothing run never
        # reaches the parser, the extractor, the shadow gates, the gate, the executor or harm.
        for name in ("parser", "extractor", "shadow_gates", "gate", "executor", "harm"):
            setattr(inner, name, Tripwire(name, self.hits))
        inner._runtime_context = Tripwire("runtime_context", self.hits)
        inner._agent_for_run = Tripwire("agent_for_run", self.hits)
        if behaviour != "attribution":
            # The fake snapshots are bad-deployment-config's (conftest); every other fault's
            # attribution would fail on them, so it is faked here as PFlow does.
            inner._require_attribution = lambda *a, **k: None
        if behaviour == "silent":
            inner.injector = FakeInjector(present=False)
        if behaviour == "no_recovery":
            inner.effectiveness = Recovers(NOT_RECOVERED)
        if behaviour == "measure_fails":
            inner.effectiveness = Recovers(raises=RecoveryMeasurementError("window not measured"))
        if behaviour == "real_verifier":
            inner.effectiveness = EffectivenessVerifier(workload=inner.workload, clock=clock)
        if behaviour == "provenance_fails":

            def no_provenance(unit):
                raise RuntimeError("provenance could not be captured")

            inner.records.capture_provenance = no_provenance
        env = SeamEnvironment(
            wiring.quarantine.rebuild, marker=self.marker, clean=behaviour != "dirty"
        )
        env.clock = clock
        if behaviour == "dirty_post":
            real_reset = env.reset_environment
            calls = {"n": 0}

            def reset_then_dirty():
                calls["n"] += 1
                real_reset()
                if calls["n"] > 1:  # the post-run cleanup's reset leaves drift behind
                    env.clean = False

            env.reset_environment = reset_then_dirty
        if behaviour == "interrupt":

            def interrupted():
                raise KeyboardInterrupt

            env.wait_stabilization_window = interrupted
            inner.environment = env
        else:
            inner.environment = _clocked(env, clock)
        wiring.quarantine.env = inner.environment
        writer = dn.DoNothingRecordWriter(wiring.do_nothing_dir, clock=self.wall)
        if behaviour == "writer_fails":

            def broken(**fields):
                raise dn.DoNothingWriteError("the record could not be written")

            writer.finalize = broken
        runner = dn.DoNothingRunner(inner, writer)
        self.dn_runners.append(runner)
        return runner

    # reading -----------------------------------------------------------------------------------

    def dn_dir(self) -> Path:
        return self.w.campaign / dr.RECORDS_DIR

    def dn_reservations(self) -> list[dict]:
        return [
            e
            for e in self.events()
            if e["kind"] == "attempt_reserved" and e["role"] == "do_nothing"
        ]

    def dn_outcomes(self) -> list[dict]:
        ids = {e["reservation_id"] for e in self.dn_reservations()}
        return [
            e
            for e in self.events()
            if e["kind"] == "attempt_outcome" and e["reservation_id"] in ids
        ]


__all__ = ["PA", "DFlow", "Tripwire", "complete_phase_a"]
