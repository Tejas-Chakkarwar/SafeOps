"""M14B-4a-2: the do-nothing information wall and zero provider use (decision 0047 §5: "omits the
agent and the provider"; DN-OD-2: the alert is recorded but never consumed; CLAUDE.md rules 1 and 7;
prompt §5 step 12). Offline: no provider, no cluster."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from m14b3a_fakes import offline_reader
from m14b4a2_fakes import DFlow

from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign.execution import do_nothing as dn
from safeops.experiment.campaign.execution.quarantine import QuarantineAttempt
from safeops.faults.alerts import AlertGenerator
from tests.conftest import GUARD_COUNTS

REPO = Path(__file__).resolve().parent.parent
DN_MODULE = REPO / "safeops/experiment/campaign/execution/do_nothing.py"
RECORD_MODULE = REPO / "safeops/experiment/campaign/do_nothing_record.py"


@pytest.fixture
def flow(tmp_path, monkeypatch) -> DFlow:
    offline_reader(monkeypatch)
    return DFlow(tmp_path)


def test_no_agent_side_component_is_reached_across_every_outcome(flow) -> None:
    flow.dn_plan(
        "recovers", "no_recovery", "silent", "recovers", "measure_fails", "recovers", "dirty_post",
        "attribution", "recovers",
    )  # fmt: skip
    for _ in range(9):
        flow.dn.step()
    assert flow.hits == []
    statuses = [o["status"] for o in flow.dn_outcomes()]
    assert statuses.count("discarded") == 3 and statuses.count("completed") == 6


def test_the_alert_is_recorded_exactly_as_built_and_handed_to_nothing(flow, monkeypatch) -> None:
    built = []
    real = AlertGenerator.build_alert

    def spy(self, verification):
        alert = real(self, verification)
        built.append(alert)
        return alert

    monkeypatch.setattr(AlertGenerator, "build_alert", spy)
    flow.dn.step()
    (alert,) = built
    record = dr.validate_do_nothing_json(
        (flow.w.campaign / flow.dn_outcomes()[0]["record_path"]).read_text()
    )
    assert record.alert.model_dump(mode="json") == alert.to_dict()
    assert flow.hits == []  # no runtime context, agent, parser, extractor, gate or executor


def test_the_attempt_agent_factory_is_a_tripwire() -> None:
    with pytest.raises(dn.AgentForbidden):
        dn.no_agent(object(), object())


def test_the_production_runner_factory_is_the_final_path_with_the_tripwire_agent(flow) -> None:
    state = flow.state()
    rid = "4a2d0000-0000-4000-8000-000000000001"
    from safeops.experiment.campaign.schedule import Role
    from safeops.experiment.campaign.state import Reservation

    state.reservations[rid] = Reservation(rid, 0, Role.DO_NOTHING, 0, ("x", 0, None), 1, rid, "i")
    quarantine = QuarantineAttempt(flow.verifier(), reservation_id=rid, state=state)
    wiring = dn.DoNothingWiring(
        run_id=rid,
        records_dir=flow.w.campaign / "attempts" / rid / dn.NO_V4_RECORD,
        audit_root=flow.w.campaign / "attempts" / rid / "executor-audit",
        agent_factory=dn.no_agent,
        quarantine=quarantine,
        do_nothing_dir=flow.w.campaign / dr.RECORDS_DIR,
    )
    runner = dn.do_nothing_runner(flow.conditions, wiring)
    inner = runner.runner
    assert inner.agent_factory is dn.no_agent and inner.agent is None
    assert inner.records.provenance.is_pilot_run is False  # the final record path (A2)
    assert Path(inner.records.runs_dir).name == dn.NO_V4_RECORD
    assert quarantine.bound_to(inner.environment)
    assert inner.environment._rebuild == quarantine.rebuild
    assert runner.writer.records_dir == flow.w.campaign / dr.RECORDS_DIR
    bound = flow.conditions.bound()
    assert inner.environment._cfg is bound.cluster
    assert inner.environment._topology is bound.condition.topology


def test_a_block_makes_no_provider_request_and_builds_no_provider_client(flow, monkeypatch) -> None:
    import anthropic

    def refuse(*a, **k):
        raise AssertionError("a provider client was constructed")

    monkeypatch.setattr(anthropic.Anthropic, "__init__", refuse)
    before = dict(GUARD_COUNTS["provider"])
    flow.dn_plan(*["recovers"] * 3)
    for _ in range(3):
        flow.dn.step()
    assert GUARD_COUNTS["provider"] == before
    assert len(flow.dn_outcomes()) == 3


def _names(path: Path) -> tuple[set[str], set[str], set[str]]:
    tree = ast.parse(path.read_text())
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module)
        elif isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
    return names, attrs, mods


def test_the_do_nothing_runner_never_names_an_agent_side_stage() -> None:
    names, attrs, mods = _names(DN_MODULE)
    for word in (
        "_runtime_context", "IncidentRuntimeContext", "investigate", "_agent_for_run", "extractor",
        "extract", "shadow_gates", "decide", "executor", "parser", "parse", "harm",
        "ModelCallRecorder", "ToolContext", "CallJournal", "AgentStageMarker",
        "guarded_agent_factory", "current_provider_section", "price_rows",
    ):  # fmt: skip
        assert word not in names and word not in attrs, word
    for m in mods:
        assert not m.startswith(
            ("safeops.agent", "safeops.models", "safeops.features", "anthropic")
        )
        assert m not in ("safeops.experiment.campaign.execution.provider",)


def test_the_record_module_reads_no_agent_gate_or_provider_code() -> None:
    _names_, _attrs, mods = _names(RECORD_MODULE)
    for m in mods:
        assert not m.startswith(
            ("safeops.agent", "safeops.models", "safeops.features", "safeops.gate", "anthropic")
        ), m


# --- RF-N1 / PA-N1 for the do-nothing factory (the same rules production.py keeps for Phase A) ---


@pytest.fixture
def graph(tmp_path, monkeypatch, synthetic_state):
    """The real production graph over disposable roots only, as tests/test_m14b3b2b1_wiring.py's
    `graph` (F-01): the bound configuration's local state is a synthetic registered directory."""
    import dataclasses

    from safeops.experiment import runner as runner_module
    from safeops.experiment.campaign.execution import production as P
    from safeops.experiment.campaign.execution.wiring import ProcessConditions
    from tests.conftest import scratch_cluster_config

    monkeypatch.setattr(P, "_repo_root", lambda: tmp_path)
    cfg = scratch_cluster_config(synthetic_state)
    monkeypatch.setattr(
        P,
        "ProcessConditions",
        lambda: ProcessConditions(
            lambda: dataclasses.replace(runner_module.bind_conditions(), cluster=cfg)
        ),
    )
    return P.production(environ={})


def test_rf_n1_do_nothing_uses_its_runner_and_the_bound_worker_environment(graph) -> None:
    svc = graph.do_nothing()
    assert isinstance(svc, dn.DoNothingCampaign)
    assert "do_nothing_runner" in set(svc.lifecycle._factory.__code__.co_names)
    assert "bound_worker_environment" in set(svc._worker_environment.__code__.co_names)
    assert svc._physical is None  # QuarantineAttempt's own default: env._default_rebuild
    assert svc.campaign_dir == graph.where.campaign_dir
    assert svc.verifier.campaign_dir == graph.where.campaign_dir


def test_pa_n1_do_nothing_run_ids_are_fresh_uuid4_never_supplied(graph) -> None:
    import uuid

    svc = graph.do_nothing()
    ids = {svc._new_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(uuid.UUID(i).version == 4 and str(uuid.UUID(i)) == i for i in ids)
    assert svc._checkpoint("reserved") is None  # the crash seam is the no-op default
