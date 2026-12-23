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


def test_no_campaign_command_line_exists() -> None:
    from typer.main import get_command

    from safeops.cli import app

    assert "campaign" not in get_command(app).commands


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


def legacy_open_references(path: Path, text: str | None = None) -> list[str]:
    """Every way the module at `path` (its text, or `text`) imports or reaches
    freeze.open_campaign: a from-import of it (or `*`) from the freeze module, absolute or
    relative; or `<freeze module alias>.open_campaign`, as an attribute or through getattr, where
    the alias is any binding of the freeze module."""
    tree = ast.parse(path.read_text() if text is None else text, filename=str(path))
    aliases = {LEGACY_MODULE}
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name == LEGACY_MODULE:
                    aliases.add(a.asname or a.name)
        elif isinstance(n, ast.ImportFrom):
            module = _resolved(n, path)
            for a in n.names:
                if module == LEGACY_MODULE and a.name in (LEGACY_OPEN, "*"):
                    hits.append(f"{n.lineno}: from {module} import {a.name}")
                if f"{module}.{a.name}" == LEGACY_MODULE:
                    aliases.add(a.asname or a.name)
        elif isinstance(n, ast.Assign) and _dotted(n.value) in aliases:
            aliases |= {t.id for t in n.targets if isinstance(t, ast.Name)}
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr == LEGACY_OPEN and _dotted(n.value) in aliases:
            hits.append(f"{n.lineno}: {_dotted(n)}")
        elif (
            isinstance(n, ast.Call)
            and _dotted(n.func) == "getattr"
            and len(n.args) >= 2
            and _dotted(n.args[0]) in aliases
            and isinstance(n.args[1], ast.Constant)
            and n.args[1].value == LEGACY_OPEN
        ):
            hits.append(f"{n.lineno}: getattr(..., {LEGACY_OPEN!r})")
    return hits


def opening_event_builds(path: Path) -> list[int]:
    """Lines where `path` builds a `campaign_opened` event: make_event(EventKind.CAMPAIGN_OPENED
    | "campaign_opened", ...)."""
    out = []
    for n in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if not isinstance(n, ast.Call) or not n.args:
            continue
        name = _dotted(n.func) or ""
        first = n.args[0]
        if name.split(".")[-1] == "make_event" and (
            (isinstance(first, ast.Attribute) and first.attr == "CAMPAIGN_OPENED")
            or (isinstance(first, ast.Constant) and first.value == "campaign_opened")
        ):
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
