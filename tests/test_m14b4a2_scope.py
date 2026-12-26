"""M14B-4a-2 boundaries (prompt §0, §4 step 09, §6 step 17; the B4a-2 handover's protected list;
decision 0047 §5's Gate-v1 protection condition; DN-OD-3's "phase_a.py unchanged"): everything
protected is byte-identical to the M14B-4a-1 closure (5f03a9a); the authorized changes are exactly
the new do-nothing modules, `commands.run` and its exit texts, the OD-1 platform reader and the
do-nothing factory in production.py, and decision 0048 (cli.py, the help text included, is
unchanged)."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import m14b4b_pin
import perfn1_pin
import pytest

REPO = Path(__file__).resolve().parent.parent
BASELINE = "5f03a9a8ab0de637f827b401a451bb6fea4bf6f9"  # M14B-4a-1 closed
COMMANDS = "safeops/experiment/campaign/execution/commands.py"
PRODUCTION = "safeops/experiment/campaign/execution/production.py"
DECISION = "docs/decisions/0048-m14b4a2-do-nothing-record-and-execution.md"
# Decision 0050 (the M14B owner-ruling compilation; it does not amend Decision 0047), by exact path.
DECISION_0050 = "docs/decisions/0050-m14b-owner-rulings.md"

PROTECTED = (
    # Gate-v1 dependencies (0047 §5) and the whole configuration
    "safeops/enums.py",
    "safeops/domain.py",
    "safeops/features",
    "safeops/gate",
    "safeops/policy.py",
    "config",
    # B1, B2 and every reviewed campaign service (phase_a.py: DN-OD-3)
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
    "safeops/experiment/campaign/execution/closing.py",
    # the runner, the V1-V4 record family, replay, the environment and the live entry points
    "safeops/experiment/runner.py",
    "safeops/experiment/schema.py",
    "safeops/experiment/records.py",
    "safeops/experiment/replay.py",
    "safeops/experiment/qualification",
    "safeops/environment",
    "safeops/verify",
    "safeops/faults",
    "safeops/kind_identity.py",
    "safeops/cluster.py",
    "safeops/bootstrap.py",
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
    "tests/m14b3b2b2_fakes.py",
    "safeops/cli.py",
)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, timeout=60, check=False
    )


def _baseline(rel: str) -> str:
    proc = _git("show", f"{BASELINE}:{rel}")
    if proc.returncode != 0:
        pytest.skip("the M14B-4a-1 closure commit is not available here")
    return proc.stdout


def test_protected_surfaces_are_unchanged_since_the_b4a1_closure() -> None:
    proc = _git("diff", "--name-only", BASELINE, "--", *PROTECTED)
    if proc.returncode != 0:
        pytest.skip("the M14B-4a-1 closure commit is not available here")
    # PERF-N1 (the owner's additive instruction, after M14B-4a-2): phase_a.py differs from 5f03a9a
    # only by exactly the PERF-N1 edits (tests/perfn1_pin.py); nothing else protected changed.
    # M14B-4b (the owner's issue #11 instruction): the three clean-tree readers differ from
    # 5f03a9a only by the issue #11 edits (tests/m14b4b_pin.py).
    assert sorted(proc.stdout.split()) == sorted((perfn1_pin.PHASE_A, *m14b4b_pin.READERS))
    untracked = _git("ls-files", "--others", "--exclude-standard", "--", *PROTECTED)
    assert untracked.stdout.split() == []
    perfn1_pin.check(REPO, BASELINE)
    m14b4b_pin.check(REPO, BASELINE)


def test_docs_change_only_by_decision_0048() -> None:
    proc = _git("diff", "--name-only", BASELINE, "--", "docs")
    if proc.returncode != 0:
        pytest.skip("the M14B-4a-1 closure commit is not available here")
    untracked = _git("ls-files", "--others", "--exclude-standard", "--", "docs").stdout.split()
    # M14B-4b: decision 0049 (its own implementation resolutions), by exact path.
    assert sorted(proc.stdout.split() + untracked) == [
        DECISION,
        m14b4b_pin.DECISION_0049,
        DECISION_0050,
    ]


def _top_level(text: str) -> dict[str, str]:
    out = {}
    for n in ast.parse(text).body:
        if isinstance(n, ast.FunctionDef | ast.ClassDef):
            key = n.name
        elif isinstance(n, ast.Assign | ast.AnnAssign):
            key = ast.unparse(n.targets[0] if isinstance(n, ast.Assign) else n.target)
        elif isinstance(n, ast.Import | ast.ImportFrom):
            names = ",".join(a.name for a in n.names)
            key = f"import {getattr(n, 'module', None) or ''}:{names}"
        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
            key = "<docstring>"
        else:  # pragma: no cover
            key = ast.unparse(n)
        assert key not in out, key
        out[key] = ast.get_source_segment(text, n)
    return out


def _changed(rel: str) -> set[str]:
    base, now = _top_level(_baseline(rel)), _top_level((REPO / rel).read_text())
    return {k for k in base.keys() | now.keys() if base.get(k) != now.get(k)}


def _members(text: str, cls: str) -> dict[str, str]:
    tree = ast.parse(text)
    (node,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls]
    out = {}
    for n in node.body:
        if isinstance(n, ast.FunctionDef):
            out[n.name] = ast.get_source_segment(text, n)
        elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
            out["<docstring>"] = ast.get_source_segment(text, n)
        else:
            out[ast.unparse(n)] = ast.get_source_segment(text, n)
    return out


def test_commands_change_only_in_run_and_its_exit_texts() -> None:
    assert _changed(COMMANDS) == {"run", "_EXIT_TEXT"}


def test_production_changes_only_in_the_od1_reader_and_the_do_nothing_factory() -> None:
    assert _changed(PRODUCTION) == {
        "<docstring>",  # the OD-1 sentence: observed now, no longer "deferred to M14B-4"
        "LiveReaders",
        "Production",
        "CTR_CONTAINERS_ARGV",
        "CTR_TASKS_ARGV",
        "CHAOS_MESH_PREFIX",
        "CHAOS_MESH_REQUIRED",
        "_CONTAINER_ID",
        "_CHAOS_VERSION",
        "_bounded_lines",
        "parse_ctr_containers",
        "parse_ctr_tasks",
        "running_chaos_mesh_version",
    }
    base, now = _baseline(PRODUCTION), (REPO / PRODUCTION).read_text()
    lr_base, lr_now = _members(base, "LiveReaders"), _members(now, "LiveReaders")
    assert {k for k in lr_base.keys() | lr_now.keys() if lr_base.get(k) != lr_now.get(k)} == {
        "platform",
        "_platform_freeze",
    }
    pr_base, pr_now = _members(base, "Production"), _members(now, "Production")
    assert {k for k in pr_base.keys() | pr_now.keys() if pr_base.get(k) != pr_now.get(k)} == {
        "do_nothing"
    }


def test_the_cli_is_unchanged_no_subcommand_or_option_added() -> None:
    """DN-OD-3: no new subcommand; `campaign run` keeps its signature (the dispatch test pins the
    registered commands too). The help text is carried, unchanged, to the whole-project review."""
    rel = "safeops/cli.py"
    assert (REPO / rel).read_text() == _baseline(rel)


def test_phase_a_is_byte_identical_to_the_b4a1_closure() -> None:
    """DN-OD-3: the do-nothing work left phase_a.py unchanged. Since then only the owner's
    additive PERF-N1 instruction changed it: byte-identical to 5f03a9a with exactly the PERF-N1
    edits (tests/perfn1_pin.py) applied, nothing else."""
    rel = "safeops/experiment/campaign/execution/phase_a.py"
    assert (REPO / rel).read_text() == perfn1_pin.apply(_baseline(rel))


def test_decision_0048_records_the_four_rulings_word_for_word() -> None:
    text = (REPO / DECISION).read_text()
    for line in (
        "> DN-OD-1: adopt the recommended taxonomy in `95-owner-decisions.md` using B1's committed"
        " rules, with no B1 change. Automatic retry only where retained structured evidence proves"
        " R1; otherwise an immediate unit-specific owner-review STOP. A fault that does not recover"
        " is a completed record, never a discard.",
        "> DN-OD-3: the next `safeops campaign run` after Phase-A completion executes the"
        " do-nothing block; no new subcommand; `phase_a.py` unchanged.",
        "> OD-1-M: option (a), host-side NodeInspector observation of the running Chaos Mesh"
        " images, failing closed on any ambiguity; option (b) is left to B4b.",
        "> These owner rulings do not amend Decision 0047.",
    ):
        assert line in text, line


def test_the_b1_only_do_nothing_fixture_is_not_the_mechanism() -> None:
    """The B3b-2b-2 handover's items 14-15: the test-only fixture never becomes the do-nothing
    mechanism. No production module and no M14B-4a-2 test uses it."""

    def used(path: Path) -> bool:
        tree = ast.parse(path.read_text())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                names |= {a.name for a in n.names}
        return "resolve_do_nothing" in names

    for path in sorted((REPO / "safeops").rglob("*.py")):
        assert not used(path), path
    for path in sorted((REPO / "tests").glob("*m14b4a2*.py")):
        assert not used(path), path


def test_never_the_legacy_freeze_open_campaign() -> None:
    """NB-2: no new module wires freeze.open_campaign."""
    for rel in (
        "safeops/experiment/campaign/do_nothing_record.py",
        "safeops/experiment/campaign/execution/do_nothing.py",
    ):
        tree = ast.parse((REPO / rel).read_text())
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module == "safeops.experiment.campaign.freeze":
                assert "open_campaign" not in {a.name for a in n.names}, rel
            if isinstance(n, ast.Attribute):
                assert n.attr != "open_campaign", rel
