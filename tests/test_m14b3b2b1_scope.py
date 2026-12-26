"""M14B-3b-2b-1 boundaries: protected surfaces unchanged since the B3b-2a closure (cb5c4cf), the
frozen classifier's treatment of the new paths, and no close, population, do-nothing, replay or
B4 implementation in this half (decision 0047 A19.8, A19.9, A15.7, §18; the owner split)."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import m14b4b_pin
import perfn1_pin
import pytest

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

REPO = Path(__file__).resolve().parent.parent
BASELINE = "cb5c4cffe2547f03e4d3e87e10345a04a3a9c531"  # M14B-3b-2a closed
# M14B-4a-2 committed decision 0048 (DN-OD-2) after this baseline: the one docs change admitted,
# by exact path (owner instruction, PERF-N1 follow-up; it does not amend Decision 0047).
DECISION_0048 = "docs/decisions/0048-m14b4a2-do-nothing-record-and-execution.md"
# Decision 0050 (the M14B owner-ruling compilation; it does not amend Decision 0047), by exact path.
DECISION_0050 = "docs/decisions/0050-m14b-owner-rulings.md"

B3B2B1_PRODUCTION_NEW = (
    "safeops/experiment/campaign/execution/commands.py",
    "safeops/experiment/campaign/execution/production.py",
)
B3B2B1_TESTS = (
    "tests/m14b3b2b1_fakes.py",
    "tests/test_m14b3b2b1_cli.py",
    "tests/test_m14b3b2b1_open.py",
    "tests/test_m14b3b2b1_phase_a.py",
    "tests/test_m14b3b2b1_qualify.py",
    "tests/test_m14b3b2b1_scope.py",
    "tests/test_m14b3b2b1_wiring.py",
)
PROTECTED = (
    "safeops/experiment/runner.py",
    "safeops/experiment/replay.py",
    "safeops/experiment/schema.py",
    "safeops/experiment/records.py",
    "safeops/experiment/campaign/manifest.py",
    "safeops/experiment/campaign/state.py",
    "safeops/experiment/campaign/schedule.py",
    "safeops/experiment/campaign/population.py",
    "safeops/experiment/campaign/admission.py",
    "safeops/experiment/campaign/freeze.py",
    "safeops/experiment/campaign/evidence.py",
    "safeops/experiment/campaign/qualification.py",
    # reconciliation.py: since 7de0638 changed only by the owner-authorized F-RC1 and RV-F1
    # code (M14B-3b-2b-2), pinned by tests/test_m14b3b2b2_scope.py
    "safeops/experiment/campaign/opening.py",
    "safeops/experiment/campaign/rebuild.py",
    "safeops/experiment/campaign/refusal_detail.py",
    "safeops/experiment/campaign/oplock.py",
    "safeops/experiment/campaign/durable.py",
    "safeops/experiment/campaign/execution/phase_a.py",
    "safeops/experiment/campaign/execution/quarantine.py",
    "safeops/experiment/campaign/execution/rebuild.py",
    "safeops/experiment/campaign/execution/qualify.py",
    "safeops/experiment/campaign/execution/checkout.py",
    "safeops/experiment/campaign/execution/wiring.py",
    "safeops/experiment/campaign/execution/criteria.py",
    "safeops/experiment/campaign/execution/provider.py",
    "safeops/experiment/campaign/execution/identity.py",
    "safeops/experiment/campaign/execution/pricing.py",
    "safeops/experiment/qualification",
    "safeops/environment",
    "safeops/features",
    "safeops/gate",
    "safeops/kind_identity.py",
    "safeops/cluster.py",
    "safeops/bootstrap.py",
    "config",
    "faults",
    "invariants",
    "manifests",
    "docs",
    "CLAUDE.md",
)


def _diff(*paths: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", BASELINE, "--", *paths],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:  # no baseline object (a shallow checkout): nothing to compare
        pytest.skip("the B3b-2a closure commit is not available here")
    untracked = subprocess.run(  # M14B-4b: an added, not yet committed file is a change too
        ["git", "ls-files", "--others", "--exclude-standard", "--", *paths],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return sorted(
        {line for line in proc.stdout.splitlines() + untracked.stdout.splitlines() if line}
    )


def test_protected_surfaces_are_unchanged_since_the_b3b2a_closure() -> None:
    # PERF-N1 (the owner's additive instruction): phase_a.py may differ from cb5c4cf only by
    # exactly the PERF-N1 edits (tests/perfn1_pin.py); the only other protected change is the
    # committed decision 0048, admitted by exact path; every other protected path is unchanged.
    # M14B-4b (the owner's issue #11 instruction): the three clean-tree readers differ only by the
    # issue #11 edits (tests/m14b4b_pin.py), and decision 0049 is admitted by exact path.
    skip = (perfn1_pin.PHASE_A, *m14b4b_pin.READERS)
    assert [p for p in _diff(*PROTECTED) if p not in skip] == [
        DECISION_0048,
        m14b4b_pin.DECISION_0049,
        DECISION_0050,
    ]
    perfn1_pin.check(REPO, BASELINE)
    m14b4b_pin.check(REPO, BASELINE)


@pytest.mark.parametrize("path", B3B2B1_PRODUCTION_NEW)
@pytest.mark.parametrize(("old", "new"), [("x = 1\n", "x = 2\n"), (None, "x = 1\n")])
def test_every_new_production_path_invalidates_c1_to_c4(path, old, new) -> None:
    (reason,) = V.classify(V.FileChange(path, old, new))
    assert reason.families == frozenset(FAMILY_ORDER)
    assert reason.why == "shared surface: the M14 campaign evidence core"


@pytest.mark.parametrize("path", (*B3B2B1_TESTS, "scripts/mutants.toml"))
def test_every_new_test_and_tooling_path_is_classified_on_purpose(path) -> None:
    (reason,) = V.classify(V.FileChange(path, "x = 1\n", "x = 2\n"))
    assert reason.families == frozenset()


def test_the_cli_change_is_classified_honestly() -> None:
    """The frozen classifier, on the actual cli.py change: the campaign registration is
    module-level (the group and its import), which invalidates C1-C4 exactly as the new campaign
    modules already do; no M11C qualification component (qualify, qualify_preflight,
    qualify_review, qualify_status, _qualification) is changed, and every new campaign function is
    a component M11C never ran."""
    proc = subprocess.run(
        ["git", "show", f"{BASELINE}:safeops/cli.py"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip("the B3b-2a closure commit is not available here")
    new = (REPO / "safeops/cli.py").read_text()
    reasons = V.classify(V.FileChange("safeops/cli.py", proc.stdout, new))
    by_component = {r.component: r.families for r in reasons}
    assert by_component.pop("<module>") == frozenset(FAMILY_ORDER)
    for name in (
        "qualify",
        "qualify_preflight",
        "qualify_review",
        "qualify_status",
        "_qualification",
    ):
        assert name not in by_component, name
    assert by_component and all(f == frozenset() for f in by_component.values()), by_component


def test_the_new_files_exist() -> None:
    for path in B3B2B1_PRODUCTION_NEW + B3B2B1_TESTS:
        assert (REPO / path).is_file(), path


def _tree(rel: str) -> ast.AST:
    return ast.parse((REPO / rel).read_text())


def _imports(rel: str) -> set[str]:
    out = set()
    for n in ast.walk(_tree(rel)):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
    return out


@pytest.mark.parametrize("rel", B3B2B1_PRODUCTION_NEW)
def test_no_close_population_do_nothing_replay_or_freeze_writer_here(rel) -> None:
    names = _imports(rel)
    for forbidden in (
        "safeops.experiment.replay",
        "safeops.experiment.campaign.population",
        "safeops.cli",
    ):
        assert not any(n == forbidden or n.startswith(forbidden + ".") for n in names), rel
    tree = _tree(rel)
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names_used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used = attrs | names_used
    for word in (
        "CAMPAIGN_CLOSED",
        "CAMPAIGN_OPENED",
        "build_population",
        "build_freeze",
        "render_capacity_proof",
        "DO_NOTHING",
        "do_nothing_positions",
        "close",
    ):
        assert word not in used, (rel, word)


def test_only_the_cli_imports_replay_for_the_one_record_check() -> None:
    """Replay is wired only at the authorized command-line boundary (0045/0046; B3b-2a handover
    item 7): the campaign package never imports it, and cli.py imports it only inside the
    qualification's one-record check and the existing `safeops replay` command."""
    tree = _tree("safeops/cli.py")
    users = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for n in ast.walk(fn):
                if isinstance(n, ast.ImportFrom) and n.module == "safeops.experiment.replay":
                    users.append(fn.name)
    assert sorted(set(users)) == ["_one_record_replay", "replay"]


def test_the_frozen_schedule_is_consumed_never_rebuilt_here() -> None:
    for rel in B3B2B1_PRODUCTION_NEW + ("safeops/cli.py",):
        names = _imports(rel)
        assert "safeops.experiment.campaign.schedule" not in names, rel
        text = (REPO / rel).read_text()
        for word in ("ranked_pairs", "rank_key", "phase_a_positions", "schedule_bytes"):
            assert word not in text, (rel, word)
