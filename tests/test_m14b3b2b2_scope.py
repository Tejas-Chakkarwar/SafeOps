"""M14B-3b-2b-2 boundaries: replay, the replay command and every Gate-v1 dependency unchanged
since the B3b-2b-1 closure (7de0638); B1's fold and population unchanged; close and population
live in one new module that adds no close gate, no do-nothing path and no second writer; the
frozen classifier's treatment of the changed paths (decision 0047 §5, §18, A15.7, A19.9; 0045)."""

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
BASELINE = "7de063875e38c11bc491c5f8ddd3257afa4a8c0a"  # M14B-3b-2b-1 closed
CLOSING = "safeops/experiment/campaign/execution/closing.py"

# 0047 §5's Gate-v1 dependencies, replay and the replay command's module, B1 and every reviewed
# campaign service, the runner/environment surfaces, the offline guard and the live entry point.
PROTECTED = (
    "safeops/enums.py",
    "safeops/domain.py",
    "safeops/features",
    "safeops/gate",
    "safeops/policy.py",
    "config",
    "safeops/experiment/replay.py",
    "safeops/experiment/schema.py",
    "safeops/experiment/records.py",
    "safeops/experiment/runner.py",
    "safeops/experiment/campaign/manifest.py",
    "safeops/experiment/campaign/state.py",
    "safeops/experiment/campaign/schedule.py",
    "safeops/experiment/campaign/population.py",
    "safeops/experiment/campaign/admission.py",
    "safeops/experiment/campaign/freeze.py",
    "safeops/experiment/campaign/evidence.py",
    "safeops/experiment/campaign/qualification.py",
    # reconciliation.py: only the owner-authorized F-RC1 and RV-F1 code (pinned below)
    "safeops/experiment/campaign/opening.py",
    "safeops/experiment/campaign/rebuild.py",
    "safeops/experiment/campaign/refusal_detail.py",
    "safeops/experiment/campaign/oplock.py",
    "safeops/experiment/campaign/durable.py",
    "safeops/experiment/campaign/money.py",
    "safeops/experiment/campaign/execution/phase_a.py",
    "safeops/experiment/campaign/execution/production.py",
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
    "safeops/kind_identity.py",
    "safeops/cluster.py",
    "safeops/bootstrap.py",
    "faults",
    "invariants",
    "manifests",
    "docs",
    "CLAUDE.md",
    "Makefile",
    "pyproject.toml",
    "uv.lock",
    ".github",
    "tests/offline_fs_guard.py",
    "tests/conftest.py",
)
B3B2B2_TESTS = (
    "tests/m14b3b2b2_fakes.py",
    "tests/test_m14b3b2b2_close.py",
    "tests/test_m14b3b2b2_population.py",
    "tests/test_m14b3b2b2_replay_boundary.py",
    "tests/test_m14b3b2b2_matrix.py",
    "tests/test_m14b3b2b2_250.py",
    "tests/test_m14b3b2b2_scope.py",
    "tests/test_m14b3b2b2_reconcile_after_close.py",
    "tests/test_m14b3b2b2_reconcile_rvf1.py",
)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, timeout=60, check=False
    )


def _baseline(rel: str) -> str:
    proc = _git("show", f"{BASELINE}:{rel}")
    if proc.returncode != 0:
        pytest.skip("the B3b-2b-1 closure commit is not available here")
    return proc.stdout


# M14B-4a-2's two owner-authorized changes inside this list (DN-OD-2: decision 0048; OD-1-M and
# DN-OD-3: production.py's platform reader and do-nothing factory), each pinned member by member
# against 5f03a9a in tests/test_m14b4a2_scope.py. Nothing else here may differ.
B4A2_AUTHORIZED = (
    "docs/decisions/0048-m14b4a2-do-nothing-record-and-execution.md",
    "safeops/experiment/campaign/execution/production.py",
)


# Decision 0050 (the M14B owner-ruling compilation; it does not amend Decision 0047), by exact path.
DECISION_0050 = "docs/decisions/0050-m14b-owner-rulings.md"


def test_protected_surfaces_and_gate_v1_dependencies_are_unchanged_since_7de0638() -> None:
    proc = _git("diff", "--name-only", BASELINE, "--", *PROTECTED)
    if proc.returncode != 0:
        pytest.skip("the B3b-2b-1 closure commit is not available here")
    untracked = _git("ls-files", "--others", "--exclude-standard", "--", *PROTECTED)
    # PERF-N1 (the owner's additive instruction): phase_a.py differs from 7de0638 only by exactly
    # the PERF-N1 edits (tests/perfn1_pin.py).
    # M14B-4b (the owner's issue #11 instruction): the three clean-tree readers differ only by the
    # issue #11 edits (tests/m14b4b_pin.py); decision 0049 by exact path.
    assert sorted(set(proc.stdout.split()) | set(untracked.stdout.split())) == sorted(
        (
            *B4A2_AUTHORIZED,
            perfn1_pin.PHASE_A,
            *m14b4b_pin.READERS,
            m14b4b_pin.DECISION_0049,
            DECISION_0050,
        )
    )
    perfn1_pin.check(REPO, BASELINE)
    m14b4b_pin.check(REPO, BASELINE)


RECONCILIATION = "safeops/experiment/campaign/reconciliation.py"
B3B2A_CLOSURE = "cb5c4cffe2547f03e4d3e87e10345a04a3a9c531"
F_RC1_GUARD = """    if state.closed is not None:
        # F-RC1 (owner ruling, M14B-3b-2b-2): once B1's fold has accepted the campaign's close
        # (normal or termination), nothing is retained or appended: no orphan evidence.
        raise ReconciliationError("the campaign is already closed: nothing is reconciled")
"""
COMMANDS = "safeops/experiment/campaign/execution/commands.py"


def _top_level(text: str) -> dict[str, str]:
    """Each top-level statement's source, keyed by what it defines."""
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
        else:  # pragma: no cover - neither module has another kind of statement
            key = ast.unparse(n)
        assert key not in out, key
        out[key] = ast.get_source_segment(text, n)
    return out


def _changed(rel: str) -> set[str]:
    base, now = _top_level(_baseline(rel)), _top_level((REPO / rel).read_text())
    return {k for k in base.keys() | now.keys() if base.get(k) != now.get(k)}


def test_reconciliation_changed_only_by_the_owner_authorized_f_rc1_and_rv_f1_code() -> None:
    """The authorized changes to protected code in B3b-2b-2 (the owner's F-RC1 and RV-F1 rulings):
    reconcile_campaign, its two new helpers, the two new exception classes and the manifest
    import. Every other top-level statement of reconciliation.py is byte-identical to 7de0638
    (itself identical to the B3b-2a closure, which the B3b-2b-1 scope test pinned)."""
    base = _baseline(RECONCILIATION)
    earlier = _git("show", f"{B3B2A_CLOSURE}:{RECONCILIATION}")
    if earlier.returncode != 0:
        pytest.skip("the B3b-2a closure commit is not available here")
    assert earlier.stdout == base
    assert _changed(RECONCILIATION) == {
        "reconcile_campaign",
        # M14B-4a (QR-RV1 owner ruling): the qualification path; pinned against bf3bf45 by
        # tests/test_m14b4a_qr_rv1.py::test_qr_rv1_changes_only_the_authorized_code
        "reconcile_qualification",
        "_input",
        "_retained_for_retry",
        "RetainedReconciliationMismatch",
        "RetainedReconciliationUnverifiable",
        "import safeops.experiment.campaign.manifest:"
        "Accounting,EventKind,make_event,parse_manifest",
        "import safeops.experiment.campaign.manifest:"
        "Accounting,EventKind,ManifestError,make_event,parse_manifest,serialize_event",
    }
    assert F_RC1_GUARD in (REPO / RECONCILIATION).read_text()


def test_commands_changed_only_in_reconcile_and_the_phase_a_complete_text() -> None:
    """RV-F1 changes commands.reconcile only; the status text change is the earlier, recorded
    PHASE_A_COMPLETE correction."""
    assert _changed(COMMANDS) == {
        "reconcile",
        "_EXIT_TEXT",
        # M14B-4a-1 (QRRF1-R2 owner ruling): qualify abandons a never-admitted reservation;
        # pinned against bf3bf45 by
        # tests/test_m14b4a_qr_rv1.py::test_qr_rv1_changes_only_the_authorized_code
        "qualify",
        # M14B-4a-2 (DN-OD-3 owner ruling): run dispatches to the do-nothing block after Phase-A
        # completion; pinned against 5f03a9a by tests/test_m14b4a2_scope.py
        "run",
    }


def _function_source(text: str, name: str) -> str:
    tree = ast.parse(text)
    (fn,) = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name]
    return ast.get_source_segment(text, fn)


@pytest.mark.parametrize("name", ["replay", "_one_record_replay"])
def test_the_replay_command_and_the_one_record_check_are_unchanged(name) -> None:
    now = (REPO / "safeops/cli.py").read_text()
    assert _function_source(now, name) == _function_source(_baseline("safeops/cli.py"), name)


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


def test_closing_never_imports_replay_the_cli_a_runner_a_provider_or_a_cluster() -> None:
    names = _imports(CLOSING)
    for forbidden in (
        "safeops.experiment.replay",
        "safeops.cli",
        "safeops.experiment.runner",
        "safeops.models",
        "anthropic",
        "safeops.environment",
        "safeops.cluster",
        "subprocess",
        "socket",
        "safeops.experiment.campaign.execution.wiring",
        "safeops.experiment.campaign.execution.qualify",
        "safeops.experiment.campaign.freeze.open_campaign",
    ):
        assert not any(n == forbidden or n.startswith(forbidden + ".") for n in names), forbidden


def _defs(rel: str, names: tuple[str, ...]) -> list[ast.AST]:
    tree = _tree(rel)
    return [
        n for n in tree.body if isinstance(n, ast.FunctionDef | ast.ClassDef) and n.name in names
    ]


def test_close_adds_no_gate_no_phase_and_no_do_nothing_reference() -> None:
    """The close half decides nothing B1 does not: it names no role member, no do-nothing block,
    no phase, no milestone and no flag; it iterates B1's roles generically and appends one event."""
    close_half = _defs(CLOSING, ("close_fields", "CampaignClose", "close", "Closed"))
    assert len(close_half) == 4
    text = (REPO / CLOSING).read_text()
    for node in close_half:
        src = ast.get_source_segment(text, node)
        for word in (
            "PHASE_A", "DO_NOTHING", "do_nothing", "phase_a", "M14B-4", "B4", "do-nothing",
            "phase_a_complete", "next_position", "if role",
        ):  # fmt: skip
            assert word not in src, (node.name, word)
    kinds = {
        n.attr
        for n in ast.walk(_tree(CLOSING))
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Name)
        and n.value.id == "EventKind"
    }
    assert kinds == {"CAMPAIGN_CLOSED"}


def test_closing_writes_only_through_b1s_append_and_the_population_publisher() -> None:
    tree = _tree(CLOSING)
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    for forbidden in ("write_bytes", "write_text", "replace", "rename", "publish", "remove"):
        assert forbidden not in attrs, forbidden
    assert "open" not in names  # no ad-hoc file writes (or reads) by open()
    assert {"append", "link", "unlink"} <= attrs and "write_once" in names


def test_no_production_do_nothing_path_exists() -> None:
    """The do-nothing fixture is test-only (B1 event kinds through the test Log); production
    reserves only Phase-A positions (B3b-2a's pin) and closing reserves nothing at all."""
    for path in sorted((REPO / "safeops").rglob("*.py")):
        text = path.read_text()
        assert "resolve_do_nothing" not in text, path
    assert "ATTEMPT_RESERVED" not in (REPO / CLOSING).read_text()
    fakes = (REPO / "tests/m14b3b2b2_fakes.py").read_text()
    assert "THE B1-ONLY DO-NOTHING FIXTURE (tests only" in fakes
    assert "make_event(" not in fakes and "EventKind." not in fakes  # B1's own Log builders only


def test_the_cli_reaches_replay_only_through_the_existing_two_functions() -> None:
    tree = _tree("safeops/cli.py")
    users = sorted(
        {
            fn.name
            for fn in ast.walk(tree)
            if isinstance(fn, ast.FunctionDef)
            for n in ast.walk(fn)
            if isinstance(n, ast.ImportFrom) and n.module == "safeops.experiment.replay"
        }
    )
    assert users == ["_one_record_replay", "replay"]


def test_the_frozen_schedule_is_consumed_never_rebuilt_here() -> None:
    from safeops.experiment.campaign import schedule as sc

    assert sc.PRIMARY_DOMAIN == "safeops-m14-primary-order-v1"
    assert sc.schedule_sha256(sc.Role.PHASE_A) == (
        "ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc"
    )
    text = (REPO / CLOSING).read_text()
    for word in ("ranked_pairs", "rank_key", "phase_a_positions", "do_nothing_positions"):
        assert word not in text, word


def test_the_new_production_path_invalidates_c1_to_c4_as_campaign_core() -> None:
    (reason,) = V.classify(V.FileChange(CLOSING, None, "x = 1\n"))
    assert reason.families == frozenset(FAMILY_ORDER)
    assert reason.why == "shared surface: the M14 campaign evidence core"


@pytest.mark.parametrize("path", B3B2B2_TESTS)
def test_every_new_test_path_is_classified_on_purpose(path) -> None:
    (reason,) = V.classify(V.FileChange(path, None, "x = 1\n"))
    assert reason.families == frozenset()


def test_the_cli_change_since_7de0638_is_classified_honestly() -> None:
    old = _baseline("safeops/cli.py")
    new = (REPO / "safeops/cli.py").read_text()
    by_component = {
        r.component: r.families for r in V.classify(V.FileChange("safeops/cli.py", old, new))
    }
    assert by_component.pop("<module>") == frozenset(FAMILY_ORDER)  # the stubs import line
    assert set(by_component) <= {
        "campaign_close",
        "campaign_population",
        "_campaign_close_unavailable",
        "_campaign_population_unavailable",
    }, by_component
    assert all(f == frozenset() for f in by_component.values()), by_component


def test_the_f_rc1_change_invalidates_c1_to_c4_as_campaign_core() -> None:
    """The frozen classifier treats the reconciliation change as the shared campaign evidence
    core (every family), as it does every reconciliation.py change."""
    old = _baseline(RECONCILIATION)
    new = (REPO / RECONCILIATION).read_text()
    reasons = V.classify(V.FileChange(RECONCILIATION, old, new))
    assert reasons
    assert all(r.families == frozenset(FAMILY_ORDER) for r in reasons), reasons


def test_the_new_files_exist() -> None:
    for path in (CLOSING, *B3B2B2_TESTS):
        assert (REPO / path).is_file(), path
