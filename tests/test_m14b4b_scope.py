"""M14B-4b boundaries (the M14B-4b task prompt §2-§5; the owner's issue #11 instruction; decision
0047 §5's Gate-v1 protection condition; docs/decisions/0049): since the PERF-N1 closure (03cc0f3)
exactly the M14B-4b paths change; the three authoritative clean-tree readers differ only by the
issue #11 edits (tests/m14b4b_pin.py); B1, B2 admission and the freeze/evidence machinery, every
reviewed campaign service, phase_a.py, the runner, the environment, replay, configuration, the
command line and every Gate-v1 dependency are unchanged; the frozen classifier's treatment."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import m14b4b_pin
import pytest

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

REPO = Path(__file__).resolve().parent.parent
BASELINE = "03cc0f341c8322a8dc585407a5ad91643d3e300b"  # PERF-N1 closed
FINAL_FREEZE = m14b4b_pin.FINAL_FREEZE
DECISION_0049 = m14b4b_pin.DECISION_0049
# Decision 0050 (the M14B owner-ruling compilation; it does not amend Decision 0047), by exact path.
DECISION_0050 = "docs/decisions/0050-m14b-owner-rulings.md"
B4B_PRODUCTION_NEW = (m14b4b_pin.SHARED, FINAL_FREEZE)
B4B_TESTS_NEW = m14b4b_pin.TESTS_NEW
PROTECTED = (
    "safeops/enums.py",
    "safeops/domain.py",
    "safeops/features",
    "safeops/gate",
    "safeops/policy.py",
    "config",
    "safeops/experiment/campaign/manifest.py",
    "safeops/experiment/campaign/state.py",
    "safeops/experiment/campaign/schedule.py",
    "safeops/experiment/campaign/population.py",
    "safeops/experiment/campaign/durable.py",
    "safeops/experiment/campaign/evidence.py",
    "safeops/experiment/campaign/admission.py",
    "safeops/experiment/campaign/freeze.py",
    "safeops/experiment/campaign/opening.py",
    "safeops/experiment/campaign/qualification.py",
    "safeops/experiment/campaign/reconciliation.py",
    "safeops/experiment/campaign/rebuild.py",
    "safeops/experiment/campaign/refusal_detail.py",
    "safeops/experiment/campaign/oplock.py",
    "safeops/experiment/campaign/money.py",
    "safeops/experiment/campaign/do_nothing_record.py",
    "safeops/experiment/campaign/execution/phase_a.py",
    "safeops/experiment/campaign/execution/do_nothing.py",
    "safeops/experiment/campaign/execution/production.py",
    "safeops/experiment/campaign/execution/commands.py",
    "safeops/experiment/campaign/execution/quarantine.py",
    "safeops/experiment/campaign/execution/rebuild.py",
    "safeops/experiment/campaign/execution/qualify.py",
    "safeops/experiment/campaign/execution/closing.py",
    "safeops/experiment/campaign/execution/wiring.py",
    "safeops/experiment/campaign/execution/criteria.py",
    "safeops/experiment/campaign/execution/provider.py",
    "safeops/experiment/campaign/execution/identity.py",
    "safeops/experiment/campaign/execution/pricing.py",
    "safeops/experiment/runner.py",
    "safeops/experiment/schema.py",
    "safeops/experiment/replay.py",
    "safeops/experiment/smoke",
    "safeops/environment",
    "safeops/verify",
    "safeops/faults",
    "safeops/kind_identity.py",
    "safeops/cluster.py",
    "safeops/bootstrap.py",
    "safeops/cli.py",
    "faults",
    "invariants",
    "manifests",
    "CLAUDE.md",
    "Makefile",
    "pyproject.toml",
    "uv.lock",
    ".github",
    "tests/offline_fs_guard.py",
    "tests/conftest.py",
    "tests/perfn1_pin.py",
)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, timeout=60, check=False
    )


def _changed(*paths: str) -> list[str]:
    proc = _git("diff", "--name-only", BASELINE, "--", *paths)
    if proc.returncode != 0:  # no baseline object (a shallow checkout): nothing to compare
        pytest.skip("the PERF-N1 closure commit is not available here")
    untracked = _git("ls-files", "--others", "--exclude-standard", "--", *paths).stdout.split()
    return sorted(set(proc.stdout.split()) | set(untracked))


def test_exactly_the_m14b4b_paths_change_since_03cc0f3() -> None:
    assert _changed() == sorted((*m14b4b_pin.PATHS, DECISION_0050))


def test_protected_surfaces_and_gate_v1_dependencies_are_unchanged_since_03cc0f3() -> None:
    assert _changed(*PROTECTED) == []


def test_the_readers_differ_only_by_the_issue_11_edits() -> None:
    m14b4b_pin.check(REPO, BASELINE)


def test_the_qualification_package_changes_only_in_the_harness_reader() -> None:
    assert _changed("safeops/experiment/qualification") == [m14b4b_pin.HARNESS]


def test_docs_change_only_by_decision_0049() -> None:
    assert _changed("docs") == [DECISION_0049, DECISION_0050]


def test_decision_0049_quotes_the_owner_instruction_word_for_word() -> None:
    text = (REPO / DECISION_0049).read_text()
    assert (
        "> Owner instruction: B4b may change only the clean-tree/provenance Git reading in the"
        " authoritative readers issue #11 names (including `safeops/experiment/records.py`,"
        " `execution/checkout.py`, the qualification path, campaign-open and Phase-A admission),"
        " and only as far as needed to make them detect untracked files independently of user Git"
        " configuration with one shared semantics. This instruction does not authorize any other"
        " change to those files or to the runner, and does not amend Decision 0047.\n"
    ) in text
    assert "It does not amend Decision 0047" in text


def _imports(rel: str) -> set[str]:
    out = set()
    for n in ast.walk(ast.parse((REPO / rel).read_text())):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
    return out


def test_the_shared_semantics_module_is_standard_library_only() -> None:
    assert _imports(m14b4b_pin.SHARED) == {"__future__", "os"}


def test_the_tooling_never_reaches_replay_population_the_cli_a_provider_or_a_cluster() -> None:
    names = _imports(FINAL_FREEZE)
    for forbidden in (
        "safeops.experiment.replay",
        "safeops.experiment.campaign.population",
        "safeops.experiment.campaign.state",
        "safeops.cli",
        "safeops.models",
        "anthropic",
        "safeops.environment",
        "safeops.experiment.runner",
    ):
        assert not any(n == forbidden or n.startswith(forbidden + ".") for n in names), forbidden
    used = {
        n.attr if isinstance(n, ast.Attribute) else n.id
        for n in ast.walk(ast.parse((REPO / FINAL_FREEZE).read_text()))
        if isinstance(n, ast.Attribute | ast.Name)
    }
    for word in ("open_campaign", "make_event", "EventKind", "admit", "environ", "getenv"):
        assert word not in used, word


@pytest.mark.parametrize("path", (*B4B_PRODUCTION_NEW, *m14b4b_pin.READERS))
def test_every_m14b4b_production_path_invalidates_c1_to_c4(path) -> None:
    """Honest classification: the frozen 0033 §20.3 classifier treats each new or changed
    production path as a shared surface (every family)."""
    reasons = V.classify(V.FileChange(path, "x = 1\n", "x = 2\n"))
    assert reasons and frozenset().union(*(r.families for r in reasons)) == frozenset(FAMILY_ORDER)


def test_the_real_reader_changes_invalidate_c1_to_c4() -> None:
    for rel in m14b4b_pin.READERS:
        proc = _git("show", f"{BASELINE}:{rel}")
        if proc.returncode != 0:
            pytest.skip("the PERF-N1 closure commit is not available here")
        reasons = V.classify(V.FileChange(rel, proc.stdout, (REPO / rel).read_text()))
        families = frozenset().union(*(r.families for r in reasons))
        assert families == frozenset(FAMILY_ORDER), rel


@pytest.mark.parametrize("path", (*B4B_TESTS_NEW, DECISION_0049))
def test_every_new_test_and_document_path_is_classified_on_purpose(path) -> None:
    (reason,) = V.classify(V.FileChange(path, None, "x = 1\n"))
    assert reason.families == frozenset()


def test_the_new_files_exist() -> None:
    for path in (*B4B_PRODUCTION_NEW, DECISION_0049, *B4B_TESTS_NEW):
        assert (REPO / path).is_file(), path
