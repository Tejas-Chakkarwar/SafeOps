"""M14B-3a: every new or modified production module is classified on purpose by the frozen 0033
§20.3 invalidation classifier (the existing `safeops/experiment/campaign/*` rule, which also
covers the campaign/execution/ subpackage; runner.py keeps its existing NEVER_EXERCISED rule),
with no classifier change; the package boundary holds; and no real final-freeze artifact is
created (A19.8; checked around a full flow in test_m14b3a_qualification_flow).
Offline; no git, no cluster."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

REPO_ROOT = Path(__file__).resolve().parent.parent
EXECUTION = REPO_ROOT / "safeops/experiment/campaign/execution"
B3A_EXECUTION_MODULES = (
    "safeops/experiment/campaign/execution/__init__.py",
    "safeops/experiment/campaign/execution/checkout.py",  # M14B-3b-1, the same package rule
    "safeops/experiment/campaign/execution/closing.py",  # M14B-3b-2b-2, the same package rule
    "safeops/experiment/campaign/execution/commands.py",  # M14B-3b-2b-1, the same package rule
    "safeops/experiment/campaign/execution/criteria.py",
    "safeops/experiment/campaign/execution/do_nothing.py",  # M14B-4a-2, the same package rule
    "safeops/experiment/campaign/execution/final_freeze.py",  # M14B-4b, the same package rule
    "safeops/experiment/campaign/execution/identity.py",
    "safeops/experiment/campaign/execution/phase_a.py",  # M14B-3b-2a, the same package rule
    "safeops/experiment/campaign/execution/pricing.py",
    "safeops/experiment/campaign/execution/production.py",  # M14B-3b-2b-1, the same package rule
    "safeops/experiment/campaign/execution/provider.py",
    "safeops/experiment/campaign/execution/qualify.py",
    "safeops/experiment/campaign/execution/quarantine.py",  # M14B-3b-2a, the same package rule
    "safeops/experiment/campaign/execution/rebuild.py",  # M14B-3b-1, the same package rule
    "safeops/experiment/campaign/execution/wiring.py",
)
B3A_CORE_MODULES = (
    "safeops/experiment/campaign/admission.py",
    "safeops/experiment/campaign/durable.py",
    "safeops/experiment/campaign/qualification.py",
    "safeops/experiment/campaign/reconciliation.py",
)


def test_the_literal_execution_list_is_the_whole_subpackage() -> None:
    on_disk = sorted(p.relative_to(REPO_ROOT).as_posix() for p in EXECUTION.rglob("*.py"))
    assert on_disk == sorted(B3A_EXECUTION_MODULES)


@pytest.mark.parametrize("path", B3A_EXECUTION_MODULES + B3A_CORE_MODULES)
@pytest.mark.parametrize(("old", "new"), [("x = 1\n", "x = 2\n"), (None, "x = 1\n")])
def test_every_b3a_campaign_module_invalidates_c1_to_c4(path, old, new) -> None:
    (reason,) = V.classify(V.FileChange(path, old, new))
    assert reason.families == frozenset(FAMILY_ORDER) == frozenset({"C1", "C2", "C3", "C4"})
    assert reason.why == "shared surface: the M14 campaign evidence core"


def test_the_runner_seam_keeps_its_existing_rule() -> None:
    (reason,) = V.classify(V.FileChange("safeops/experiment/runner.py", "x = 1\n", "x = 2\n"))
    assert reason.families == frozenset()
    assert reason.why == "code M11C never exercised: the Phase-A runner (§A1)"


def _imports(path: Path) -> set[str]:
    out = set()
    for n in ast.walk(ast.parse(path.read_text())):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
    return out


def test_the_pure_core_never_imports_the_execution_layer() -> None:
    for path in (REPO_ROOT / "safeops/experiment/campaign").glob("*.py"):
        assert not any("campaign.execution" in m for m in _imports(path)), path


# M14B-3b-2b-1: the `safeops campaign` command line is the one authorized caller of the execution
# layer, and it reaches only the command flows and the production wiring.
CLI_EXECUTION_IMPORTS = {
    "safeops.experiment.campaign.execution.commands",
    "safeops.experiment.campaign.execution.production",
}


def _cli_allowed(name: str) -> bool:
    """The execution package itself (`from ... import commands`) or one of the two modules."""
    return name == "safeops.experiment.campaign.execution" or any(
        name == m or name.startswith(m + ".") for m in CLI_EXECUTION_IMPORTS
    )


def test_nothing_outside_the_campaign_package_imports_the_execution_layer() -> None:
    campaign = REPO_ROOT / "safeops/experiment/campaign"
    for path in (REPO_ROOT / "safeops").rglob("*.py"):
        if campaign in path.parents:
            continue
        found = {m for m in _imports(path) if "campaign.execution" in m}
        if path == REPO_ROOT / "safeops/cli.py":
            assert all(_cli_allowed(n) for n in found), found
        else:
            assert not found, path


def test_no_execution_module_imports_replay() -> None:
    for path in EXECUTION.rglob("*.py"):
        assert not any(m.startswith("safeops.experiment.replay") for m in _imports(path)), path
