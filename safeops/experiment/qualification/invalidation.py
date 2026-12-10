"""Qualification invalidation, mechanically (decision 0033 §20.3 and amendment §A1).

§20.3: a change confined to one family's surface invalidates only that family's qualifications;
a change to a shared surface invalidates every family; bad-deployment-config is requalified with
C1 whenever C1 is invalidated. §A1 applies it to a repair: the affected set is the diff against
the paths and components each family exercised, and code M11C never exercised doesn't invalidate
by itself.

The table below maps each repository path (and, for the files that hold several families'
surfaces, each top-level component) to the families that exercise it. Anything it doesn't
classify is shared: an unknown change can never preserve a qualification. This is §20.3's
invalidation table, not §21 (which governs what happens when a live seed fails).
"""

from __future__ import annotations

import ast
import fnmatch
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from safeops.experiment.qualification.protocol import C1, C2, C3, C4, FAMILIES, FAMILY_ORDER

ALL = frozenset(FAMILY_ORDER)
NONE: frozenset[str] = frozenset()
MODULE = "<module>"  # a change outside any named top-level component

# §20.3's shared surfaces, and §A1's additions: a change here invalidates every family.
SHARED_SURFACES: tuple[tuple[str, str], ...] = (
    ("safeops/experiment/schema.py", "the V4 schema, components or validators"),
    ("safeops/experiment/records.py", "the V4 writer and its components"),
    ("safeops/faults/injector.py", "fault verification"),
    ("safeops/faults/alerts.py", "alert generation"),
    ("safeops/faults/spec.py", "alert name and symptom handling"),
    ("safeops/environment/workload.py", "the workload generator"),
    ("config/workload.yaml", "the workload generator's configuration"),
    ("testbed/app/loadgen.py", "the workload generator"),
    ("safeops/faults/attribution.py", "the attribution framework"),
    ("safeops/environment/manager.py", "core reset or verify"),
    ("safeops/environment/node.py", "core verify (node residue)"),
    ("safeops/environment/desired.py", "the desired-state projection"),
    ("config/desired_state.yaml", "the desired-state projection"),
    ("safeops/environment/snapshot.py", "the snapshot projection"),
    ("manifests/system/experiment-controller.yaml", "the experiment-controller Role"),
    ("manifests/*", "the testbed manifests"),
    ("testbed/*", "the testbed application"),
    ("config/cluster.yaml", "the Chaos Mesh installation"),
    ("config/bootstrap_scope.yaml", "the Chaos Mesh installation"),
    ("safeops/bootstrap.py", "shared testbed or bootstrap behaviour"),
    ("safeops/kind_pause.py", "the Chaos Mesh installation (pause image)"),
    ("safeops/manifests.py", "shared testbed or bootstrap behaviour"),
    ("kind/*", "shared testbed or bootstrap behaviour"),
    ("Makefile", "shared testbed or bootstrap behaviour"),
    ("config/topology.yaml", "the topology every check reads"),
    ("safeops/topology.py", "the topology every check reads"),
    ("safeops/cluster.py", "the guarded cluster client"),
    ("safeops/experiment/qualification/*", "the qualification harness"),
    ("safeops/experiment/unit.py", "the experimental unit"),
    ("safeops/verify/*", "effectiveness and harm"),
    ("safeops/tools/*", "the reader surface the inspections read"),
    ("safeops/context.py", "the runtime context harm reads"),
    ("safeops/domain.py", "shared domain types"),
    ("safeops/enums.py", "shared domain types"),
    # The M14 campaign evidence core (decision 0047; M14B-1): schedules, manifest, state and
    # population. Shared methodology-critical infrastructure for every family's campaign units.
    ("safeops/experiment/campaign/*", "the M14 campaign evidence core"),
)

# §A1: code M11C never exercised. Changes here invalidate nothing by themselves.
NEVER_EXERCISED: tuple[tuple[str, str], ...] = (
    ("safeops/models/*", "the provider adapter"),
    ("safeops/agent/*", "the agent and provider loop"),
    ("safeops/analysis/*", "the provider ledger, cost and analysis"),
    ("safeops/features/*", "the Phase-A read path (features)"),
    ("safeops/gate/*", "the Phase-A read path (gate)"),
    ("safeops/experiment/runner.py", "the Phase-A runner"),
    ("safeops/experiment/replay.py", "Phase-A replay"),
    ("safeops/experiment/sequence.py", "Phase-A run sequence"),
    ("safeops/experiment/consistency.py", "Phase-A read-path check"),
    # The M11D smoke driver and its accounting (decision 0040, second owner amendment E): M11D
    # only; no M11C module imports it (a fresh-subprocess test pins the boundary).
    ("safeops/experiment/smoke/*", "the M11D smoke driver and its accounting"),
    ("config/pricing.yaml", "provider pricing"),
    ("config/gate_weights.yaml", "the Phase-A gate"),
    ("config/conflict_rules.yaml", "the Phase-A features"),
    ("config/evidence_requirements.yaml", "the Phase-A features"),
    ("docs/*", "documentation (an amendment's scope is the owner review's, 0033 §21)"),
    ("tests/*", "offline tests"),
    ("scripts/*", "repository tooling"),
    (".github/*", "CI configuration"),
    ("README.md", "documentation"),
    ("CLAUDE.md", "documentation"),
    (".gitignore", "repository hygiene"),
)

# Family surfaces (§20.3's table), by path.
FAMILY_SURFACES: tuple[tuple[str, frozenset[str], str], ...] = (
    *(
        (f"faults/{f}.yaml", frozenset({fam}), f"{f}'s spec")
        for fam, m in FAMILIES.items()
        for f in m
    ),
    ("safeops/environment/preflight.py", frozenset({C1}), "the §A3 bad-image preflight"),
    ("safeops/executor/*", frozenset({C1, C2, C4}), "the executor behind each remediation"),
    ("safeops/actions.py", frozenset({C1, C2, C4}), "the action contract"),
    ("safeops/policy.py", frozenset({C1, C2, C4}), "the action semantics"),
    ("config/action_semantics.yaml", frozenset({C1, C2, C4}), "the action semantics"),
    ("safeops/kube_patch.py", frozenset({C1, C2, C4}), "the executor's PATCH"),
)

# Files holding several families' surfaces: each top-level component's families. A component
# not named here (or a module-level change) is shared. ``default`` applies to unnamed
# components where the file as a whole isn't exercised.
_C34 = frozenset({C3, C4})
COMPONENT_SURFACES: dict[str, dict] = {
    "safeops/faults/backends.py": {
        "default": ALL,
        "components": {
            **dict.fromkeys(
                (
                    "DeploymentTemplate",
                    "_template_state",
                    "_injected_template",
                    "_set_fields",
                    "_require_desired_deployment",
                    "_container",
                    "loaded_image_refs",
                    "image_lock_problem",
                    "NEVER",
                ),
                frozenset({C1}),
            ),
            "desired_resource": frozenset({C1, C2}),
            **dict.fromkeys(("DeploymentReplicas", "ServiceSelector"), frozenset({C2})),
            **dict.fromkeys(("PodFailure", "pod_failure_chaos", "POD_CHAOS"), frozenset({C3})),
            **dict.fromkeys(
                (
                    "_ChaosBackend",
                    "_create_chaos",
                    "_delete_chaos",
                    "_selector",
                    "_compensate",
                    "CHAOS_API_VERSION",
                ),
                _C34,
            ),
            **dict.fromkeys(
                (
                    "PostgresNetworkDelay",
                    "PoolWithPostgresDelay",
                    "network_delay_chaos",
                    "NETWORK_CHAOS",
                    "PostgresReplicas",
                    "POSTGRES_ALLOWLIST",
                    "json_differences",
                    "only_replicas_changed",
                    "_with_replicas",
                    "restart_annotation_value",
                    "restart_deployment",
                    "next_restart_value",
                    "RESTART_TIMESTAMP_FORMAT",
                ),
                frozenset({C4}),
            ),
        },
    },
    "safeops/faults/mechanisms.py": {
        "default": ALL,
        "components": {
            **dict.fromkeys(
                ("Variant", "ImageVariant", "ProbeVariant", "MemoryVariant", "RECREATE_ACTIONS"),
                frozenset({C1}),
            ),
            **dict.fromkeys(
                ("ReplicasVariant", "SelectorVariant", "INVENTORY_REPLICAS_HEALTHY"),
                frozenset({C2}),
            ),
            "PodFailureVariant": frozenset({C3}),
            **dict.fromkeys(
                (
                    "PoolDelayVariant",
                    "NetworkDelayVariant",
                    "PostgresReplicasVariant",
                    "POSTGRES_REPLICAS_HEALTHY",
                    "DB_POOL_HEALTHY",
                ),
                frozenset({C4}),
            ),
        },
    },
    # Only the qualification commands are exercised; the rest of the CLI is Phase-A or
    # operator tooling M11C never runs.
    "safeops/cli.py": {
        "default": NONE,
        "components": {
            "qualify": ALL,
            "qualify_preflight": ALL,
            "qualify_review": ALL,
            "qualify_status": ALL,
            "_qualification": ALL,
        },
    },
}


@dataclass(frozen=True)
class FileChange:
    path: str
    old: str | None  # None: the file didn't exist on the old side
    new: str | None  # None: deleted


@dataclass(frozen=True)
class Reason:
    path: str
    component: str | None
    families: frozenset[str]
    why: str


@dataclass(frozen=True)
class Invalidation:
    families: frozenset[str]
    reasons: tuple[Reason, ...]

    @property
    def requalified_faults(self) -> tuple[str, ...]:
        """Every member of every invalidated family, in protocol order: bad-deployment-config
        is requalified with C1 whenever C1 is invalidated (§20.3)."""
        return tuple(f for fam in FAMILY_ORDER if fam in self.families for f in FAMILIES[fam])


def _match(path: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(path, pattern)


def _component_names(node) -> list[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [node.name]
    targets = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AnnAssign):
        targets = [node.target]
    names = []
    for t in targets:
        for n in ast.walk(t):
            if isinstance(n, ast.Name):
                names.append(n.id)
    return names or [MODULE]


def top_level_components(source: str | None) -> dict[str, str] | None:
    """Each top-level component's source, or None when the text can't be parsed."""
    if source is None:
        return {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    out: dict[str, str] = {}
    for node in tree.body:
        segment = ast.get_source_segment(source, node) or ast.dump(node)
        for name in _component_names(node):
            out[name] = out.get(name, "") + "\n" + segment
    return out


def changed_components(old: str | None, new: str | None) -> set[str] | None:
    """The top-level components whose source differs, or None if either side won't parse."""
    a, b = top_level_components(old), top_level_components(new)
    if a is None or b is None:
        return None
    return {n for n in set(a) | set(b) if a.get(n) != b.get(n)}


def classify(change: FileChange) -> list[Reason]:
    path = change.path
    if path in COMPONENT_SURFACES:
        table = COMPONENT_SURFACES[path]
        names = changed_components(change.old, change.new)
        if names is None:
            return [Reason(path, None, ALL, "unparseable: fail closed")]
        out = []
        for name in sorted(names):
            fams = table["components"].get(name)
            if fams is None:
                fams = ALL if name == MODULE else table["default"]
                why = "module-level change" if name == MODULE else "component default"
            else:
                why = "component surface"
            out.append(Reason(path, name, fams, why))
        return out
    for pattern, why in NEVER_EXERCISED:
        if _match(path, pattern):
            return [Reason(path, None, NONE, f"code M11C never exercised: {why} (§A1)")]
    for pattern, fams, why in FAMILY_SURFACES:
        if _match(path, pattern):
            return [Reason(path, None, fams, f"family surface: {why}")]
    for pattern, why in SHARED_SURFACES:
        if _match(path, pattern):
            return [Reason(path, None, ALL, f"shared surface: {why}")]
    return [Reason(path, None, ALL, "unclassified: fail closed to shared")]


def affected(changes: list[FileChange]) -> Invalidation:
    reasons = tuple(r for c in changes for r in classify(c))
    families = frozenset().union(*(r.families for r in reasons)) if reasons else NONE
    return Invalidation(families, reasons)


Runner = Callable[..., subprocess.CompletedProcess]


def git_changes(old: str, new: str, root, runner: Runner = subprocess.run) -> list[FileChange]:
    """The files that differ between two commits, with both sides' text (renames are a delete
    plus an add). Read-only git; no cluster."""

    def git(*args: str) -> subprocess.CompletedProcess:
        return runner(["git", *args], cwd=root, capture_output=True, text=True, check=False)

    listed = git("diff", "--name-only", "--no-renames", old, new)
    if listed.returncode != 0:
        raise RuntimeError(f"git diff {old}..{new} failed: {listed.stderr.strip()[:300]}")

    def show(commit: str, path: str) -> str | None:
        proc = git("show", f"{commit}:{path}")
        return proc.stdout if proc.returncode == 0 else None

    return [
        FileChange(path, show(old, path), show(new, path))
        for path in sorted(p for p in listed.stdout.splitlines() if p)
    ]
