"""M14B-4a-2: the do-nothing block's entry point (DN-OD-3; docs/decisions/0048 §6). The next
`safeops campaign run` after Phase-A completion executes the do-nothing block; no subcommand is
added; phase_a.py is unchanged; the run that completes Phase A still exits there. The CLI runs in
process over the real Typer app, with `production()` pointed at a fabricated campaign whose services
are the real PhaseACampaign and DoNothingCampaign (DFlow). Offline: no provider, no cluster."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from m14b3a_fakes import offline_reader
from m14b3b2b1_fakes import invoke
from m14b4a2_fakes import DFlow

from safeops.experiment.campaign.execution import do_nothing as dn
from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.execution import production as prod_mod
from tests.test_m14b3b2a_phase_a import Crash, crash_at

OK, STOP, OPERATOR, REFUSED = 0, 13, 14, 12


@dataclass(frozen=True)
class _Where:
    campaign_dir: Path
    qualification_root: Path
    repo_root: Path

    @property
    def manifest_path(self) -> Path:
        return self.campaign_dir / "manifest.jsonl"


class Graph:
    """The production graph's surface over the fabricated campaign: each command gets fresh
    services, as a new process would."""

    def __init__(self, flow: DFlow) -> None:
        self.flow = flow
        self.where = _Where(flow.w.campaign, flow.qw.root, flow.w.root)
        self.conditions = flow.conditions
        self.environ = flow.environ
        self.built: list[str] = []

    def phase_a(self) -> pa.PhaseACampaign:
        self.built.append("phase_a")
        self.flow.checkpoint = lambda name: None
        self.flow.svc = self.flow.service()
        return self.flow.svc

    def do_nothing(self) -> dn.DoNothingCampaign:
        self.built.append("do_nothing")
        self.flow.dn = self.flow.dn_service()
        return self.flow.dn


def graph(flow: DFlow, monkeypatch) -> Graph:
    g = Graph(flow)
    monkeypatch.setattr(prod_mod, "production", lambda environ=None: g)
    return g


@pytest.fixture
def offline(monkeypatch):
    offline_reader(monkeypatch)


def test_before_phase_a_completion_campaign_run_is_the_phase_a_run(tmp_path, monkeypatch, offline):
    flow = DFlow(tmp_path, phase_a=0)
    g = graph(flow, monkeypatch)
    flow.plan("complete", "post_agent_no_record")
    r = invoke("campaign", "run")
    assert r.exit_code == STOP, r.output
    assert "position 0" in r.output and "exit stopped" in r.output
    assert flow.dn_reservations() == [] and "do_nothing" not in g.built


def test_the_run_that_completes_phase_a_exits_there_and_the_next_runs_the_block(
    tmp_path, monkeypatch, offline
) -> None:
    flow = DFlow(tmp_path, phase_a=249)
    g = graph(flow, monkeypatch)
    flow.plan("complete")
    r = invoke("campaign", "run")
    assert r.exit_code == OK, r.output
    assert "exit phase_a_complete" in r.output
    assert "run `safeops campaign run` again" in r.output  # the operator is told what is next
    assert flow.dn_reservations() == []  # never in the same invocation
    assert flow.state().phase_a_complete()
    flow.dn_plan("recovers", "no_recovery", "provenance_fails")  # a STOP ends this run early
    r = invoke("campaign", "run")
    assert r.exit_code == STOP, r.output
    assert [e["position"] for e in flow.dn_reservations()] == [0, 1, 2]
    assert "attempt do-nothing position 0" in r.output and g.built.count("do_nothing") == 1


def test_a_do_nothing_stop_is_reported_with_the_stop_code(tmp_path, monkeypatch, offline) -> None:
    flow = DFlow(tmp_path)
    graph(flow, monkeypatch)
    flow.dn_plan("provenance_fails")
    r = invoke("campaign", "run")
    assert r.exit_code == STOP, r.output
    assert "do-nothing position 0" in r.output and "status=no_record" in r.output
    assert "exit stopped" in r.output


def test_a_pending_do_nothing_attempt_is_recovered_by_the_do_nothing_path(
    tmp_path, monkeypatch, offline
) -> None:
    """With Phase A complete, a crashed do-nothing attempt is finished from its own stored record
    (never by the Phase-A path, which would read runs/)."""
    flow = DFlow(tmp_path)
    graph(flow, monkeypatch)
    flow.checkpoint = crash_at("executed")
    with pytest.raises(Crash):
        flow.dn.step()
    flow.checkpoint = lambda name: None
    flow.dn_plan("provenance_fails")  # the next attempt stops the run early
    r = invoke("campaign", "run")
    assert r.exit_code == STOP, r.output
    first = flow.dn_outcomes()[0]
    assert first["status"] == "completed" and first["recovered"] is True
    assert flow.dn_reservations()[1]["position"] == 1


def test_the_phase_a_path_still_takes_its_reviewed_body_unchanged() -> None:
    """The dispatcher runs PhaseACampaign's own (undecorated) run body under the one campaign
    lock it already holds; phase_a.py is not edited (see the scope test)."""
    body = pa.PhaseACampaign.run.__wrapped__
    assert getattr(pa.PhaseACampaign.run, "__campaign_lock__", None) == "campaign"
    assert dn.PHASE_A_RUN_BODY is body


def test_no_subcommand_or_option_is_added() -> None:
    from safeops.cli import campaign_app

    names = sorted(c.name for c in campaign_app.registered_commands)
    assert names == sorted(
        [
            "status",
            "qualify",
            "open",
            "run",
            "rebuild",
            "review",
            "reconcile",
            "close",
            "population",
        ]
    )
    (run,) = [c for c in campaign_app.registered_commands if c.name == "run"]
    import inspect

    assert list(inspect.signature(run.callback).parameters) == []


def test_a_held_lock_refuses_the_run_through_the_cli(tmp_path, monkeypatch, offline) -> None:
    from m14b3b2a_fakes import other_process_holding

    flow = DFlow(tmp_path)
    graph(flow, monkeypatch)
    raw = flow.raw()
    with other_process_holding(flow.w.campaign):
        r = invoke("campaign", "run")
    assert r.exit_code == REFUSED and "OperationLocked" in r.output, r.output
    assert flow.raw() == raw
