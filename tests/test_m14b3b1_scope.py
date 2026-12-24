"""M14B-3b-1 scope protections: every new path is classified on purpose by the frozen 0033 §20.3
classifier (no classifier change); the committed primary schedule is untouched; no Phase-A-only
close, no Phase-A loop, no replay wiring and no campaign CLI were introduced; and the Q6 parser
stays the narrow single-purpose proof it is (no second admission engine). Offline."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import schedule as sc
from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

REPO = Path(__file__).resolve().parent.parent
B3B1_PRODUCTION = (
    "safeops/experiment/campaign/opening.py",
    "safeops/experiment/campaign/rebuild.py",
    "safeops/experiment/campaign/refusal_detail.py",
    "safeops/experiment/campaign/execution/checkout.py",
    "safeops/experiment/campaign/execution/rebuild.py",
)
B3B1_MODIFIED = (
    "safeops/experiment/campaign/__init__.py",
    "safeops/experiment/campaign/durable.py",
    "safeops/experiment/campaign/qualification.py",
    "safeops/experiment/campaign/execution/__init__.py",
)
B3B1_TESTS = (
    "tests/m14b3b1_fakes.py",
    "tests/test_m14b3b1_durability.py",
    "tests/test_m14b3b1_integration.py",
    "tests/test_m14b3b1_open.py",
    "tests/test_m14b3b1_q6_authority.py",
    "tests/test_m14b3b1_rebuild.py",
    "tests/test_m14b3b1_scope.py",
)


def _imports(path: Path) -> set[str]:
    out = set()
    for n in ast.walk(ast.parse(path.read_text())):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
    return out


# --- classification ------------------------------------------------------------------------------


@pytest.mark.parametrize("path", B3B1_PRODUCTION + B3B1_MODIFIED)
@pytest.mark.parametrize(("old", "new"), [("x = 1\n", "x = 2\n"), (None, "x = 1\n")])
def test_every_b3b1_production_path_invalidates_c1_to_c4(path, old, new) -> None:
    (reason,) = V.classify(V.FileChange(path, old, new))
    assert reason.families == frozenset(FAMILY_ORDER)
    assert reason.why == "shared surface: the M14 campaign evidence core"


@pytest.mark.parametrize("path", (*B3B1_TESTS, "scripts/mutants.toml"))
def test_every_b3b1_test_and_tooling_path_is_classified_on_purpose(path) -> None:
    (reason,) = V.classify(V.FileChange(path, "x = 1\n", "x = 2\n"))
    assert reason.families == frozenset()
    assert reason.why.startswith("code M11C never exercised: ")


def test_the_new_files_exist_exactly() -> None:
    for path in B3B1_PRODUCTION + B3B1_TESTS:
        assert (REPO / path).is_file(), path


# --- the committed schedule and close semantics --------------------------------------------------


def test_the_committed_primary_schedule_is_unchanged() -> None:
    assert sc.PRIMARY_DOMAIN == "safeops-m14-primary-order-v1"
    assert sc.schedule_sha256(sc.Role.PHASE_A) == (
        "ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc"
    )


def test_no_phase_a_only_close_exists() -> None:
    assert [k.value for k in mf.EventKind] == [
        "campaign_opened",
        "attempt_reserved",
        "admission_accepted",
        "admission_refused",
        "reservation_abandoned",
        "attempt_started",
        "attempt_outcome",
        "attempt_accounted",
        "cluster_rebuilt",
        "campaign_stopped",
        "owner_review",
        "campaign_closed",
    ]
    assert {b.value for b in mf.CloseBasis} == {"normal_completion", "owner_termination"}
    for path in (REPO / "safeops").rglob("*.py"):
        text = path.read_text()
        assert "phase_a_closed" not in text and "PHASE_A_CLOSED" not in text, path


@pytest.mark.parametrize("path", B3B1_PRODUCTION)
def test_b3b1_never_closes_reserves_starts_or_replays(path) -> None:
    text = (REPO / path).read_text()
    for forbidden in (
        "CAMPAIGN_CLOSED",
        "ATTEMPT_RESERVED",
        "ATTEMPT_STARTED",
        "ATTEMPT_OUTCOME",
        "OWNER_REVIEW",
        "RunUnit",
    ):
        assert forbidden not in text, (path, forbidden)
    names = _imports(REPO / path)
    for forbidden in (
        "safeops.experiment.replay",
        "safeops.experiment.runner",
        "safeops.experiment.campaign.execution.qualify",
        "safeops.experiment.campaign.execution.wiring",
        "safeops.experiment.campaign.population",
        "safeops.cli",
        "anthropic",
        "safeops.models",
    ):
        assert not any(n == forbidden or n.startswith(forbidden + ".") for n in names), path


def test_the_campaign_command_line_is_the_a19_9_group_only() -> None:
    """B3b-1 shipped no command; M14B-3b-2b-1 adds exactly the A19.9 group (close and population
    fail closed until M14B-3b-2b-2)."""
    from typer.main import get_command

    from safeops.cli import app

    group = get_command(app).commands["campaign"]
    assert set(group.commands) == {
        "status", "qualify", "open", "run", "rebuild", "review", "reconcile", "close",
        "population",
    }  # fmt: skip


def test_the_q6_parser_serves_only_rebuild_authority() -> None:
    users = sorted(
        p.relative_to(REPO).as_posix()
        for p in (REPO / "safeops").rglob("*.py")
        if "safeops.experiment.campaign.refusal_detail" in _imports(p)
    )
    assert users == ["safeops/experiment/campaign/rebuild.py"]


def test_the_rebuild_core_never_runs_anything() -> None:
    for path in ("rebuild.py", "refusal_detail.py", "opening.py"):
        names = _imports(REPO / "safeops/experiment/campaign" / path)
        assert not {"subprocess", "socket"} & names
        assert not any(n.startswith(("safeops.environment", "safeops.cluster")) for n in names)


# --- Repair 1, NB-2: the legacy B2 opening primitive is never wired into production --------------
#
# Committed M14B-2 `freeze.open_campaign(manifest_path, campaign_dir, *, cluster_instance, at)`
# creates an anchored final-campaign manifest without qualification authority. It stays unchanged
# (committed B2; its own tests use it). Production must open a campaign only through
# M14B-3b-1's `opening.open_campaign`, which calls `require_qualification_success` first (A19.1).
# Recorded allowed production set at Repair 1: no production module imports or calls the legacy
# primitive (freeze.py only defines it); and exactly freeze.py (the frozen primitive itself) and
# opening.py build a `campaign_opened` event.

LEGACY_MODULE = "safeops.experiment.campaign.freeze"
LEGACY_OPEN = "open_campaign"
ALLOWED_LEGACY_OPEN_USERS: frozenset[str] = frozenset()
ALLOWED_OPENING_EVENT_BUILDERS = frozenset(
    {"safeops/experiment/campaign/freeze.py", "safeops/experiment/campaign/opening.py"}
)
PROBE = REPO / "safeops/experiment/campaign/execution/_nb2_probe.py"  # never written


def _module_of(path: Path) -> list[str]:
    parts = list(path.relative_to(REPO).with_suffix("").parts)
    return parts[:-1] if parts[-1] == "__init__" else parts


def _resolved(node: ast.ImportFrom, path: Path) -> str:
    if node.level == 0:
        return node.module or ""
    package = _module_of(path) if path.name == "__init__.py" else _module_of(path)[:-1]
    base = package[: len(package) - (node.level - 1)]
    return ".".join(base + ([node.module] if node.module else []))


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return None if inner is None else f"{inner}.{node.attr}"
    return None


LEGACY_TARGET = f"{LEGACY_MODULE}.{LEGACY_OPEN}"
DYNAMIC_IMPORTERS = frozenset({"importlib.import_module", "__import__", "importlib.__import__"})
EVENT_KIND = "safeops.experiment.campaign.manifest.EventKind"


def _module_name(path: Path) -> str:
    return ".".join(_module_of(path))


class _Resolver:
    """Qualified names for one module's expressions (M14B-3b-2a N-R3 hardening of the NB-2
    guard). Every local binding of a module, a module attribute or a dynamically imported module
    is followed: import / from-import (absolute or relative, any alias), plain, annotated, tuple
    and walrus assignment, `getattr(x, "name")`, `vars(x)["name"]` / `x.__dict__["name"]`,
    `importlib.import_module` / `__import__` with a literal name (relative with a literal
    package too), and package re-exports (`reexports`: qualified alias -> the qualified name it
    re-exports). A dynamic import whose module name is not a literal can't be resolved and is
    reported by the caller."""

    def __init__(self, tree: ast.AST, path: Path, reexports: dict[str, str]) -> None:
        self.path = path
        self.reexports = reexports
        self.bindings: dict[str, str] = {}
        self.unresolved_dynamic: list[int] = []
        for _ in range(20):  # a fixpoint: bindings may be used before (BFS) they are defined
            before = dict(self.bindings)
            for n in ast.walk(tree):
                self._bind(n)
            if self.bindings == before:
                break

    def canon(self, name: str | None) -> str | None:
        if name is None:
            return None
        for _ in range(20):
            for key, value in self.reexports.items():
                if name == key or name.startswith(key + "."):
                    name = value + name[len(key) :]
                    break
            else:
                return name
        return name

    def _relative(self, name: str, package: str | None) -> str | None:
        if not name.startswith("."):
            return name
        if package is None:
            return None
        level = len(name) - len(name.lstrip("."))
        parts = package.split(".")
        base = parts[: len(parts) - (level - 1)]
        rest = name.lstrip(".")
        return ".".join(base + ([rest] if rest else []))

    def _dynamic(self, call: ast.Call) -> str | None:
        """The module a dynamic import call names, or None if `call` is not one."""
        if self.resolve(call.func) not in DYNAMIC_IMPORTERS:
            return None
        args = list(call.args)
        package = None
        for kw in call.keywords:
            if kw.arg == "package" and isinstance(kw.value, ast.Constant):
                package = kw.value.value
            if kw.arg == "name" and not args:
                args.insert(0, kw.value)
        if len(args) >= 2 and isinstance(args[1], ast.Constant) and type(args[1].value) is str:
            package = args[1].value
        if args and isinstance(args[0], ast.Constant) and type(args[0].value) is str:
            resolved = self._relative(args[0].value, package)
            if resolved is not None:
                if self.resolve(call.func) != "importlib.import_module":
                    # __import__ returns the top-level package unless a fromlist is given
                    fromlist = len(args) >= 4 or any(k.arg == "fromlist" for k in call.keywords)
                    return resolved if fromlist else resolved.split(".")[0]
                return resolved
        self.unresolved_dynamic.append(call.lineno)
        return "<dynamic>"

    def resolve(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self.canon(self.bindings.get(node.id, node.id))
        if isinstance(node, ast.Attribute):
            inner = self.resolve(node.value)
            return None if inner is None else self.canon(f"{inner}.{node.attr}")
        if isinstance(node, ast.Call):
            dynamic = self._dynamic(node)
            if dynamic is not None:
                return self.canon(dynamic)
            if (
                self.resolve(node.func) == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and type(node.args[1].value) is str
            ):
                inner = self.resolve(node.args[0])
                return None if inner is None else self.canon(f"{inner}.{node.args[1].value}")
            return None
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            key = node.slice.value
            value = node.value
            if type(key) is not str:
                return None
            if isinstance(value, ast.Attribute) and value.attr == "__dict__":
                inner = self.resolve(value.value)
            elif (
                isinstance(value, ast.Call)
                and self.resolve(value.func) == "vars"
                and len(value.args) == 1
            ):
                inner = self.resolve(value.args[0])
            else:
                return None
            return None if inner is None else self.canon(f"{inner}.{key}")
        if isinstance(node, ast.NamedExpr):
            return self.resolve(node.value)
        return None

    def _target(self, target: ast.AST, value: ast.AST | None) -> None:
        if value is None:
            return
        if isinstance(target, ast.Name):
            resolved = self.resolve(value)
            if resolved is not None and resolved != target.id:
                self.bindings[target.id] = resolved
        elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
            for t, v in zip(target.elts, value.elts, strict=False):
                self._target(t, v)

    def _bind(self, n: ast.AST) -> None:
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.asname:
                    self.bindings[a.asname] = self.canon(a.name)
        elif isinstance(n, ast.ImportFrom):
            module = self.canon(_resolved(n, self.path))
            for a in n.names:
                if a.name != "*":
                    self.bindings[a.asname or a.name] = self.canon(f"{module}.{a.name}")
        elif isinstance(n, ast.Assign):
            for t in n.targets:
                self._target(t, n.value)
        elif isinstance(n, ast.AnnAssign):
            self._target(n.target, n.value)
        elif isinstance(n, ast.NamedExpr):
            self._target(n.target, n.value)


def legacy_open_references(
    path: Path, text: str | None = None, *, reexports: dict[str, str] | None = None
) -> list[str]:
    """Every way the module at `path` (its text, or `text`) imports or reaches
    freeze.open_campaign (NB-2; hardened for M14B-3b-2a's N-R3): any expression or import that
    resolves to it through any binding (see _Resolver), including a star import of the freeze
    module or of a module re-exporting it, a dynamic import of the freeze module by a literal
    name, and any dynamic import whose module name is not a literal (unverifiable, so refused)."""
    tree = ast.parse(path.read_text() if text is None else text, filename=str(path))
    r = _Resolver(tree, path, production_reexports() if reexports is None else reexports)
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            module = r.canon(_resolved(n, path))
            for a in n.names:
                if a.name == "*" and module is not None:
                    star = {k for k, v in r.reexports.items() if v == LEGACY_TARGET}
                    if module == LEGACY_MODULE or any(k.rsplit(".", 1)[0] == module for k in star):
                        hits.append(f"{n.lineno}: from {module} import *")
                elif r.canon(f"{module}.{a.name}") == LEGACY_TARGET:
                    hits.append(f"{n.lineno}: from {module} import {a.name}")
        elif isinstance(n, (ast.Attribute, ast.Call, ast.Subscript)):
            if r.resolve(n) == LEGACY_TARGET:
                hits.append(f"{n.lineno}: {ast.unparse(n)[:80]}")
    hits += [
        f"{line}: dynamic import of a non-literal module name" for line in r.unresolved_dynamic
    ]
    return sorted(set(hits))


_REEXPORTS: dict[str, str] | None = None


def production_reexports() -> dict[str, str]:
    """Every module-level name a production module binds to the legacy primitive or to the
    freeze module (a package re-export), as {qualified alias: qualified target}, to a fixpoint."""
    global _REEXPORTS
    if _REEXPORTS is not None:
        return _REEXPORTS
    trees = {p: ast.parse(p.read_text(), filename=str(p)) for p in _production()}
    found: dict[str, str] = {}
    for _ in range(10):
        before = dict(found)
        for p, tree in trees.items():
            r = _Resolver(tree, p, found)
            module = _module_name(p)
            for name, target in r.bindings.items():
                # Any binding counts (a function-local one too: over-approximating can only
                # add detections, never hide one).
                if target in (LEGACY_TARGET, LEGACY_MODULE) and f"{module}.{name}" != target:
                    found[f"{module}.{name}"] = target
        if found == before:
            break
    _REEXPORTS = found
    return found


def opening_event_builds(path: Path, text: str | None = None) -> list[int]:
    """Lines where `path` (or `text`) builds a `campaign_opened` event: make_event whose kind
    (first positional argument or the `kind` keyword; N-R3) is EventKind.CAMPAIGN_OPENED through
    any binding, EventKind("campaign_opened"), or the literal "campaign_opened"."""
    tree = ast.parse(path.read_text() if text is None else text, filename=str(path))
    r = _Resolver(tree, path, {})

    def opened(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return node.value == "campaign_opened"
        if isinstance(node, ast.Call) and node.args:
            return (r.resolve(node.func) or "").split(".")[-1] == "EventKind" and opened(
                node.args[0]
            )
        resolved = r.resolve(node) or ""
        return resolved.split(".")[-1] == "CAMPAIGN_OPENED" or (
            isinstance(node, ast.Attribute) and node.attr == "CAMPAIGN_OPENED"
        )

    out = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        if (r.resolve(n.func) or _dotted(n.func) or "").split(".")[-1] != "make_event":
            continue
        kinds = list(n.args[:1]) + [kw.value for kw in n.keywords if kw.arg == "kind"]
        if any(opened(k) for k in kinds):
            out.append(n.lineno)
    return out


def _production() -> list[Path]:
    return sorted((REPO / "safeops").rglob("*.py"))


def test_nb2_no_production_module_wires_the_legacy_opening_primitive() -> None:
    users = {
        p.relative_to(REPO).as_posix(): legacy_open_references(p)
        for p in _production()
        if p.relative_to(REPO).as_posix() != "safeops/experiment/campaign/freeze.py"
    }
    found = {path: hits for path, hits in users.items() if hits}
    assert set(found) == ALLOWED_LEGACY_OPEN_USERS, found


def test_nb2_only_the_frozen_primitive_and_the_b3b1_opening_build_campaign_opened() -> None:
    builders = {p.relative_to(REPO).as_posix() for p in _production() if opening_event_builds(p)}
    assert builders == ALLOWED_OPENING_EVENT_BUILDERS


def test_nb2_the_b3b1_opening_requires_qualification_success_before_it_appends() -> None:
    tree = ast.parse((REPO / "safeops/experiment/campaign/opening.py").read_text())
    (fn,) = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "open_campaign"]
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
    gate = [n.lineno for n in calls if _dotted(n.func) == "require_qualification_success"]
    writes = [n.lineno for n in calls if _dotted(n.func) in ("append", "make_event")]
    assert len(gate) == 1 and writes and gate[0] < min(writes)


@pytest.mark.parametrize(
    "source",
    [
        "from safeops.experiment.campaign.freeze import open_campaign\n",
        "from safeops.experiment.campaign.freeze import open_campaign as legacy\n",
        "from safeops.experiment.campaign.freeze import *\n",
        "from safeops.experiment.campaign import freeze\nfreeze.open_campaign(1, 2)\n",
        "from safeops.experiment.campaign import freeze as fz\nx = fz.open_campaign\n",
        "import safeops.experiment.campaign.freeze as fz\nfz.open_campaign(1, 2)\n",
        "import safeops.experiment.campaign.freeze\n"
        "safeops.experiment.campaign.freeze.open_campaign(1, 2)\n",
        "from safeops.experiment.campaign import freeze\nf = freeze\nf.open_campaign()\n",
        "from safeops.experiment.campaign import freeze\ngetattr(freeze, 'open_campaign')()\n",
        "from ..freeze import open_campaign\n",
        "from .. import freeze\nfreeze.open_campaign()\n",
    ],
)
def test_nb2_the_detector_sees_every_wiring_form(source) -> None:
    """The guard's own red cases: a would-be B3b-2 module under safeops/experiment/campaign/
    execution/ (the path decides how a relative import resolves) wiring the legacy primitive in
    each form is detected."""
    assert legacy_open_references(PROBE, source), source


def test_nb2_the_detector_ignores_the_b3b1_opening_and_lookalikes() -> None:
    for source in (
        "from safeops.experiment.campaign.opening import open_campaign\nopen_campaign()\n",
        "from safeops.experiment.campaign import opening\nopening.open_campaign()\n",
        "from safeops.experiment.campaign.freeze import opening_fields\n",
        "from safeops.experiment.campaign import freeze\nfreeze.opening_fields(1)\n",
    ):
        assert legacy_open_references(PROBE, source) == [], source
