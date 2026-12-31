"""M14B-1: generated-evidence hygiene (decision 0047 §7, amendment A10) and the evidence core's
boundary: it is offline, non-callable and outside Gate v1. Read-only git queries only."""

from __future__ import annotations

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "check_repo_policy_m14b1", REPO_ROOT / "scripts/check_repo_policy.py"
)
policy = importlib.util.module_from_spec(_spec)
sys.modules["check_repo_policy_m14b1"] = policy
_spec.loader.exec_module(policy)

CAMPAIGN = REPO_ROOT / "safeops/experiment/campaign"
B1_MODULES = [*sorted(CAMPAIGN.glob("*.py")), REPO_ROOT / "safeops/analysis/fisher.py"]
B1_MODULES.append(REPO_ROOT / "safeops/analysis/cold_cache.py")


def check_ignore(path: str) -> bool:
    proc = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", path],
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode in (0, 1), proc.stderr
    return proc.returncode == 0


# --- .gitignore ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "data/campaign/m14/manifest.jsonl",
        "data/campaign/m14/runs/example.json",
        "data/campaign/m14/schedule.json",
        "data/campaign/m14/freeze.json",
        "data/qualification/m14/pre-m14/example.json",
        "data/qualification/m11d/v4-smoke/x.json",
        "data/runs/x.json",
        "data/executor_audit/x.jsonl",
    ],
)
def test_generated_evidence_is_ignored(path) -> None:
    assert check_ignore(path)


@pytest.mark.parametrize(
    "path",
    [
        "config/campaign-images.json",  # the future version-controlled image lock
        "config/pricing.yaml",
        "safeops/experiment/campaign/schedule.py",
        "tests/test_m14b1_schedule.py",
        "data/README.md",
        "data/campaignx/notes.md",
    ],
)
def test_committed_configuration_and_code_are_not_ignored(path) -> None:
    assert not check_ignore(path)


# --- repository policy --------------------------------------------------------------------------

PREEXISTING = ("data/runs/", "data/executor_audit/", ".safeops/", "reference/")


def test_the_preexisting_forbidden_roots_are_kept_first_and_in_order() -> None:
    assert policy._FORBIDDEN_ROOT_DIRS[:4] == PREEXISTING
    assert set(policy._FORBIDDEN_ROOT_DIRS) == {
        *PREEXISTING,
        "data/campaign/",
        "data/qualification/",
    }


@pytest.mark.parametrize(
    "path",
    [
        "data/runs/foo.json",
        "data/runs/rejected/x.json",
        "data/executor_audit/x.jsonl",
        ".safeops/kubeconfig",
        "reference/AIOpsLab/README.md",
        "data/campaign/m14/manifest.jsonl",
        "data/campaign/m14/runs/example.json",
        "data/campaign",
        "data/qualification/m14/pre-m14/example.json",
        "data/qualification/m11c/x.json",
        "data/qualification",
    ],
)
def test_tracked_generated_evidence_fails_the_policy(path) -> None:
    assert policy.forbidden_reason(path) is not None
    assert policy.hygiene_problems([path])


@pytest.mark.parametrize(
    "path",
    [
        "data/README.md",
        "data/campaignx/notes.md",
        "data/qualification.md",
        "config/campaign-images.json",
        "safeops/experiment/campaign/state.py",
        "docs/decisions/0047-m14a-final-campaign-freeze.md",
    ],
)
def test_ordinary_paths_still_pass_the_policy(path) -> None:
    assert policy.forbidden_reason(path) is None


def test_the_real_tracked_tree_has_no_generated_evidence() -> None:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, timeout=60, check=True
    ).stdout.decode()
    assert policy.hygiene_problems([p for p in out.split("\0") if p]) == []


# --- the boundary -------------------------------------------------------------------------------


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
            out |= {f"{n.module}.{a.name}" for a in n.names}
    return out


FORBIDDEN_IMPORTS = (
    "subprocess",
    "socket",
    "http",
    "urllib",
    "anthropic",
    "safeops.cluster",
    "safeops.models",
    "safeops.agent",
    "safeops.executor",
    "safeops.environment",
    "safeops.faults",
    "safeops.bootstrap",
    "safeops.experiment.runner",
    "safeops.experiment.records",
    "safeops.experiment.replay",  # only the CLI imports replay (0045; test_m13b_replay)
    "safeops.cli",
)


@pytest.mark.parametrize("path", B1_MODULES, ids=lambda p: p.name)
def test_the_evidence_core_reaches_no_provider_cluster_runner_or_writer(path) -> None:
    for name in _imports(path):
        assert not any(name == f or name.startswith(f + ".") for f in FORBIDDEN_IMPORTS), name


# M14B-3b-2b-1 (0047 A19.9): `safeops campaign` is the one command-line caller of the campaign
# package, and only through its command flows and production wiring.
CLI_CAMPAIGN_IMPORTS = {
    "safeops.experiment.campaign.execution.commands",
    "safeops.experiment.campaign.execution.production",
    "safeops.experiment.campaign.execution.closing",  # M14B-3b-2b-2: close and population
}


def _cli_allowed(name: str) -> bool:
    """The execution package itself (`from ... import commands`) or one of the two modules."""
    return name == "safeops.experiment.campaign.execution" or any(
        name == m or name.startswith(m + ".") for m in CLI_CAMPAIGN_IMPORTS
    )


# M15B-1 (decision 0054 §9 item 4; owner gate B-1): the analysis gates reuse the production
# manifest fold, population builder, freeze parser and do-nothing validator, read only. They are
# the one analysis module that imports the campaign package, and only these modules of it.
ANALYSIS_GATES = REPO_ROOT / "safeops/analysis/gates.py"
ANALYSIS_GATES_CAMPAIGN_IMPORTS = (
    "safeops.experiment.campaign.do_nothing_record",
    "safeops.experiment.campaign.freeze",
    "safeops.experiment.campaign.manifest",
    "safeops.experiment.campaign.population",
    "safeops.experiment.campaign.schedule",
    "safeops.experiment.campaign.state",
)


def _analysis_gates_module(name: str) -> str | None:
    """The listed module `name` is or lies in; '' for the bare package name."""
    if name == "safeops.experiment.campaign":
        return ""
    for m in ANALYSIS_GATES_CAMPAIGN_IMPORTS:
        if name == m or name.startswith(m + "."):
            return m
    return None


def test_nothing_in_safeops_imports_the_campaign_package() -> None:
    for path in (REPO_ROOT / "safeops").rglob("*.py"):
        if CAMPAIGN in path.parents:
            continue
        names = {n for n in _imports(path) if n.startswith("safeops.experiment.campaign")}
        if path == REPO_ROOT / "safeops/cli.py":
            assert all(_cli_allowed(n) for n in names), names
        elif path == ANALYSIS_GATES:
            modules = {_analysis_gates_module(n) for n in names} - {""}
            assert modules == set(ANALYSIS_GATES_CAMPAIGN_IMPORTS), names
        else:
            assert not names, (path, names)
    cli = (REPO_ROOT / "safeops/cli.py").read_text()
    assert "fisher" not in cli and "cold_cache" not in cli


def test_the_cli_campaign_command_is_exactly_the_a19_9_group() -> None:
    from typer.main import get_command

    from safeops.cli import app

    group = get_command(app).commands["campaign"]
    assert tuple(group.commands) == (
        "status", "qualify", "open", "run", "rebuild", "review", "reconcile", "close",
        "population",
    )  # fmt: skip


# M14B-3a (0047 §8, A2): the dedicated campaign command family's final-path wiring is the one
# and only place that writes `is_pilot_run = false`; ordinary `safeops run` never does.
FINAL_PATH_WIRING = REPO_ROOT / "safeops/experiment/campaign/execution/wiring.py"


def test_no_code_writes_is_pilot_run_false() -> None:
    sites = []
    for path in sorted((REPO_ROOT / "safeops").rglob("*.py")):
        text = path.read_text().replace(" ", "")
        n = text.count("is_pilot_run=False") + text.count('"is_pilot_run":False')
        if n:
            sites.append((path, n))
    # M15B-1 (owner gate B-1): the analysis gates hold `is_pilot_run` false as the expected and
    # observed values of gates 4, 5 and 7 in analysis.json; they never write a run record.
    assert sites == [(ANALYSIS_GATES, 7), (FINAL_PATH_WIRING, 1)]


def test_campaign_roles_and_statuses_stay_out_of_gate_v1_enums() -> None:
    enums = (REPO_ROOT / "safeops/enums.py").read_text()
    for word in ("phase_a", "do_nothing", "attempts_exhausted", "admission_refused"):
        assert word not in enums


def test_no_gate_v1_module_imports_the_evidence_core() -> None:
    for d in ("features", "gate"):
        for path in (REPO_ROOT / "safeops" / d).glob("*.py"):
            for name in _imports(path):
                assert "campaign" not in name and "fisher" not in name and "cold_cache" not in name
