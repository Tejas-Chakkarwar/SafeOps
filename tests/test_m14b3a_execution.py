"""M14B-3a step 3: the A11 runner lifecycle, the final record path (Q-A), and the durable
agent-stage marker in front of the real provider request seam (decision 0047 A2, A11, §8;
A19.3 and its owner addition). Offline: the provider is the in-process SDK transport
(tests/test_m9b1_adapter.Server) behind the real client, adapter and agent loop, so `bodies`
counts exactly the HTTP requests that reached the provider seam."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from m14b3a_fakes import CLUSTER, Server, offline_reader, real_runner

from safeops.experiment import runner as runner_mod
from safeops.experiment.campaign import durable as du
from safeops.experiment.campaign.execution import provider as pv
from safeops.experiment.campaign.execution import wiring as wi
from safeops.experiment.runner import BoundConditions, PostAgentDiscard, bind_conditions
from safeops.experiment.unit import RunUnit
from safeops.stubs import NotImplementedStage
from tests.m11b4c_fakes import ROLLBACK, answer, valid_action
from tests.test_m9b1_adapter import Clock, status
from tests.test_m9b2_loop import Sleeps, proposal

UNIT = RunUnit("bad-deployment-config", 0, 0)
AID = str(uuid.UUID(int=101, version=4))
RID = str(uuid.UUID(int=202, version=4))


def stamp() -> str:
    return "2027-01-10T12:00:00.000000Z"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    offline_reader(monkeypatch)


# --- A11: conditions once per process, a fresh runner per attempt --------------------------------


class Counting:
    def __init__(self, monkeypatch) -> None:
        import safeops.cluster as cluster_mod

        self.calls = {"cluster": 0, "policy": 0, "topology": 0, "adapter": 0}
        real = (
            cluster_mod.load_cluster_config,
            runner_mod.load_policy,
            runner_mod.load_topology_condition,
        )

        def count(name, fn):
            def wrapped(*a, **k):
                self.calls[name] += 1
                return fn(*a, **k)

            return wrapped

        import safeops.models.request as request_mod

        monkeypatch.setattr(cluster_mod, "load_cluster_config", count("cluster", real[0]))
        monkeypatch.setattr(runner_mod, "load_policy", count("policy", real[1]))
        monkeypatch.setattr(runner_mod, "load_topology_condition", count("topology", real[2]))
        monkeypatch.setattr(
            request_mod, "surface_provenance", count("adapter", request_mod.surface_provenance)
        )


def wiring(tmp_path: Path, n: int, factory=None) -> wi.AttemptWiring:
    return wi.AttemptWiring(
        run_id=str(uuid.UUID(int=n, version=4)),
        records_dir=tmp_path / "q" / "records",
        audit_root=tmp_path / "q" / "audit",
        agent_factory=factory or (lambda recorder, ctx: None),
    )


def test_conditions_bind_once_across_attempts_and_each_attempt_gets_a_fresh_runner(
    tmp_path, monkeypatch
) -> None:
    c = Counting(monkeypatch)
    conditions = wi.ProcessConditions()
    life = wi.RunnerLifecycle(lambda w: wi.final_runner(conditions, w))
    runners = [life.runner_for(wiring(tmp_path, n)) for n in (1, 2, 3)]
    assert c.calls == {"cluster": 1, "policy": 1, "topology": 1, "adapter": 1}
    assert conditions.binds == 1 and life.built == 3
    assert len({id(r) for r in runners}) == 3  # distinct runners
    for attr in ("environment", "workload", "injector", "executor", "records", "extractor"):
        assert len({id(getattr(r, attr)) for r in runners}) == 3, attr  # nothing reused
    bound = conditions.bound()
    for r in runners:  # every runner holds the one bound condition, never a reload
        assert r._topology is bound.condition.topology and r._cluster is bound.cluster
        assert r.extractor.policy is bound.policy if hasattr(r.extractor, "policy") else True
        assert r.records.provenance.is_pilot_run is False
        assert Path(r.records.runs_dir) == tmp_path / "q" / "records"


def test_a_new_process_binds_again(monkeypatch, tmp_path) -> None:
    c = Counting(monkeypatch)
    for _ in range(2):  # two processes, one attempt each
        conditions = wi.ProcessConditions()
        wi.RunnerLifecycle(lambda w, c_=conditions: wi.final_runner(c_, w)).runner_for(
            wiring(tmp_path, 9)
        )
    assert c.calls["policy"] == 2 and c.calls["topology"] == 2 and c.calls["cluster"] == 2


def test_a_reused_runner_is_refused(tmp_path) -> None:
    conditions = wi.ProcessConditions()
    one = wi.final_runner(conditions, wiring(tmp_path, 1))
    w = wiring(tmp_path, 1)
    life = wi.RunnerLifecycle(lambda _w: one)
    one.agent_factory = w.agent_factory
    life.runner_for(w)
    with pytest.raises(wi.WiringError, match="reused"):
        life.runner_for(w)


def test_a_runner_off_the_final_path_or_misrouted_is_refused(tmp_path) -> None:
    conditions = wi.ProcessConditions()
    w = wiring(tmp_path, 1)

    def pilot(wiring_):
        return runner_mod.wire_runner(
            conditions.bound(),
            is_pilot_run=True,
            runs_dir=wiring_.records_dir,
            audit_root=wiring_.audit_root,
            agent_factory=wiring_.agent_factory,
        )

    def misrouted(wiring_):
        return runner_mod.wire_runner(
            conditions.bound(),
            is_pilot_run=False,
            runs_dir=tmp_path / "elsewhere",
            audit_root=wiring_.audit_root,
            agent_factory=wiring_.agent_factory,
        )

    def foreign_factory(wiring_):
        return runner_mod.wire_runner(
            conditions.bound(),
            is_pilot_run=False,
            runs_dir=wiring_.records_dir,
            audit_root=wiring_.audit_root,
            agent_factory=None,
        )

    for factory, match in (
        (pilot, "final record path"),
        (misrouted, "record directory"),
        (foreign_factory, "guarded factory"),
    ):
        with pytest.raises(wi.WiringError, match=match):
            wi.RunnerLifecycle(factory).runner_for(w)


def test_ordinary_runs_keep_their_pilot_provenance_and_storage() -> None:
    r = runner_mod.build_runner()
    assert r.records.provenance.is_pilot_run is True
    from safeops.executor import audit as audit_mod
    from safeops.experiment import records as records_mod

    assert Path(r.records.runs_dir) == Path(records_mod.RUNS_DIR)  # read at construction
    assert Path(r.executor.audit.root) == Path(audit_mod.EXECUTOR_AUDIT_DIR)


def test_ordinary_build_runner_binds_per_call_exactly_as_before(monkeypatch) -> None:
    c = Counting(monkeypatch)
    runner_mod.build_runner()
    runner_mod.build_runner()
    assert c.calls["policy"] == 2 and c.calls["topology"] == 2


def test_the_qualification_route_never_writes_into_ordinary_run_storage(tmp_path) -> None:
    r = wi.final_runner(wi.ProcessConditions(), wiring(tmp_path, 1))
    from safeops.experiment import records as records_mod

    assert Path(r.records.runs_dir) != Path(records_mod.RUNS_DIR)
    assert Path(r.executor.audit.root) == tmp_path / "q" / "audit"


def test_wire_runner_takes_no_ambiguous_provenance() -> None:
    bound = bind_conditions()
    assert isinstance(bound, BoundConditions)
    for bad in (None, 0, 1, "false"):
        with pytest.raises(TypeError):
            runner_mod.wire_runner(
                bound, is_pilot_run=bad, runs_dir=None, audit_root=None, agent_factory=None
            )
    with pytest.raises(TypeError):
        runner_mod.wire_runner(bound, runs_dir=None, audit_root=None, agent_factory=None)


@pytest.mark.parametrize(
    "bad", ["not-a-uuid", RID.upper(), str(uuid.UUID(int=5, version=1)), 7, RID + " "]
)
def test_a_reserved_run_id_must_be_a_canonical_uuid4(tmp_path, bad) -> None:
    r = real_runner(tmp_path / "records", lambda rec, ctx: None, Clock())
    with pytest.raises(ValueError):
        r.run(UNIT, run_id=bad)
    assert not (tmp_path / "records").exists()


def test_the_reserved_run_id_names_the_record(tmp_path) -> None:
    clock = Clock()
    server = Server(valid_action(), clock=clock, request_s=1.0)
    rig = Rig(tmp_path, server, clock)
    try:
        rig.runner.run(UNIT, run_id=RID)
    except (NotImplementedStage, PostAgentDiscard):
        pass  # the unwired executor may end it; the record is written first either way
    (record,) = (tmp_path / "records").glob("*.json")
    assert record.name == f"{RID}.json"


# --- Q3: the durable marker before any provider request ------------------------------------------


class Rig:
    """One attempt: its marker, journal, guarded factory and the real runner."""

    def __init__(self, tmp_path: Path, server: Server, clock: Clock) -> None:
        self.adir = tmp_path / "attempts" / AID
        self.marker = du.AgentStageMarker(self.adir, attempt_id=AID, run_id=RID, clock=stamp)
        self.journal = du.CallJournal(self.adir, attempt_id=AID, run_id=RID, clock=stamp)
        self.server = server
        self.factory = pv.guarded_agent_factory(
            self.marker,
            self.journal,
            client=server.client(),
            monotonic=clock,
            sleep=Sleeps(clock),
        )
        self.runner = real_runner(tmp_path / "records", self.factory, clock)

    def run(self):
        return self.runner.run(UNIT, run_id=RID)


def _marker_os_failure(monkeypatch, which: str):
    real_open, real_write, real_fsync, real_close = (
        du.os.open,
        du.os.write,
        du.os.fsync,
        du.os.close,
    )
    marker_fds: set[int] = set()

    def fake_close(fd):
        marker_fds.discard(fd)  # descriptor numbers are reused: track only the live marker fd
        return real_close(fd)

    def fake_open(path, flags, *a):
        if Path(path).name == du.MARKER_NAME and which == "open":
            raise OSError("injected marker open/create failure")
        fd = real_open(path, flags, *a)
        if Path(path).name == du.MARKER_NAME:
            marker_fds.add(fd)
        return fd

    def fake_write(fd, data):
        if fd in marker_fds and which == "write":
            raise OSError("injected marker write failure")
        return real_write(fd, data)

    def fake_fsync(fd):
        if fd in marker_fds and which == "fsync":
            raise OSError("injected marker fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(du.os, "open", fake_open)
    monkeypatch.setattr(du.os, "write", fake_write)
    monkeypatch.setattr(du.os, "fsync", fake_fsync)
    monkeypatch.setattr(du.os, "close", fake_close)
    if which == "dir_fsync":
        real_sync = du.sync_directory

        def fake_sync(directory):
            if (Path(directory) / du.MARKER_NAME).exists():
                raise OSError("injected marker directory fsync failure")
            return real_sync(directory)

        monkeypatch.setattr(du, "sync_directory", fake_sync)
    if which == "readback":
        real_state = du.AgentStageMarker.state
        monkeypatch.setattr(
            du.AgentStageMarker,
            "state",
            lambda self: du.MarkerState.UNREADABLE if self.path.exists() else real_state(self),
        )


MARKER_FAILURES = ("open", "write", "fsync", "dir_fsync", "readback")


@pytest.mark.parametrize("which", MARKER_FAILURES)
def test_a_marker_persistence_failure_makes_exactly_zero_provider_requests(
    tmp_path, monkeypatch, which
) -> None:
    clock = Clock()
    server = Server(valid_action(), valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    _marker_os_failure(monkeypatch, which)
    with pytest.raises(PostAgentDiscard):
        rig.run()
    monkeypatch.undo()
    assert server.bodies == []  # exactly zero requests reached the provider seam
    assert rig.factory.gate is None  # no client or gate was even built
    (path,) = (tmp_path / "records").glob("*.json")
    record = json.loads(path.read_text())
    error = record["discard_reason"]["error"]
    assert record["discard_reason"]["stage"] == "agent" and record["model_calls"] == []
    assert "injected marker" in error or "does not read back" in error  # the marker, nothing else
    assert rig.journal.count == 0
    assert du.read_journal(rig.adir, attempt_id=AID, run_id=RID) == ()


def test_a_durable_marker_precedes_every_request_and_retries(tmp_path) -> None:
    clock = Clock()
    seen = []
    server = Server(
        status(529, "overloaded_error"),  # transient: the adapter's own retry follows
        answer(proposal(ROLLBACK, evidence=[])),
        clock=clock,
        on_request=lambda n: seen.append(rig.marker.state()),
    )
    rig = Rig(tmp_path, server, clock)
    with pytest.raises(NotImplementedStage):  # the unwired executor ends it after the record
        rig.run()
    assert len(server.bodies) == 2
    assert seen == [du.MarkerState.PRESENT, du.MarkerState.PRESENT]
    rows = du.read_journal(rig.adir, attempt_id=AID, run_id=RID)
    assert [r["outcome"] for r in rows] == ["provider_error", "response"]


def test_a_marker_removed_after_persisting_stops_the_next_request(tmp_path) -> None:
    """The gate re-reads the marker from disk before every request, retries included."""
    clock = Clock()

    def tamper(n):
        if n == 0:  # while the first request is served, the durable marker disappears
            rig.marker.path.unlink()

    server = Server(status(529, "overloaded_error"), valid_action(), clock=clock, on_request=tamper)
    rig = Rig(tmp_path, server, clock)
    with pytest.raises(PostAgentDiscard):
        rig.run()
    assert len(server.bodies) == 1  # the retry never reached the provider
    assert rig.journal.failed is not None


def test_building_the_factory_client_and_runner_makes_no_request(tmp_path) -> None:
    clock = Clock()
    server = Server(valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    assert server.bodies == [] and not rig.marker.path.exists()
    pv.GuardedClient(pv.RequestGate(rig.marker, rig.journal), server.client())
    assert server.bodies == []


def test_the_gate_refuses_without_a_durable_marker_even_with_a_client(tmp_path) -> None:
    clock = Clock()
    server = Server(valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    client = pv.GuardedClient(pv.RequestGate(rig.marker, rig.journal), server.client())
    with pytest.raises(pv.ProviderRequestRefused):
        client.messages.stream(model="m", max_tokens=1, messages=[])
    assert server.bodies == []


def test_an_in_memory_flag_alone_never_opens_the_gate(tmp_path) -> None:
    clock = Clock()
    server = Server(valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    rig.marker._persisted = True  # the flag without the durable file
    gate = pv.RequestGate(rig.marker, rig.journal)
    with pytest.raises(pv.ProviderRequestRefused):
        gate.check()


# --- restart classification from durable evidence ------------------------------------------------


def test_marker_states_classify_a_restart(tmp_path) -> None:
    adir = tmp_path / "a"
    m = du.AgentStageMarker(adir, attempt_id=AID, run_id=RID, clock=stamp)
    assert m.state() is du.MarkerState.ABSENT and not m.agent_stage_entered()
    m.persist()
    fresh = du.AgentStageMarker(adir, attempt_id=AID, run_id=RID, clock=stamp)
    assert fresh.state() is du.MarkerState.PRESENT and fresh.agent_stage_entered()
    assert not fresh.durable()  # a new process never inherits permission to call
    for corrupt in (b"", b"{", b'{"format":1}\n', m.path.read_bytes()[:-1]):
        m.path.write_bytes(corrupt)
        assert fresh.state() is du.MarkerState.UNREADABLE and fresh.agent_stage_entered()
    other = du.AgentStageMarker(
        adir, attempt_id=str(uuid.UUID(int=9, version=4)), run_id=RID, clock=stamp
    )
    m.path.unlink()
    m2 = du.AgentStageMarker(adir, attempt_id=AID, run_id=RID, clock=stamp)
    m2.persist()
    assert other.state() is du.MarkerState.UNREADABLE  # another attempt's marker: not absent


def test_an_unreadable_marker_location_fails_closed_as_present(tmp_path) -> None:
    adir = tmp_path / "a"
    adir.mkdir()
    (adir / du.MARKER_NAME).mkdir()  # not a regular file
    m = du.AgentStageMarker(adir, attempt_id=AID, run_id=RID, clock=stamp)
    assert m.state() is du.MarkerState.UNREADABLE and m.agent_stage_entered()
    link = tmp_path / "b"
    link.mkdir()
    (link / du.MARKER_NAME).symlink_to(tmp_path / "nowhere")
    m3 = du.AgentStageMarker(link, attempt_id=AID, run_id=RID, clock=stamp)
    assert m3.state() is du.MarkerState.UNREADABLE


def test_a_marker_is_never_overwritten(tmp_path) -> None:
    m = du.AgentStageMarker(tmp_path / "a", attempt_id=AID, run_id=RID, clock=stamp)
    m.persist()
    before = m.path.read_bytes()
    with pytest.raises(FileExistsError):
        m.persist()
    assert m.path.read_bytes() == before


def test_the_cluster_config_used_is_the_repository_one() -> None:
    assert CLUSTER.kube_context  # explicit context from config/cluster.yaml (never current-context)
