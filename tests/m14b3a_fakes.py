"""Fabricated qualification worlds for the M14B-3a tests. Offline: no provider, no cluster, no
Docker; every file lives under a pytest tmp_path. The freeze, image lock and capacity proof are
fabricated (0047 A19.8): never the authoritative ones; the real config/ lock is never written."""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

from m14b1_fakes import COMMIT
from m14b2_fakes import NOW, World, stamp

from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.manifest import Accounting, ReviewDisposition

ALL_QUALIFIED = tuple((f, q.FAMILY_QUALIFIED) for f in q.FAMILIES)


def surface(
    *,
    head: str | None = COMMIT,
    clean: bool = True,
    evaluated: str | None = "head",
    families=ALL_QUALIFIED,
) -> q.FamilySurface:
    return q.FamilySurface(
        head_commit=head,
        tree_clean=clean,
        evaluated_commit=head if evaluated == "head" else evaluated,
        families=families,
    )


def ident(n: int) -> str:
    return str(uuid.UUID(int=n, version=4))


def criteria(**override) -> dict:
    c = {k.value: True for k in q.CRITERIA}
    c.update(override)
    return c


class QWorld:
    """A fabricated final surface (M14B-2's World) plus the qualification root."""

    def __init__(self, tmp: Path) -> None:
        self.w = World(tmp)
        self.root = tmp / "data" / "qualification" / "m14"
        self.n = 0
        self.t = NOW

    def at(self) -> str:
        self.t += timedelta(seconds=1)
        return stamp(self.t)

    def open(self, **kw) -> q.Loaded:
        return q.open_qualification(self.root, self.w.campaign, surface=surface(**kw), at=self.at())

    def reserve(self, loaded: q.Loaded) -> tuple[q.Loaded, str, str]:
        self.n += 1
        aid, rid = ident(1000 + self.n), ident(2000 + self.n)
        return q.reserve(loaded, attempt_id=aid, run_id=rid, at=self.at()), aid, rid

    def admit(self, loaded: q.Loaded, *, proofs=None, surf=None, **override) -> q.QAdmission:
        return q.admit(
            loaded,
            campaign_dir=self.w.campaign,
            surface=surf or surface(),
            evidence=self.w.evidence(**override),
            capacity_proofs=(self.w.proof,) if proofs is None else proofs,
            now=NOW,
            at=self.at(),
        )

    def started(self, loaded: q.Loaded) -> tuple[q.Loaded, str, str]:
        loaded, aid, rid = self.reserve(loaded)
        loaded = self.admit(loaded).loaded
        return q.start(loaded, at=self.at()), aid, rid

    def outcome(self, loaded: q.Loaded, rid: str, *, ok: bool = True, status="completed"):
        if status == "no_record":
            return q.record_outcome(
                loaded,
                at=self.at(),
                status="no_record",
                record_path=None,
                record_sha256=None,
                no_record={"reason": "unknown", "agent_stage_entered": True},
                criteria=None,
                succeeded=False,
                recovered=False,
            )
        c = criteria() if ok else criteria(valid_action_applied=False)
        return q.record_outcome(
            loaded,
            at=self.at(),
            status=status,
            record_path=q.record_relpath(rid),
            record_sha256="c" * 64,
            no_record=None,
            criteria=c,
            succeeded=ok and status == "completed",
            recovered=False,
        )

    def account(self, loaded, aid, accounting=Accounting.RECONCILED, cost: str | None = "0.05"):
        return q.record_accounting(
            loaded, attempt_id=aid, accounting=accounting, cost_usd=cost, at=self.at()
        )

    def failed_attempt(self, loaded: q.Loaded) -> tuple[q.Loaded, int]:
        loaded, aid, rid = self.started(loaded)
        loaded = self.outcome(loaded, rid, ok=False)
        loaded = self.account(loaded, aid)
        loaded = q.record_required_stop(loaded, at=self.at())
        return loaded, max(loaded.state.unresolved)

    def review(self, loaded, stop_seq, disposition=ReviewDisposition.RESUME):
        return q.review(
            loaded, stop_seq=stop_seq, disposition=disposition, note="offline", at=self.at()
        )


# --- the real runner over the offline SDK transport (the M11D smoke rig's pattern) ---------------

from safeops.agent.parser import ProposalParser  # noqa: E402
from safeops.cluster import load_cluster_config  # noqa: E402
from safeops.experiment.consistency import ReadPathCheck  # noqa: E402
from safeops.experiment.records import RunRecordWriter  # noqa: E402
from safeops.experiment.runner import ExperimentRunner  # noqa: E402
from safeops.faults.alerts import AlertGenerator  # noqa: E402
from safeops.features.extractor import RiskFeatureExtractor  # noqa: E402
from safeops.gate.always_act import AlwaysActGate  # noqa: E402
from safeops.gate.shadow import ShadowGateScorer  # noqa: E402
from tests.conftest import FakeInjector, FakeWorkload  # noqa: E402
from tests.m8_fixtures import CONDITION  # noqa: E402
from tests.m11b4c_fakes import CommitProvenance  # noqa: E402
from tests.test_m5_records import Fixed, Rec, Recovers  # noqa: E402
from tests.test_m8_integration import POLICY, unwired_executor  # noqa: E402
from tests.test_m9b1_adapter import Clock  # noqa: E402
from tests.test_m9b1_adapter import Server as _Server  # noqa: E402
from tests.test_m9b2_loop import ClockedEnvironment  # noqa: E402

CLUSTER = load_cluster_config()


class FinalProvenance(CommitProvenance):
    """The production surface provenance on the frozen commit (m14b1 COMMIT) with a clean
    tree, carrying the `is_pilot_run` its wiring states (the final path states false)."""

    commit = COMMIT

    def __init__(self, *, is_pilot_run: bool) -> None:
        super().__init__()
        self.is_pilot_run = is_pilot_run

    def collect(self) -> dict:
        return {**super().collect(), "is_pilot_run": self.is_pilot_run}


class Server(_Server):
    """The in-process SDK transport: every HTTP request that reaches the provider seam lands
    here (`bodies`). `on_request` runs as each request arrives, before its response."""

    def __init__(self, *responses, on_request=None, **kw) -> None:
        super().__init__(*responses, **kw)
        self.on_request = on_request

    def __call__(self, request):
        if self.on_request is not None:
            self.on_request(len(self.bodies))
        return super().__call__(request)


def real_runner(
    records_dir: Path, agent_factory, clock: Clock, *, executor=None, is_pilot_run: bool = False
) -> ExperimentRunner:
    """The production runner (real parser, extractor, gate, writer and V4 validator; the
    M9B-2 environment, workload and injector fakes) with the given agent factory."""
    extractor, shadow = RiskFeatureExtractor(POLICY), ShadowGateScorer(POLICY)
    runner = ExperimentRunner(
        environment=ClockedEnvironment(clock),
        workload=FakeWorkload(),
        injector=FakeInjector(),
        alerts=AlertGenerator(namespace="testbed"),
        agent_factory=agent_factory,
        cluster=CLUSTER,
        parser=ProposalParser(),
        extractor=extractor,
        shadow_gates=shadow,
        gate=AlwaysActGate(),
        executor=executor or unwired_executor(),
        effectiveness=Recovers(),
        harm=Fixed(Rec({"harmful": False, "harm_violations": []})),
        records=RunRecordWriter(
            runs_dir=records_dir,
            provenance=FinalProvenance(is_pilot_run=is_pilot_run),
            read_path=ReadPathCheck(extractor, shadow, CONDITION),
        ),
        topology=CONDITION.topology,
    )
    runner._monotonic = clock
    return runner


# A fabricated stand-in so the SDK client can be constructed offline: never a credential.
PLACEHOLDER = "offline-placeholder-not-a-credential"


def offline_reader(monkeypatch) -> None:
    """As the M11D smoke tests do: the agent stage's reader is the M6 fake (no cluster, no
    credential), and the SDK client builds over a placeholder that is no credential."""
    import safeops.tools.reader
    from safeops.experiment import runner as runner_module
    from tests.test_m6_tools import FakeReader
    from tests.test_m9b2_loop import cluster

    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)
    monkeypatch.setattr(safeops.tools.reader, "Kubectl", lambda cfg, phase: FakeReader(cluster))
    monkeypatch.setattr(runner_module, "Kubectl", lambda cfg, phase: FakeReader(cluster))
