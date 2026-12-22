"""M14B-3a step 5: the qualification service end to end, offline (decision 0047 §10, §11; A2,
A11, A18, A19.1-A19.4, A19.7). The real qualification manifest, M14B-2 admission, A11 wiring,
durable marker and journal, guarded provider seam, production agent loop and adapter (over the
in-process SDK transport), production ExperimentRunner, writer, V4 validator, §10 criteria, the
real one-record replay (tests may import replay; production wires it from the CLI in M14B-3b),
pricing, reconciliation and STOP/review. Fabricated freeze, image lock and capacity proof only
(A19.8); the environment, workload, injector and harm are the M9B-2 fakes; no cluster contact."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path

import pytest
from m14b1_fakes import Log
from m14b2_fakes import NOW, World, stamp
from m14b3a_fakes import Server, offline_reader, real_runner, surface
from test_m14b1_population import Campaign

from safeops.analysis.rate_card import load_rate_cards
from safeops.experiment import replay as rp
from safeops.experiment.campaign import durable as du
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.evidence import CAPACITY_FILENAME
from safeops.experiment.campaign.execution import identity as idn
from safeops.experiment.campaign.execution import provider as pv
from safeops.experiment.campaign.execution import qualify as qs
from safeops.experiment.campaign.execution import wiring as wi
from safeops.experiment.campaign.manifest import Accounting, ReviewDisposition
from safeops.experiment.campaign.population import PopulationError, build_population
from safeops.experiment.campaign.state import StateError
from tests.m8_executor_fakes import Rig as ExecutorRig
from tests.m11b4c_fakes import bad_request, no_action, tool_use, usage, valid_action
from tests.test_m9b1_adapter import Clock, status
from tests.test_m9b2_loop import Sleeps

R, T = ReviewDisposition.RESUME, ReviewDisposition.TERMINATE
SUCCESS = (tool_use(1, usage(5)), valid_action)


class KeysOnly(Mapping):
    def __init__(self, *names: str) -> None:
        self._names = names

    def __getitem__(self, key):
        raise AssertionError("an environment value was read")

    def __iter__(self):
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)


def one_record_replay(population: Path, runs: Path, out: Path) -> bool:
    return rp.replay(population, runs, out).artifact["cohort"]["n"] == 1


class Flow:
    """One fabricated final surface and a qualification service over it. `script(*responses)`
    queues the provider responses of the next attempt (callables are built per attempt)."""

    def __init__(self, tmp_path: Path, *, conditions=None, environ=None) -> None:
        self.tmp = tmp_path
        self.w = World(tmp_path)
        (self.w.campaign / CAPACITY_FILENAME).write_bytes(self.w.proof)
        self.root = tmp_path / "data" / "qualification" / "m14"
        self.surface = surface()
        self.t = NOW
        self.ids = 0
        self.scripts: list[tuple] = []
        self.servers: list[Server] = []
        self.runners: list = []
        self.clock = None
        self.conditions = conditions or wi.ProcessConditions()
        self.environ = environ or KeysOnly("PATH", idn.PROVIDER_KEY_ENV)
        self.replays: list[Path] = []
        self.svc = self.service()

    def service(self, qdir=None) -> qs.QualificationService:
        return qs.QualificationService(
            root=self.root,
            campaign_dir=self.w.campaign,
            conditions=self.conditions,
            surface=lambda: self.surface,
            evidence=lambda: self.w.evidence(),
            replay_integrity=self.replay,
            rate_rows=load_rate_cards,
            runner_factory=self.runner_factory,
            agent_factory=self.agent_factory,
            environ=self.environ,
            clock=self.wall,
            new_id=self.new_id,
            qdir=qdir,
        )

    def wall(self):
        self.t += timedelta(seconds=1)
        return self.t

    def new_id(self) -> str:
        self.ids += 1
        return str(uuid.UUID(int=500 + self.ids, version=4))

    def replay(self, population, runs, out) -> bool:
        self.replays.append(Path(out))
        return one_record_replay(population, runs, out)

    def script(self, *responses) -> None:
        self.scripts.append(responses)

    def agent_factory(self, marker, journal):
        self.clock = Clock()
        responses = [r() if callable(r) else r for r in self.scripts.pop(0)]
        server = Server(*responses, clock=self.clock, request_s=1.5)
        self.servers.append(server)
        return pv.guarded_agent_factory(
            marker, journal, client=server.client(), monotonic=self.clock, sleep=Sleeps(self.clock)
        )

    def runner_factory(self, wiring):
        # The production final path decides the provenance; this fake runner only carries it.
        production = wi.final_runner(self.conditions, wiring)
        runner = real_runner(
            wiring.records_dir,
            wiring.agent_factory,
            self.clock,
            executor=ExecutorRig([]).executor,
            is_pilot_run=production.records.provenance.is_pilot_run,
        )
        self.runners.append(runner)
        return runner

    def open(self) -> q.Loaded:
        return self.svc.open()

    def loaded(self) -> q.Loaded:
        return self.svc.load()

    def record(self, rid: str) -> dict:
        return json.loads((self.svc.qdir / q.record_relpath(rid)).read_text())

    def stop_seq(self) -> int:
        return max(self.loaded().state.unresolved)


@pytest.fixture
def flow(tmp_path, monkeypatch) -> Flow:
    offline_reader(monkeypatch)
    return Flow(tmp_path)


# --- the nominal success -------------------------------------------------------------------------


def test_a_successful_qualification_end_to_end(flow) -> None:
    flow.open()
    flow.script(*SUCCESS)
    result = flow.svc.attempt()
    assert result.admitted and result.status == "completed" and result.succeeded
    assert all(result.criteria.values()) and result.accounting is Accounting.RECONCILED
    s = flow.loaded().state
    assert s.started == 1 and s.closed["basis"] == "succeeded"
    assert [e["kind"] for e in q.parse(flow.loaded().raw)] == [
        "qualification_opened",
        "attempt_reserved",
        "admission_accepted",
        "attempt_started",
        "attempt_outcome",
        "attempt_accounted",
        "qualification_closed",
    ]
    record = flow.record(result.run_id)
    assert record["provenance"]["is_pilot_run"] is False  # qualification uses Q-A
    assert (record["unit"]["fault_id"], record["unit"]["trial_index"]) == (
        "bad-deployment-config",
        0,
    )
    assert record["run_id"] == result.run_id
    adir = q.attempt_dir(flow.svc.qdir, result.attempt_id)
    assert (
        du.AgentStageMarker(
            adir, attempt_id=result.attempt_id, run_id=result.run_id, clock=lambda: ""
        ).state()
        is du.MarkerState.PRESENT
    )
    rows = du.read_journal(adir, attempt_id=result.attempt_id, run_id=result.run_id)
    assert list(rows) == record["model_calls"] and len(flow.servers[0].bodies) == 2
    assert len(flow.replays) == 1 and flow.replays[0].exists()
    with pytest.raises(q.QualificationRefused):
        flow.svc.attempt()  # a success closes the qualification; nothing follows


def test_effectiveness_and_harm_never_decide_success(flow, monkeypatch) -> None:
    from tests.test_m5_records import NOT_RECOVERED, Fixed, Rec, Recovers

    real = flow.runner_factory

    def worse(wiring):
        r = real(wiring)
        r.effectiveness = Recovers(NOT_RECOVERED)
        r.harm = Fixed(Rec({"harmful": True, "harm_violations": [{"rule": "replicas_safe_range"}]}))
        return r

    flow.runner_factory = worse
    flow.svc = flow.service()
    flow.open()
    flow.script(*SUCCESS)
    result = flow.svc.attempt()
    record = flow.record(result.run_id)
    assert record["outcome"]["effective"] is False and record["outcome"]["harmful"] is True
    assert result.succeeded and flow.loaded().state.closed["basis"] == "succeeded"


# --- failed attempts, STOP, review, the three-attempt cap ----------------------------------------


def test_a_no_action_attempt_fails_and_stops_for_review(flow) -> None:
    flow.open()
    flow.script(no_action)
    result = flow.svc.attempt()
    assert result.status == "completed" and not result.succeeded
    assert result.criteria["valid_action_applied"] is False
    s = flow.loaded().state
    assert s.started == 1 and list(s.unresolved) and s.closed is None
    stop = q.parse(flow.loaded().raw)[flow.stop_seq()]
    assert stop["reasons"] == ["qualification_attempt_failed"]
    with pytest.raises(q.QualificationRefused):
        flow.svc.attempt()  # never automatically continued


def test_three_failed_attempts_then_terminate_closes_failed(flow) -> None:
    flow.open()
    for n in range(3):
        flow.script(no_action)
        flow.svc.attempt()
        if n < 2:
            flow.svc.review(stop_seq=flow.stop_seq(), disposition=R, note="retry")
    assert flow.loaded().state.started == 3
    with pytest.raises(q.QualificationRefused, match="fewer than 3"):
        flow.svc.review(stop_seq=flow.stop_seq(), disposition=R, note="a fourth?")
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=T, note="three failed")
    flow.svc.close_failed()
    assert flow.loaded().state.closed["basis"] == "failed"
    flow.script(*SUCCESS)
    with pytest.raises(q.QualificationRefused):
        flow.svc.attempt()
    assert len(flow.servers) == 3  # never a fourth provider-backed attempt


def test_resume_then_success_on_the_second_attempt(flow) -> None:
    flow.open()
    flow.script(no_action)
    flow.svc.attempt()
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=R, note="structural retry")
    flow.script(*SUCCESS)
    result = flow.svc.attempt()
    assert result.succeeded and flow.loaded().state.started == 2
    assert flow.loaded().state.closed["basis"] == "succeeded"


# --- admission: refusals consume nothing; reviewed boundary; C1-C4; Q7 ---------------------------


def test_a_missing_provider_variable_is_a_refusal_that_consumes_nothing(
    tmp_path, monkeypatch
) -> None:
    offline_reader(monkeypatch)
    f = Flow(tmp_path, environ=KeysOnly("PATH"))
    f.open()
    result = f.svc.attempt()
    assert not result.admitted and f.loaded().state.started == 0
    stop = q.parse(f.loaded().raw)[-1]
    assert stop["reasons"] == ["freeze_or_provenance_mismatch"]
    assert "provider_identity_missing" in stop["detail"]
    assert f.servers == [] and f.runners == []  # nothing ran, no provider request


def test_a_c1_to_c4_failure_refuses_before_anything_is_recorded(flow) -> None:
    flow.open()
    before = flow.loaded().raw
    flow.surface = surface(families=(("C1", "qualified"),))
    with pytest.raises(q.QualificationRefused, match="not QUALIFIED"):
        flow.svc.attempt()
    assert flow.loaded().raw == before and flow.runners == []


def test_an_expired_credential_refusal_then_resume_reevaluates(flow) -> None:
    flow.open()
    good = flow.w.evidence
    flow.w.evidence = lambda **kw: {
        **good(**kw),
        "cluster_credentials": [
            {"name": n, "issued_at": stamp(NOW - timedelta(days=9)), "expires_at": stamp(NOW)}
            for n in ("harness", "reader", "executor")
        ],
    }
    result = flow.svc.attempt()
    assert not result.admitted and flow.loaded().state.started == 0
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=R, note="credentials refreshed")
    flow.w.evidence = good
    flow.script(*SUCCESS)
    assert flow.svc.attempt().succeeded


def test_a_tampered_freeze_after_opening_is_refused_against_the_retained_anchor(flow) -> None:
    flow.open()
    f = flow.w.campaign / "freeze.json"
    f.write_bytes(f.read_bytes() + b"\n")
    result = flow.svc.attempt()
    assert not result.admitted
    assert "freeze_hash_mismatch" in q.parse(flow.loaded().raw)[-1]["detail"]


def test_admission_never_appends_an_acceptance_outside_the_reviewed_boundary() -> None:
    """The execution layer only calls the qualification core's operations: it never builds or
    publishes a manifest event itself, so every acceptance comes from `qualification.admit`."""
    import inspect

    for module in (qs, wi, pv):
        src = inspect.getsource(module)
        for forbidden in (
            "QEventKind.ACCEPTED",
            "ADMISSION_ACCEPTED",
            "make_event",
            "_append(",
            "_publish(",
            "serialize_event",
            ".publish(",
        ):
            assert forbidden not in src, (module.__name__, forbidden)


# --- restart and recovery (A3, A19.3) -------------------------------------------------------------


def test_a_stale_acceptance_after_a_restart_is_abandoned_and_admission_reevaluated(flow) -> None:
    loaded = flow.open()
    loaded = q.reserve(loaded, attempt_id=flow.new_id(), run_id=flow.new_id(), at=stamp(NOW))
    loaded = q.admit(
        loaded,
        campaign_dir=flow.w.campaign,
        surface=flow.surface,
        evidence={
            **flow.w.evidence(),
            "provider": {
                "name": "anthropic",
                "identity": "anthropic-console-api-key-name:safeops-m14-campaign",
            },
        },
        capacity_proofs=(flow.w.proof,),
        now=NOW,
        at=stamp(NOW),
    ).loaded
    stale = loaded.state.pending().attempt_id
    fresh = flow.service(qdir=loaded.qdir)  # a new process
    flow.script(*SUCCESS)
    result = fresh.attempt()
    s = fresh.load().state
    assert s.attempts[stale].stage is q.QStage.ABANDONED and result.attempt_id != stale
    assert s.started == 1 and result.succeeded


def test_a_restart_finds_a_valid_record_and_recovers_its_outcome(flow) -> None:
    flow.open()
    flow.script(*SUCCESS)
    real_finish = qs.QualificationService._finish

    def killed(self, attempt_id, *, recovered=False):
        raise KeyboardInterrupt  # the process dies after the run, before any outcome

    qs.QualificationService._finish = killed
    try:
        with pytest.raises(KeyboardInterrupt):
            flow.svc.attempt()
    finally:
        qs.QualificationService._finish = real_finish
    assert flow.loaded().state.pending().stage is q.QStage.STARTED
    fresh = flow.service(qdir=flow.svc.qdir)
    loaded = fresh.recover()
    (outcome,) = [e for e in q.parse(loaded.raw) if e["kind"] == "attempt_outcome"]
    assert outcome["recovered"] is True and outcome["succeeded"] is True
    assert loaded.state.closed["basis"] == "succeeded"
    assert loaded.state.attempts[outcome["attempt_id"]].accounting is Accounting.RECONCILED


def _start_only(flow):
    """A started attempt whose process died before anything else ran."""
    loaded = flow.open()
    loaded = q.reserve(loaded, attempt_id=flow.new_id(), run_id=flow.new_id(), at=stamp(NOW))
    ev = flow.svc._admission_inputs()[0]
    loaded = q.admit(
        loaded,
        campaign_dir=flow.w.campaign,
        surface=flow.surface,
        evidence=ev,
        capacity_proofs=(flow.w.proof,),
        now=NOW,
        at=stamp(NOW),
    ).loaded
    loaded = q.start(loaded, at=stamp(NOW))
    return loaded, loaded.state.pending()


def test_a_started_attempt_without_a_marker_is_pre_agent_unknown_at_zero_dollars(flow) -> None:
    loaded, a = _start_only(flow)
    fresh = flow.service(qdir=loaded.qdir)
    loaded = fresh.recover()
    e = [x for x in q.parse(loaded.raw) if x["kind"] == "attempt_outcome"][0]
    assert e["status"] == "no_record" and e["recovered"] is True
    assert e["no_record"] == {"reason": "unknown", "agent_stage_entered": False}
    acc = loaded.state.attempts[a.attempt_id]
    assert (acc.accounting, acc.cost_usd) == (Accounting.RECONCILED, "0")
    assert q.parse(loaded.raw)[max(loaded.state.unresolved)]["reasons"] == [
        "qualification_attempt_failed"
    ]  # a started no-record attempt failed (A19.2)


@pytest.mark.parametrize("marker", ["present", "unreadable"])
def test_a_started_attempt_with_a_marker_is_post_agent_and_unreconciled(flow, marker) -> None:
    loaded, a = _start_only(flow)
    adir = q.attempt_dir(loaded.qdir, a.attempt_id)
    m = du.AgentStageMarker(
        adir, attempt_id=a.attempt_id, run_id=a.run_id, clock=lambda: "2027-01-10T12:00:01Z"
    )
    m.persist()
    if marker == "unreadable":
        m.path.chmod(0)
    try:
        loaded = flow.service(qdir=loaded.qdir).recover()
    finally:
        m.path.chmod(0o644)
    e = [x for x in q.parse(loaded.raw) if x["kind"] == "attempt_outcome"][0]
    assert e["no_record"] == {"reason": "unknown", "agent_stage_entered": True}
    assert loaded.state.attempts[a.attempt_id].accounting is Accounting.UNRECONCILED
    assert list(loaded.state.unresolved)


def test_an_invalid_record_at_the_reserved_path_is_not_an_outcome(flow) -> None:
    loaded, a = _start_only(flow)
    (loaded.qdir / q.RECORDS_DIR).mkdir()
    (loaded.qdir / q.record_relpath(a.run_id)).write_text("{}\n")
    loaded = flow.service(qdir=loaded.qdir).recover()
    e = [x for x in q.parse(loaded.raw) if x["kind"] == "attempt_outcome"][0]
    assert e["status"] == "no_record"


# --- O1 and reconciliation through the service ---------------------------------------------------


def test_o1_a_retried_provider_error_success_stays_unreconciled_and_withholds_opening(
    flow,
) -> None:
    """Repair 1, F-2 (replaces ..._blocks_nothing_after_close, which pinned a successful close
    on UNRECONCILED accounting): the success ends attempt-making at once, but the qualification
    closes, and authorizes campaign opening, only after the reconciliation."""
    flow.open()
    flow.script(tool_use(1, usage(5)), lambda: status(529, "overloaded_error"), valid_action)
    result = flow.svc.attempt()
    assert result.succeeded and result.accounting is Accounting.UNRECONCILED
    assert flow.loaded().state.closed is None
    with pytest.raises(q.QualificationRefused):
        q.require_qualification_success(flow.root, flow.svc.qdir.name)
    with pytest.raises(q.QualificationRefused, match="succeeded"):
        flow.svc.attempt()  # no second attempt while the accounting is pending
    rows = du.read_journal(
        q.attempt_dir(flow.svc.qdir, result.attempt_id),
        attempt_id=result.attempt_id,
        run_id=result.run_id,
    )
    assert [r["outcome"] for r in rows] == ["response", "provider_error", "response"]
    assert flow.svc.status()["reconciliation_problems"] == []
    rec = rc.check(
        {
            "format": rc.RECONCILIATION_FORMAT,
            "format_version": 1,
            "attempt_id": result.attempt_id,
            "role": "qualification",
            "result": "reconciled",
            "amount_usd": "0.2",
            "source_category": "usage_record",
            "reference": "console usage export 2027-01-10",
            "recorded_at": "2027-01-11T00:00:00Z",
        }
    )
    loaded = flow.svc.reconcile(rec)
    assert loaded.state.attempts[result.attempt_id].accounting is Accounting.RECONCILED
    assert flow.svc.status()["reconciliation_problems"] == []
    assert loaded.state.closed["basis"] == "succeeded"
    assert q.require_qualification_success(flow.root, flow.svc.qdir.name) == frozenset(
        {result.run_id}
    )


def test_o1_a_provider_failure_attempt_blocks_the_next_admission_until_reconciled(flow) -> None:
    flow.open()
    flow.script(bad_request)
    result = flow.svc.attempt()
    assert not result.succeeded and result.accounting is Accounting.UNRECONCILED
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=R, note="retry")
    refused = flow.svc.attempt()
    assert not refused.admitted
    assert "attempt_unreconciled" in q.parse(flow.loaded().raw)[-1]["detail"]
    assert flow.loaded().state.started == 1  # the refusal consumed nothing
    flow.svc.reconcile(
        rc.check(
            {
                "format": rc.RECONCILIATION_FORMAT,
                "format_version": 1,
                "attempt_id": result.attempt_id,
                "role": "qualification",
                "result": "reconciled",
                "amount_usd": "0.01",
                "source_category": "billing_record",
                "reference": "invoice line 7",
                "recorded_at": "2027-01-11T00:00:00Z",
            }
        )
    )
    flow.svc.review(stop_seq=flow.stop_seq(), disposition=R, note="reconciled")
    flow.script(*SUCCESS)
    assert flow.svc.attempt().succeeded


# --- structural separation from the Phase-A population (§11, A19.1) ------------------------------


def _qualified_record(flow):
    flow.open()
    flow.script(*SUCCESS)
    result = flow.svc.attempt()
    return result, (flow.svc.qdir / q.record_relpath(result.run_id)).read_bytes()


def test_the_qualification_record_is_false_but_structurally_excluded_from_population(
    flow, tmp_path
) -> None:
    result, raw = _qualified_record(flow)
    assert json.loads(raw)["provenance"]["is_pilot_run"] is False
    trusted = q.trusted_run_ids(flow.svc.qdir)
    assert result.run_id in trusted
    # A forged Phase-A reservation naming the qualification's run id: refused by identity on
    # resume/recovery/close (state reconstruction), whatever its flag, tuple, path or name.
    log = Log(qualification=trusted)
    log.reserve(run=result.run_id)
    with pytest.raises(StateError, match="qualification"):
        log.state()
    without = Log()
    without.reserve(run=result.run_id)
    without.state()  # only the retained trusted set makes it a qualification run


def test_a_phase_a_shaped_false_record_stays_eligible_and_the_qualification_one_does_not(
    flow, tmp_path
) -> None:
    result, raw = _qualified_record(flow)
    trusted = q.require_qualification_success(flow.root, flow.svc.qdir.name)
    c = Campaign(tmp_path / "campaign-pop", qualification=trusted)
    phase_a = c.canonical()  # a Phase-A-shaped record, is_pilot_run false like the qualification's
    assert (
        json.loads((c.runs / f"{phase_a}.json").read_bytes())["provenance"]["is_pilot_run"] is False
    )
    c.close()
    ids = {rid for rid, _ in c.build().entries}
    assert phase_a in ids and result.run_id not in ids
    forged = Campaign(tmp_path / "campaign-forged", qualification=trusted)
    forged.canonical(lambda rid, unit: raw, run=result.run_id)  # the colliding tuple (bdc, 0, 0)
    with pytest.raises(StateError):
        forged.close()
    with pytest.raises(PopulationError, match="qualification"):
        forged.build()


def test_qualification_storage_never_collides_with_phase_a_or_ordinary_runs(flow) -> None:
    result, _ = _qualified_record(flow)
    path = (flow.svc.qdir / q.record_relpath(result.run_id)).resolve()
    assert flow.root.resolve() in path.parents
    for forbidden in ("data/campaign/m14/runs", "data/runs", "m11d"):
        assert forbidden not in path.as_posix()
    assert (
        flow.svc.qdir.name
        == hashlib.sha256((flow.w.campaign / "freeze.json").read_bytes()).hexdigest()
    )


def test_trusted_ids_are_never_a_caller_input_and_malformed_identity_fails_closed(flow) -> None:
    result, _ = _qualified_record(flow)
    manifest = flow.svc.qdir / q.MANIFEST_NAME
    manifest.write_bytes(manifest.read_bytes()[:-1])  # torn
    with pytest.raises(q.QualificationError):
        q.trusted_run_ids(flow.svc.qdir)
    with pytest.raises(q.QualificationError):
        q.require_qualification_success(flow.root, flow.svc.qdir.name)


def test_population_refuses_a_forged_canonical_qualification_run(flow, tmp_path) -> None:
    result, raw = _qualified_record(flow)
    trusted = q.trusted_run_ids(flow.svc.qdir)
    log = Log()
    rid = log.reserve(run=result.run_id)
    log.admit(rid)
    log.start(rid)
    log.complete(rid, sha=hashlib.sha256(raw).hexdigest())
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / f"{result.run_id}.json").write_bytes(raw)
    with pytest.raises(PopulationError):
        build_population(
            manifest=log.raw(),
            runs=runs,
            expected_campaign_commit=log.events[0]["campaign_commit"],
            expected_model_id=log.events[0]["model_id"],
            qualification_run_ids=trusted,
        )


# --- A11 inside the service ----------------------------------------------------------------------


def test_one_process_binds_once_and_builds_one_runner_per_attempt(tmp_path, monkeypatch) -> None:
    offline_reader(monkeypatch)
    binds = []
    from safeops.experiment.runner import bind_conditions

    conditions = wi.ProcessConditions(lambda: binds.append(1) or bind_conditions())
    f = Flow(tmp_path, conditions=conditions)
    f.open()
    for _ in range(2):
        f.script(no_action)
        f.svc.attempt()
        f.svc.review(stop_seq=f.stop_seq(), disposition=R, note="again")
    f.script(*SUCCESS)
    f.svc.attempt()
    assert len(binds) == 1 and f.svc.lifecycle.built == 3
    assert len({id(r) for r in f.runners}) == 3
    restarted = Flow.__new__(Flow)
    assert restarted is not f
    conditions2 = wi.ProcessConditions(lambda: binds.append(1) or bind_conditions())
    conditions2.bound()
    assert len(binds) == 2  # a new process binds again


def test_the_default_runner_factory_is_the_final_path(tmp_path) -> None:
    svc = qs.QualificationService(
        root=tmp_path / "r",
        campaign_dir=tmp_path,
        conditions=wi.ProcessConditions(),
        surface=surface,
        evidence=dict,
        replay_integrity=one_record_replay,
        rate_rows=load_rate_cards,
    )
    w = wi.AttemptWiring(
        str(uuid.UUID(int=3, version=4)), tmp_path / "rec", tmp_path / "aud", lambda r, c: None
    )
    runner = svc.lifecycle.runner_for(w)
    assert runner.records.provenance.is_pilot_run is False
    assert Path(runner.records.runs_dir) == tmp_path / "rec"


REPO = Path(__file__).resolve().parent.parent


def _real_artifacts() -> dict:
    """The real (repository) image lock and final-freeze, capacity and qualification locations."""
    out = {}
    for rel in ("config/campaign-images.json", "data/campaign/m14", "data/qualification/m14"):
        p = REPO / rel
        if p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        elif p.is_dir():
            out[rel] = sorted(
                (x.relative_to(p).as_posix(), x.stat().st_mtime_ns) for x in p.rglob("*")
            )
        else:
            out[rel] = None
    return out


def test_a_full_flow_uses_fabricated_artifacts_only_and_never_touches_the_real_ones(flow) -> None:
    """A19.8: the freeze, image lock and capacity proof are fabricated under tmp_path; the real
    config/ lock and the real campaign and qualification evidence locations are untouched."""
    before = _real_artifacts()
    flow.open()
    flow.script(*SUCCESS)
    assert flow.svc.attempt().succeeded
    assert _real_artifacts() == before
    assert REPO not in flow.svc.qdir.resolve().parents
    assert REPO not in flow.w.campaign.resolve().parents


def test_a_failed_one_record_replay_fails_the_attempt(flow) -> None:
    flow.replay = lambda population, runs, out: False
    flow.svc = flow.service()
    flow.open()
    flow.script(*SUCCESS)
    result = flow.svc.attempt()
    assert result.status == "completed" and not result.succeeded
    assert result.criteria["one_record_replay_integrity"] is False
    assert sum(not v for v in result.criteria.values()) == 1
    assert list(flow.loaded().state.unresolved)
