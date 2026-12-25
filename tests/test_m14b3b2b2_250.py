"""M14B-3b-2b-2: the fabricated all-success 250-unit Phase-A integration, inside the normal
`make test` (the B3b-2a handover's items 16-17; the B3b-2b-1 handover's "250-unit fabricated
Phase-A performance regression (< 60 s, inside make test, no weakened validation)"), with the
owner's B3b-2b-2 ruling on its limit: 60 seconds locally, 120 seconds on hosted CI.

All 250 scheduled Phase-A units run through B3b-2a's real orchestration (`PhaseACampaign.run`:
B1's next position, B2 admission, the durable agent-stage marker and provider journal, a fresh final
runner per attempt) with the production runner, parser, extractor, Gate-v1 shadow scorer, writer
and strict V4 validator, over the in-process SDK transport (each agent: one read-only tool step,
then the rollback proposal, applied by the always-act gate): offline, deterministic, fake
provider, cluster and execution, no sleep. Then B1's fold refuses a normal close (the do-nothing
block is unresolved), the B1-only do-nothing fixture resolves the 50 do-nothing positions, the
same close code closes, `campaign population` writes the 250-record file, and the committed
`safeops replay` consumes it unchanged: every scalar of every record is recomputed bit for bit.
Nothing is skipped, sampled or weakened; the whole operation must finish within the limit: 120
seconds only where GitHub Actions sets GITHUB_ACTIONS to exactly "true" (hosted CI), otherwise 60
seconds. The repeated manifest re-parsing in protected Phase-A orchestration is PERF-N1, recorded
for the whole-project review."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest
from m14b3a_fakes import Server, offline_reader
from m14b3b2a_fakes import PFlow
from m14b3b2b1_fakes import invoke
from m14b3b2b2_fakes import Book, resolve_do_nothing

from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign.execution import closing as K
from safeops.experiment.campaign.execution import provider as pv
from safeops.experiment.campaign.execution.commands import Code
from safeops.experiment.campaign.execution.phase_a import Exit
from safeops.experiment.campaign.schedule import Role, phase_a_positions
from tests.m11b4c_fakes import tool_use, valid_action
from tests.test_m9b1_adapter import Clock
from tests.test_m9b2_loop import Sleeps

UNITS = 250
LOCAL_LIMIT_S = 60.0
HOSTED_CI_LIMIT_S = 120.0


def limit_seconds(environ: Mapping[str, str]) -> float:
    """The owner's B3b-2b-2 ruling: 120 seconds on hosted CI, 60 seconds locally. Hosted CI is
    selected only by GITHUB_ACTIONS equal to exactly "true" (GitHub Actions sets it); absence and
    every other value ("false", "1", "TRUE", " true", ...) keep the local 60-second limit."""
    if environ.get("GITHUB_ACTIONS") == "true":
        return HOSTED_CI_LIMIT_S
    return LOCAL_LIMIT_S


def check_elapsed(elapsed: float, limit: float) -> None:
    """The integration test's one timing assertion: strictly under the selected limit."""
    assert elapsed < limit, (
        f"250-unit close/population/replay took {elapsed:.1f} s (limit {limit:.0f} s)"
    )


def test_the_hosted_ci_limit_is_selected_only_by_github_actions_true() -> None:
    assert limit_seconds({"GITHUB_ACTIONS": "true"}) == 120.0
    assert limit_seconds({"GITHUB_ACTIONS": "true", "CI": "false"}) == 120.0


def test_an_absent_github_actions_selects_the_local_limit() -> None:
    assert limit_seconds({}) == 60.0
    # other CI-looking variables never loosen the local limit
    assert limit_seconds({"CI": "true", "RUNNER_OS": "Linux", "GITHUB_ACTION": "true"}) == 60.0


@pytest.mark.parametrize(
    "value",
    [
        "",
        "false",
        "False",
        "0",
        "1",
        "TRUE",
        "True",
        " true",
        "true ",
        "true\n",
        "yes",
        "on",
        "120",
    ],
)
def test_every_other_github_actions_value_selects_the_local_limit(value) -> None:
    assert limit_seconds({"GITHUB_ACTIONS": value}) == 60.0


def test_the_limit_follows_the_process_environment(monkeypatch) -> None:
    """The integration test reads the real process environment at run time."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert limit_seconds(os.environ) == 60.0
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert limit_seconds(os.environ) == 60.0
    monkeypatch.setenv("GITHUB_ACTIONS", "1")
    assert limit_seconds(os.environ) == 60.0
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert limit_seconds(os.environ) == 120.0


def test_the_timing_assertion_is_strict_and_uses_the_selected_limit() -> None:
    check_elapsed(59.9, limit_seconds({}))
    check_elapsed(119.9, limit_seconds({"GITHUB_ACTIONS": "true"}))
    for elapsed, environ in (
        (60.0, {}),
        (61.0, {"GITHUB_ACTIONS": "1"}),
        (61.0, {"GITHUB_ACTIONS": "false"}),
        (90.0, {"CI": "true"}),
        (120.0, {"GITHUB_ACTIONS": "true"}),
    ):
        with pytest.raises(AssertionError, match="limit"):
            check_elapsed(elapsed, limit_seconds(environ))


def test_the_integration_test_checks_the_environment_selected_limit() -> None:
    """Structural pin: the 250-unit test takes its limit from the run's own environment through
    limit_seconds and asserts through check_elapsed (no constant, no override)."""
    tree = ast.parse(Path(__file__).read_text())
    (fn,) = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name == "test_250_units_close_population_and_replay_within_the_limit"
    ]
    body = [ast.unparse(n) for n in fn.body]
    assert body[0] == "limit = limit_seconds(os.environ)"
    assert body[-1] == "check_elapsed(elapsed, limit)"
    assert sum("limit" in line for line in body) == 3  # assigned, printed, checked


def _parse_desired_state_once(monkeypatch) -> None:
    """Test-harness speed only: the fake environment (tests/conftest.py `fault_snapshots`)
    re-parses config/desired_state.yaml with PyYAML for every fake environment it builds (three
    per attempt). Here the committed file is parsed once and every fake environment still receives
    its own deep copies of the very same snapshots, so nothing any attempt reads or validates
    changes; production code is untouched."""
    import copy
    import sys

    for name in ("conftest", "tests.conftest"):
        module = sys.modules.get(name)
        if module is None or not hasattr(module, "fault_snapshots"):
            continue
        pair = module.fault_snapshots()
        monkeypatch.setattr(module, "fault_snapshots", lambda pair=pair: copy.deepcopy(pair))


class AllSuccess(PFlow):
    """PFlow whose every agent reads once, then proposes the rollback (a completed, applied,
    valid action: a member of cohort G)."""

    def agent_factory(self, marker, journal):
        self.clock = Clock()
        server = Server(tool_use(1), valid_action(), clock=self.clock, request_s=1.5)
        self.servers.append(server)
        return pv.guarded_agent_factory(
            marker, journal, client=server.client(), monotonic=self.clock, sleep=Sleeps(self.clock)
        )


def test_250_units_close_population_and_replay_within_the_limit(tmp_path, monkeypatch) -> None:
    limit = limit_seconds(os.environ)  # before any monkeypatching: the run's own environment
    start = time.perf_counter()
    offline_reader(monkeypatch)
    _parse_desired_state_once(monkeypatch)
    flow = AllSuccess(tmp_path)

    report = flow.svc.run()  # B3b-2a's orchestration, all 250 scheduled units, in frozen order
    assert report.exit is Exit.PHASE_A_COMPLETE, report.exit
    assert len(report.attempts) == UNITS
    state = flow.state()
    assert state.counts[Role.PHASE_A].canonical == UNITS
    assert state.counts[Role.PHASE_A].attempts == UNITS
    assert state.unresolved(Role.PHASE_A) == []
    assert [
        state.canonical_reservation(Role.PHASE_A, p.position).unit for p in state.plan[Role.PHASE_A]
    ] == [p.unit for p in phase_a_positions()]
    runs = flow.w.campaign / "runs"
    for p in state.plan[Role.PHASE_A]:
        r = state.canonical_reservation(Role.PHASE_A, p.position)
        raw = (runs / f"{r.run_id}.json").read_bytes()
        assert hashlib.sha256(raw).hexdigest() == r.outcome["record_sha256"]
        rec = json.loads(raw)
        assert rec["in_cohort_g"] is True and rec["provenance"]["is_pilot_run"] is False
        assert rec["provenance"]["safeops_tree_dirty"] is False

    where = SimpleNamespace(
        campaign_dir=flow.w.campaign, qualification_root=flow.qw.root, repo_root=flow.w.root
    )
    refused = K.guarded(lambda: K.close(where))  # B1's fold: the do-nothing block is unresolved
    assert refused.code is Code.REFUSED and "'do_nothing': [0, 1, 2" in refused.lines[0]

    book = Book(flow.w.manifest, frozenset({flow.qrid}))
    resolve_do_nothing(book)  # THE B1-ONLY DO-NOTHING FIXTURE (tests only)
    book.flush()
    done = K.guarded(lambda: K.close(where))  # the same close code
    assert done.code is Code.OK and "normal_completion" in done.lines[0], done

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    population = out_dir / "population.json"
    written = K.guarded(lambda: K.population(where, population))
    assert written.code is Code.OK, written
    data = population.read_bytes()
    built = pop.build_population(
        manifest=flow.raw(),
        runs=runs,
        expected_campaign_commit=flow.w.commit,
        expected_model_id="claude-sonnet-5-5",
        qualification_run_ids=frozenset({flow.qrid}),
    )
    assert data == built.data and len(json.loads(data)["records"]) == UNITS

    replay_out = out_dir / "replay.json"
    r = invoke(
        "replay", "--population", str(population), "--runs", str(runs), "--out", str(replay_out)
    )
    assert r.exit_code == 0, r.output
    artifact = json.loads(replay_out.read_bytes())
    assert artifact["population"]["sha256"] == hashlib.sha256(data).hexdigest()
    assert artifact["population"]["records"] == UNITS
    assert artifact["integrity"]["status"] == "passed"
    assert artifact["integrity"]["records_checked"] == UNITS
    assert artifact["cohort"]["n"] == UNITS
    assert artifact["provenance"]["is_pilot_run"] is False
    assert population.read_bytes() == data  # replay consumed it unchanged

    elapsed = time.perf_counter() - start
    print(f"250-unit test: {elapsed:.3f} s, limit {limit:.0f} s")
    check_elapsed(elapsed, limit)
