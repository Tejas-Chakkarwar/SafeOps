"""M11B-4b: qualification invalidation, mechanically (decision 0033 §20.3 and amendment §A1).

§20.3 is the invalidation table (§21 governs a live failure, not this). Every family surface
and every shared surface is pinned, the BDC/C1 rule, §A1's "code M11C never exercised"
exception, component granularity where one file holds several families' surfaces, and the
fail-closed default for anything the table doesn't name.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.invalidation import (
    ALL,
    NONE,
    FileChange,
    affected,
    changed_components,
    classify,
)
from safeops.experiment.qualification.protocol import C1, C2, C3, C4, FAMILIES

ROOT = Path(__file__).resolve().parent.parent


def fams(path: str, old: str | None = "a = 1\n", new: str | None = "a = 2\n") -> frozenset:
    return affected([FileChange(path, old, new)]).families


# --- §20.3's shared list: every row invalidates every family --------------------------------------

SHARED_ROWS = {
    "the V4 schema or writer": ["safeops/experiment/schema.py", "safeops/experiment/records.py"],
    "the verification or alert code": [
        "safeops/faults/injector.py",
        "safeops/faults/alerts.py",
        "safeops/faults/spec.py",
    ],
    "the workload generator or its configuration": [
        "safeops/environment/workload.py",
        "config/workload.yaml",
        "testbed/app/loadgen.py",
    ],
    "the attribution framework": ["safeops/faults/attribution.py"],
    "core reset or verify": ["safeops/environment/manager.py", "safeops/environment/node.py"],
    "the snapshot projection": ["safeops/environment/snapshot.py"],
    "the desired-state projection (§A1)": [
        "safeops/environment/desired.py",
        "config/desired_state.yaml",
    ],
    "the experiment-controller Role": ["manifests/system/experiment-controller.yaml"],
    "the testbed manifests or application": [
        "manifests/testbed/services.yaml",
        "manifests/testbed/postgres.yaml",
        "testbed/app/service.py",
    ],
    "the Chaos Mesh installation": [
        "manifests/helm/chaos-mesh-values.yaml",
        "config/cluster.yaml",
        "config/bootstrap_scope.yaml",
        "safeops/kind_pause.py",
    ],
    "shared testbed or bootstrap behaviour (§A1)": [
        "safeops/bootstrap.py",
        "safeops/manifests.py",
        "kind/cluster.yaml",
        "Makefile",
    ],
}


@pytest.mark.parametrize(
    "row,path", [(row, p) for row, paths in SHARED_ROWS.items() for p in paths]
)
def test_every_shared_surface_invalidates_every_family(row, path):
    assert fams(path) == ALL, row


def test_the_shared_list_names_each_section_20_3_entry():
    named = " ".join(why for _, why in V.SHARED_SURFACES)
    for entry in (
        "V4 schema",
        "writer",
        "fault verification",
        "alert",
        "workload generator",
        "attribution",
        "reset or verify",
        "snapshot projection",
        "experiment-controller Role",
        "testbed manifests",
        "testbed application",
        "Chaos Mesh installation",
        "desired-state projection",
        "bootstrap",
    ):
        assert entry in named, entry


# --- family surfaces ------------------------------------------------------------------------------


@pytest.mark.parametrize("family,fault", [(f, x) for f, m in FAMILIES.items() for x in m])
def test_a_fault_spec_change_invalidates_its_own_family_only(family, fault):
    assert fams(f"faults/{fault}.yaml") == {family}


def test_the_a3_preflight_is_c1_s():
    assert fams("safeops/environment/preflight.py") == {C1}


@pytest.mark.parametrize(
    "path",
    [
        "safeops/executor/executor.py",
        "safeops/actions.py",
        "safeops/policy.py",
        "config/action_semantics.yaml",
        "safeops/kube_patch.py",
    ],
)
def test_the_executor_invalidates_the_three_families_with_a_remediation(path):
    assert fams(path) == {C1, C2, C4}  # C3's pod-failure takes the no_action path


BACKENDS = "safeops/faults/backends.py"


def _backends_with(name: str, body: str = "    pass\n") -> tuple[str, str]:
    old = (ROOT / BACKENDS).read_text()
    marker = f"\nclass {name}" if f"\nclass {name}" in old else f"\ndef {name}"
    i = old.index(marker)
    j = old.index("\n", old.index(":\n", i) + 1)  # after the def line, add a statement
    return old, old[: j + 1] + "    _ = 0\n" + old[j + 1 :]


@pytest.mark.parametrize(
    "component,family",
    [
        ("DeploymentTemplate", {C1}),
        ("image_lock_problem", {C1}),
        ("DeploymentReplicas", {C2}),
        ("ServiceSelector", {C2}),
        ("PodFailure", {C3}),
        ("pod_failure_chaos", {C3}),
        ("PostgresNetworkDelay", {C4}),
        ("PoolWithPostgresDelay", {C4}),
        ("PostgresReplicas", {C4}),
        ("network_delay_chaos", {C4}),
        ("_create_chaos", {C3, C4}),
        ("desired_resource", {C1, C2}),
    ],
)
def test_a_backend_component_change_invalidates_its_families_only(component, family):
    old, new = _backends_with(component)
    assert changed_components(old, new) == {component}
    assert fams(BACKENDS, old, new) == family


def test_a_shared_backend_helper_invalidates_every_family():
    old, new = _backends_with("check_contract")
    assert fams(BACKENDS, old, new) == ALL


def test_a_module_level_change_is_shared():
    old = (ROOT / BACKENDS).read_text()
    assert fams(BACKENDS, old, "import os\n" + old) == ALL


def test_an_unparseable_file_fails_closed():
    assert fams(BACKENDS, "x = 1\n", "def (:\n") == ALL


def test_mechanism_variants_are_family_scoped():
    old = (ROOT / "safeops/faults/mechanisms.py").read_text()
    new = old.replace("class PodFailureVariant:", "class PodFailureVariant:\n    _ = 0", 1)
    assert fams("safeops/faults/mechanisms.py", old, new) == {C3}
    assert fams("safeops/faults/mechanisms.py", old, old + "\nMECHANISMS = {}\n") == ALL


def test_a_comment_only_change_invalidates_nothing():
    old = (ROOT / BACKENDS).read_text()
    assert fams(BACKENDS, old, old + "\n# a comment\n") == NONE


# --- §A1: code M11C never exercised ---------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "safeops/models/adapter.py",
        "safeops/agent/loop.py",
        "safeops/analysis/cost.py",
        "safeops/features/extractor.py",
        "safeops/gate/shadow.py",
        "safeops/experiment/runner.py",
        "safeops/experiment/sequence.py",
        "config/pricing.yaml",
        "docs/decisions/0033-milestone-11-fault-catalog-and-qualification-protocol.md",
        "tests/test_m11b4b_qualification.py",
        "scripts/mutants.toml",
        "CLAUDE.md",
    ],
)
def test_code_m11c_never_exercised_invalidates_nothing(path):
    assert fams(path) == NONE
    (reason,) = classify(FileChange(path, "a", "b"))
    assert "never exercised" in reason.why


def test_the_qualification_cli_is_exercised_but_the_rest_of_the_cli_isn_t():
    old = (ROOT / "safeops/cli.py").read_text()
    phase_a = old.replace("def replay() -> None:\n", "def replay() -> None:\n    _ = 0\n", 1)
    assert phase_a != old and fams("safeops/cli.py", old, phase_a) == NONE
    qualify = old.replace(
        "def qualify_status() -> None:\n", "def qualify_status() -> None:\n    _ = 0\n", 1
    )
    assert qualify != old and fams("safeops/cli.py", old, qualify) == ALL


def test_an_unclassified_path_fails_closed_to_shared():
    assert fams("safeops/something_new.py") == ALL


# --- the BDC/C1 rule and the affected set ---------------------------------------------------------


def test_bad_deployment_config_is_requalified_whenever_c1_is_invalidated():
    inv = affected([FileChange("faults/bad-image-tag.yaml", "a", "b")])
    assert inv.families == {C1}
    assert inv.requalified_faults[0] == "bad-deployment-config"
    assert set(inv.requalified_faults) == set(FAMILIES[C1])


def test_the_affected_set_is_the_union_with_every_reason_recorded():
    inv = affected(
        [
            FileChange("faults/pod-failure.yaml", "a", "b"),
            FileChange("faults/replica-count-zero.yaml", "a", "b"),
            FileChange("docs/x.md", "a", "b"),
        ]
    )
    assert inv.families == {C2, C3}
    assert [r.path for r in inv.reasons] == [
        "faults/pod-failure.yaml",
        "faults/replica-count-zero.yaml",
        "docs/x.md",
    ]


def test_no_change_invalidates_nothing_and_a_new_sha_alone_isn_t_a_change():
    assert affected([]).families == NONE


def test_git_changes_reads_both_sides_of_each_path():
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        if argv[1] == "diff":
            return subprocess.CompletedProcess(argv, 0, "faults/pod-failure.yaml\nnew.py\n", "")
        if argv[2] == "old:new.py":
            return subprocess.CompletedProcess(argv, 128, "", "missing")
        return subprocess.CompletedProcess(argv, 0, f"text of {argv[2]}", "")

    changes = V.git_changes("old", "new", ROOT, runner)
    assert changes == [
        FileChange(
            "faults/pod-failure.yaml",
            "text of old:faults/pod-failure.yaml",
            "text of new:faults/pod-failure.yaml",
        ),
        FileChange("new.py", None, "text of new:new.py"),
    ]
    assert calls[0] == ["git", "diff", "--name-only", "--no-renames", "old", "new"]


def test_a_failing_diff_never_reads_as_no_change():
    def runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", "bad revision")

    with pytest.raises(RuntimeError, match="git diff"):
        V.git_changes("old", "new", ROOT, runner)


def test_every_tracked_safeops_module_is_classified_on_purpose():
    """No production module falls through to the fail-closed default by accident."""
    out = subprocess.run(
        ["git", "ls-files", "safeops"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    tables = (
        [p for p, _ in V.SHARED_SURFACES]
        + [p for p, _ in V.NEVER_EXERCISED]
        + [p for p, _, _ in V.FAMILY_SURFACES]
        + list(V.COMPONENT_SURFACES)
    )
    import fnmatch

    unnamed = [
        p for p in out if p.endswith(".py") and not any(fnmatch.fnmatchcase(p, t) for t in tables)
    ]
    # Deliberately shared by default (fail closed), each a neutral module every family uses.
    assert set(unnamed) <= {
        "safeops/__init__.py",
        "safeops/bounded.py",
        "safeops/jsonutil.py",
        "safeops/stubs.py",
        "safeops/kind_identity.py",
        "safeops/environment/__init__.py",
        "safeops/environment/clock.py",
        "safeops/experiment/__init__.py",
        "safeops/faults/__init__.py",
        # The M11D smoke (decision 0040 §6.2): code M11C never exercises, left to B-4b's
        # fail-closed default (shared) until the owner decides whether to add a never-exercised
        # row. A smoke-only repair therefore invalidates C1-C4: over-invalidation, never under.
        "safeops/experiment/smoke/__init__.py",
        "safeops/experiment/smoke/accounting.py",
        "safeops/experiment/smoke/coordinator.py",
        "safeops/experiment/smoke/evidence.py",
        "safeops/experiment/smoke/journal.py",
        "safeops/experiment/smoke/protocol.py",
    }, sorted(unnamed)
