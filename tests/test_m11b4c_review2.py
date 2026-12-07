"""M11B-4c, second review (decision 0040, second owner amendment): a successful smoke is terminal,
every attempt that didn't succeed needs the owner's failure review, a repair review's commit is a
landed ancestor of HEAD (re-checked at every admission), the smoke package is code M11C never
exercised, and is_pilot_run stays true. Offline: no provider, no cluster, no credential."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

import safeops.tools.reader
from safeops.experiment import runner as runner_module
from safeops.experiment.qualification.bundle import persist
from safeops.experiment.qualification.invalidation import NONE, FileChange, affected, classify
from safeops.experiment.smoke import coordinator as C
from safeops.experiment.smoke import evidence as E
from safeops.experiment.smoke import journal as J
from safeops.experiment.smoke import protocol as S
from tests.m11b4b_fakes import COMMIT
from tests.m11b4c_fakes import (
    SimulatedKill,
    SmokeRig,
    build_qualified,
    fail_parse,
    no_action,
    review,
    tool_use,
    usage,
    valid_action,
)
from tests.test_m6_tools import FakeReader
from tests.test_m9b1_adapter import status
from tests.test_m9b2_loop import cluster

ROOT = Path(__file__).resolve().parent.parent
LANDED = "1" * 40  # a repair commit, landed after the failed attempt as the new HEAD


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "offline-placeholder-not-a-credential")

    def reader(cfg, phase):
        return FakeReader(cluster)

    monkeypatch.setattr(safeops.tools.reader, "Kubectl", reader)
    monkeypatch.setattr(runner_module, "Kubectl", reader)


@pytest.fixture(scope="module")
def qualified_m11c(tmp_path_factory):
    return build_qualified(tmp_path_factory)


@pytest.fixture
def rig(tmp_path, qualified_m11c):
    r = SmokeRig(tmp_path, qualified_m11c)
    r.declare()
    return r


def problems(rig) -> list[str]:
    c = rig.new_coordinator()
    return c.admission(c.scan(), c.surface())


def succeed(rig, *responses) -> C.AttemptResult:
    rig.script(*(responses or (no_action(),)))
    result = rig.new_coordinator().attempt()
    assert result.close.succeeded
    return result


def fail(rig, *responses) -> C.AttemptResult:
    rig.mutate = fail_parse
    rig.script(*(responses or (no_action(),)))
    result = rig.new_coordinator().attempt()
    rig.mutate = None
    assert not result.close.succeeded
    return result


def refused(rig, match: str) -> str:
    rig.script(no_action())
    with pytest.raises(C.SmokeRefused, match=match) as exc:
        rig.new_coordinator().attempt()
    return str(exc.value)


def write_owner(rig, kind: str, record) -> None:
    ident = getattr(record, E.OWNER_ID_FIELD[kind])
    persist(record, rig.root / S.OWNER / kind / f"{ident}.json", E.OWNER_MODELS[kind])


def failure_review(attempt_id: str, disposition: str = "no_repair", n: int = 900, **kw):
    if disposition == "no_repair":
        kw.setdefault("reason", "written past the coordinator")
    return E.FailureReview(
        kind="m11d_failure_review",
        format_version=1,
        review_id=str(uuid.UUID(int=n, version=4)),
        at=datetime(2026, 12, 6, tzinfo=UTC),
        attempt_id=attempt_id,
        disposition=disposition,
        repair_commit=kw.get("repair_commit"),
        reason=kw.get("reason"),
    )


# --- a successful smoke is terminal ---------------------------------------------------------------


def test_a_successful_natural_no_action_smoke_is_terminal_whatever_the_budget(rig) -> None:
    done = succeed(rig)
    record = json.loads((rig.root / done.close.run_record.path).read_text())
    assert record["proposal_status"] == "no_action" and record["execution"] is None
    state = rig.state()
    assert state.smoke_succeeded and state.reconciled_cumulative < S.CAP_USD - S.RESERVATION_USD
    status = rig.new_coordinator().status()
    assert status["smoke_succeeded"] is True and status["terminal"] == "SMOKE SUCCEEDED"
    assert status["admission_problems"] == [
        f"SMOKE SUCCEEDED: the M11D smoke is complete (['{done.attempt_id}']); no further attempt"
    ]  # the only reason: budget, isolation, surface and accounting all still allow it
    refused(rig, "SMOKE SUCCEEDED")
    assert len(rig.attempt_ids()) == 1


def test_a_successful_action_smoke_is_terminal(tmp_path, qualified_m11c) -> None:
    from tests.m8_executor_fakes import Rig as ExecutorRig

    rig = SmokeRig(tmp_path, qualified_m11c, executor=ExecutorRig().executor)
    rig.declare()
    succeed(rig, tool_use(1), valid_action())
    refused(rig, "SMOKE SUCCEEDED")


def test_no_owner_record_reopens_a_successful_smoke(rig) -> None:
    rig.script(status(529, "overloaded_error"), tool_use(1, usage(30_000)), no_action())
    done = rig.coordinator.attempt()  # a retried call, then success, above the reservation
    assert done.close.succeeded and done.close.accounting.state == S.UNRECONCILED
    a = done.attempt_id
    rig.new_coordinator().reconcile(
        attempt_ids=[a],
        amount_usd="0.31",
        source_category="usage_record",
        evidence_note="usage for the dedicated workspace",
    )
    rig.new_coordinator().review_overrun(attempt_ids=[a], note="reviewed the overrun")
    rig.declare()  # an otherwise-valid re-declaration of the same identity
    with pytest.raises(C.SmokeRefused, match="succeeded"):
        review(rig, a)
    state = rig.state()
    assert state.problems == [] and state.attempts[0].state == S.RECONCILED
    refused(rig, "SMOKE SUCCEEDED")
    assert len(rig.new_coordinator().status()["admission_problems"]) == 1  # nothing else blocks


def test_a_failed_attempt_can_t_be_reviewed_once_the_smoke_succeeded(rig) -> None:
    failed = fail(rig)
    review(rig, failed.attempt_id)
    succeed(rig)
    with pytest.raises(C.SmokeRefused, match="SMOKE SUCCEEDED"):
        review(rig, failed.attempt_id)


def test_a_persisted_review_of_a_successful_attempt_is_contradictory(rig) -> None:
    done = succeed(rig)
    write_owner(rig, "failure-review", failure_review(done.attempt_id))
    state = rig.state()
    assert any("names a successful attempt" in p for p in state.problems)
    assert state.smoke_succeeded  # still terminal


# --- every attempt that didn't succeed needs the owner's failure review ---------------------------


def test_an_unsuccessful_close_needs_a_failure_review_and_no_repair_clears_only_that(rig) -> None:
    failed = fail(rig)
    assert refused(rig, "failure review") and rig.new_coordinator().status()[
        "awaiting_failure_review"
    ] == [failed.attempt_id]
    review(rig, failed.attempt_id)
    assert problems(rig) == []
    rig.surface.source = (COMMIT, False)  # the review bypasses no surface rule
    refused(rig, "isn't clean")
    rig.surface.source = ("c" * 40, True)
    rig.surface.changed = frozenset({"C3"})
    refused(rig, "C3 is invalidated")  # nor requalification


def test_a_repair_review_with_a_landed_ancestor_commit_satisfies_the_review(rig) -> None:
    failed = fail(rig)
    rig.land(LANDED)
    record = review(rig, failed.attempt_id, "repair", repair_commit=LANDED)
    assert record.repair_commit == LANDED and record.reason is None
    assert problems(rig) == []


@pytest.mark.parametrize(
    "sha", ["1" * 39, "1" * 7, "g" * 40, "A" * 40, " " + "1" * 39, None, "", "1" * 41]
)
def test_a_repair_review_needs_a_full_hex_commit(rig, sha) -> None:
    failed = fail(rig)
    with pytest.raises(C.SmokeRefused, match="full 40-hex"):
        review(rig, failed.attempt_id, "repair", repair_commit=sha)
    assert not (rig.root / S.OWNER / "failure-review").exists()


def test_a_repair_commit_that_isn_t_an_ancestor_of_head_is_refused(rig) -> None:
    failed = fail(rig)
    rig.commit("2" * 40)  # on a side branch: absent from the failed attempt, never merged
    rig.land(LANDED, COMMIT)
    with pytest.raises(C.SmokeRefused, match="ancestor"):
        review(rig, failed.attempt_id, "repair", repair_commit="2" * 40)


def test_ancestry_is_rechecked_at_every_admission(rig) -> None:
    failed = fail(rig)
    rig.land(LANDED)
    review(rig, failed.attempt_id, "repair", repair_commit=LANDED)
    assert problems(rig) == []
    rig.surface.source = (COMMIT, True)  # the repair left HEAD's history
    refused(rig, "failure review")
    rig.surface.source = (LANDED, True)
    assert problems(rig) == []


def test_an_ancestry_check_that_raises_never_satisfies_a_repair_review(rig) -> None:
    failed = fail(rig)
    rig.land(LANDED)
    review(rig, failed.attempt_id, "repair", repair_commit=LANDED)
    coordinator = rig.new_coordinator()

    def broken(ancestor, descendant):
        raise OSError("git unavailable")

    coordinator.relation = broken
    assert any(
        "failure review" in p
        for p in coordinator.admission(coordinator.scan(), coordinator.surface())
    )


@pytest.mark.parametrize(
    "kw",
    [
        {"disposition": "maybe"},
        {"disposition": "no_repair", "reason": ""},
        {"disposition": "no_repair", "reason": "   "},
        {"disposition": "no_repair", "reason": "key sk-ant-api03-pasted"},
    ],
)
def test_an_invalid_failure_review_is_refused(rig, kw) -> None:
    failed = fail(rig)
    with pytest.raises(C.SmokeRefused):
        rig.new_coordinator().review_failure(attempt_id=failed.attempt_id, **kw)
    assert not (rig.root / S.OWNER / "failure-review").exists()


def test_a_failure_review_of_an_unknown_attempt_is_refused(rig) -> None:
    with pytest.raises(C.SmokeRefused, match="no such attempt"):
        review(rig, str(uuid.uuid4()))
    write_owner(rig, "failure-review", failure_review(str(uuid.uuid4())))
    assert any("unknown attempt" in p for p in rig.state().problems)


def test_contradictory_dispositions_are_refused_and_fail_closed_on_disk(rig) -> None:
    failed = fail(rig)
    review(rig, failed.attempt_id)
    with pytest.raises(C.SmokeRefused, match="already reviewed"):
        review(rig, failed.attempt_id, "repair", repair_commit=LANDED)
    write_owner(
        rig, "failure-review", failure_review(failed.attempt_id, "repair", repair_commit=LANDED)
    )
    assert any("contradictory failure reviews" in p for p in rig.state().problems)
    assert problems(rig)


def test_a_failure_review_never_clears_unreconciled(rig) -> None:
    rig.script(tool_use(1), SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    (crashed,) = rig.attempt_ids()
    review(rig, crashed)
    text = refused(rig, "UNRECONCILED")
    assert "failure review" not in text  # the review is in place; accounting still blocks


def test_a_failure_review_never_clears_unresolved(rig) -> None:
    rig.script(SimulatedKill())
    with pytest.raises(SimulatedKill):
        rig.coordinator.attempt()
    (crashed,) = rig.attempt_ids()
    rig.new_coordinator().mark_unresolved(attempt_ids=[crashed], note="no provider record")
    review(rig, crashed)
    refused(rig, "UNRESOLVED")


def test_a_failure_review_never_clears_malformed_evidence(rig) -> None:
    failed = fail(rig)
    review(rig, failed.attempt_id)
    (rig.root / "stray.txt").write_text("x")
    refused(rig, "malformed or contradictory")


def test_a_failure_review_never_clears_an_overrun(rig) -> None:
    failed = fail(rig, answer_with(30_000))
    review(rig, failed.attempt_id)
    refused(rig, "awaits owner review")
    rig.new_coordinator().review_overrun(attempt_ids=[failed.attempt_id], note="reviewed")
    assert problems(rig) == []


def answer_with(output_tokens: int):
    from tests.m11b4c_fakes import answer
    from tests.test_m9b2_loop import proposal

    return answer(proposal(), usage(output_tokens, inp=0))


# --- the repair commit's ancestry, against a real git history -------------------------------------


def _git(repo: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        [*cmd, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_commit_relation_reads_the_real_history(tmp_path) -> None:
    from safeops.experiment.smoke.accounting import Relation

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "a")
    a = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "b")
    b = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "side", a)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    c = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")

    def rel(x, y):
        return C.commit_relation(x, y, repo)

    assert rel(a, b) is Relation.YES and rel(b, b) is Relation.YES  # equality counts
    assert rel(c, b) is Relation.NO  # only on another branch
    assert rel("0" * 40, b) is Relation.UNKNOWN  # no such commit: never NO
    assert rel(a[:12], b) is Relation.UNKNOWN  # short
    assert rel(a.upper(), b) is Relation.UNKNOWN and rel("z" * 40, b) is Relation.UNKNOWN


def test_the_production_coordinator_checks_ancestry_with_git() -> None:
    assert C.build_smoke_coordinator().relation is C.commit_relation


# --- the CLI --------------------------------------------------------------------------------------


def test_the_failure_review_command_is_bounded(rig, monkeypatch) -> None:
    from typer.testing import CliRunner

    import safeops.cli as cli

    monkeypatch.setattr(cli, "_smoke", lambda: rig.new_coordinator())
    failed = fail(rig)
    run = CliRunner()

    def invoke(*args):
        return run.invoke(cli.app, ["smoke-review-failure", *args])

    cases = [
        ("--attempt", str(uuid.uuid4()), "--disposition", "no_repair", "--reason", "x"),
        ("--attempt", failed.attempt_id, "--disposition", "maybe"),
        ("--attempt", failed.attempt_id, "--disposition", "repair"),
        ("--attempt", failed.attempt_id, "--disposition", "repair", "--repair-commit", "1" * 12),
        ("--attempt", failed.attempt_id, "--disposition", "repair", "--repair-commit", "2" * 40),
        ("--attempt", failed.attempt_id, "--disposition", "no_repair"),
        ("--attempt", failed.attempt_id, "--disposition", "no_repair", "--reason", "sk-ant-x1"),
    ]
    for args in cases:
        out = invoke(*args)
        assert out.exit_code == cli.EXIT_SMOKE, (args, out.output)
        assert "Traceback" not in out.output and isinstance(out.exception, SystemExit)
    ok = invoke("--attempt", failed.attempt_id, "--disposition", "no_repair", "--reason", "fixed")
    assert ok.exit_code == 0 and "recorded" in ok.output
    names = [
        p.opts[0]
        for p in cli.typer.main.get_command(cli.app).commands["smoke-review-failure"].params
    ]
    assert names == ["--attempt", "--disposition", "--repair-commit", "--reason"]
    done = succeed(rig)
    out = invoke("--attempt", done.attempt_id, "--disposition", "no_repair", "--reason", "x")
    assert out.exit_code == cli.EXIT_SMOKE


# --- the smoke package is code M11C never exercised (0033 §A1) ------------------------------------


IMPORT_PROBE = """
import importlib, json, pkgutil, sys
import safeops.cli
import safeops.experiment.qualification as q
names = []
for info in pkgutil.iter_modules(q.__path__):
    names.append(importlib.import_module(q.__name__ + "." + info.name).__name__)
smoke = sorted(
    n for n in sys.modules
    if n == "safeops.experiment.smoke" or n.startswith("safeops.experiment.smoke.")
)
print(json.dumps({"imported": sorted(names), "smoke": smoke}))
"""


def test_neither_the_cli_nor_any_qualification_module_loads_the_smoke_package() -> None:
    """A fresh process: this one has already imported the smoke modules."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    out = subprocess.run(
        [sys.executable, "-c", IMPORT_PROBE],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    probe = json.loads(out.stdout.strip().splitlines()[-1])
    expected = sorted(
        "safeops.experiment.qualification." + p.stem
        for p in (ROOT / "safeops/experiment/qualification").glob("*.py")
        if p.stem != "__init__"
    )
    assert probe["imported"] == expected
    assert probe["smoke"] == []


@pytest.mark.parametrize(
    "path",
    [
        f"safeops/experiment/smoke/{p.name}"
        for p in (ROOT / "safeops/experiment/smoke").glob("*.py")
    ],
)
def test_every_smoke_module_is_classified_as_never_exercised(path) -> None:
    (reason,) = classify(FileChange(path, "old = 1\n", "new = 2\n"))
    assert reason.families == NONE and "never exercised" in reason.why


def test_a_smoke_only_repair_carries_the_qualification_forward(rig) -> None:
    failed = fail(rig)
    rig.land("d" * 40)
    review(rig, failed.attempt_id, "repair", repair_commit="d" * 40)
    smoke_only = affected(
        [FileChange("safeops/experiment/smoke/accounting.py", "a = 1\n", "a = 2\n")]
    )
    rig.surface.changed = smoke_only.families
    assert smoke_only.families == NONE and problems(rig) == []
    shared = affected([FileChange("safeops/experiment/schema.py", "a = 1\n", "a = 2\n")])
    rig.surface.changed = shared.families
    assert shared.families == frozenset({"C1", "C2", "C3", "C4"})
    refused(rig, "C1 is invalidated")


# --- is_pilot_run = true (0040, second owner amendment F) -----------------------------------------


def test_the_smoke_record_is_a_pre_freeze_pilot_run_kept_out_of_the_campaign(rig, tmp_path) -> None:
    from safeops.experiment import records

    journal = J.AttemptJournal(tmp_path, str(uuid.uuid4()))
    production = C.production_runner(tmp_path / "a" / S.RECORD, journal)
    assert production.records.provenance.is_pilot_run is True
    manifest = (rig.manifest.read_bytes(), rig.manifest.stat().st_mtime_ns)
    done = succeed(rig)
    record = json.loads((rig.root / done.close.run_record.path).read_text())
    assert record["provenance"]["is_pilot_run"] is True
    assert (rig.manifest.read_bytes(), rig.manifest.stat().st_mtime_ns) == manifest
    assert not records.RUNS_DIR.exists() or not any(records.RUNS_DIR.rglob("*.json"))
