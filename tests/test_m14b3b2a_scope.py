"""M14B-3b-2a scope protection: the N-R3 hardening of the NB-2 guard (no production module may
reach the legacy B2 `freeze.open_campaign`, and only freeze.py and opening.py build a
`campaign_opened` event), the B3b-2a lock-order structure, and the B3b-2a boundaries (no command
line, no replay import in the campaign core, runner.py and replay.py untouched, no new manifest
event kind).

Offline and static: AST reads of the repository's own sources only."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import m14b4b_pin
import pytest
from test_m14b3b1_scope import (
    LEGACY_TARGET,
    PROBE,
    _production,
    legacy_open_references,
    opening_event_builds,
    production_reexports,
)

REPO = Path(__file__).resolve().parent.parent
BASELINE = "d2cc33753776b5ca2f2500dfbc105554e80379b9"
# M14B-4a-2 committed decision 0048 (DN-OD-2) after this baseline: the one docs change admitted,
# by exact path (owner instruction, PERF-N1 follow-up; it does not amend Decision 0047).
DECISION_0048 = "docs/decisions/0048-m14b4a2-do-nothing-record-and-execution.md"
# Decision 0050 (the M14B owner-ruling compilation; it does not amend Decision 0047), by exact path.
DECISION_0050 = "docs/decisions/0050-m14b-owner-rulings.md"
F = "safeops.experiment.campaign.freeze"
REEXPORT = {"safeops.experiment.campaign.open_campaign": LEGACY_TARGET}

# --- N-R3: every evasion form the focused review demonstrated, and the prompt's probe list -------

LEGACY_FORMS = {
    # the accidental wiring forms (already detected by B3b-1; kept as regressions)
    "direct-from-import": f"from {F} import open_campaign\nopen_campaign()\n",
    "imported-alias": f"from {F} import open_campaign as legacy\nlegacy()\n",
    "star-import": f"from {F} import *\n",
    "module-import-attribute": f"import {F}\n{F}.open_campaign()\n",
    "module-alias-attribute": f"import {F} as fz\nfz.open_campaign()\n",
    "from-package-import-module": "from safeops.experiment.campaign import freeze\n"
    "freeze.open_campaign()\n",
    "aliased-callable": "from safeops.experiment.campaign import freeze\n"
    "oc = freeze.open_campaign\noc()\n",
    "plain-assignment-alias": "from safeops.experiment.campaign import freeze\n"
    "f = freeze\nf.open_campaign()\n",
    "getattr-string": "from safeops.experiment.campaign import freeze\n"
    "getattr(freeze, 'open_campaign')()\n",
    "relative-two-dots": "from ..freeze import open_campaign\n",
    "relative-module": "from .. import freeze\nfreeze.open_campaign()\n",
    # N-R3's three exact forms
    "nr3-importlib-literal": f"import importlib\nimportlib.import_module('{F}').open_campaign()\n",
    "nr3-annotated-alias": "from safeops.experiment.campaign import freeze\n"
    "f: object = freeze\nf.open_campaign()\n",
    # further binding and dynamic forms closed in 2a
    "importlib-alias-binding": f"import importlib as il\nm = il.import_module('{F}')\n"
    "m.open_campaign()\n",
    "import-module-relative-literal": "from importlib import import_module\n"
    "import_module('.freeze', 'safeops.experiment.campaign').open_campaign()\n",
    "import-module-package-keyword": "from importlib import import_module\n"
    "import_module('.freeze', package='safeops.experiment.campaign').open_campaign\n",
    "dunder-import-top-package": f"__import__('{F}').experiment.campaign.freeze.open_campaign()\n",
    "dunder-import-fromlist": f"__import__('{F}', fromlist=['x']).open_campaign()\n",
    "dynamic-computed-name": "import importlib\n"
    "importlib.import_module('safeops.experiment.campaign.' + 'freeze')\n",
    "walrus-alias": "from safeops.experiment.campaign import freeze\n"
    "(f := freeze).open_campaign()\n",
    "tuple-alias": "from safeops.experiment.campaign import freeze\n"
    "f, g = freeze, 1\nf.open_campaign()\n",
    "vars-subscript": "from safeops.experiment.campaign import freeze\n"
    "vars(freeze)['open_campaign']()\n",
    "dict-subscript": "from safeops.experiment.campaign import freeze\n"
    "freeze.__dict__['open_campaign']()\n",
    "package-alias-chain": "import safeops.experiment.campaign as c\nc.freeze.open_campaign()\n",
    "annotated-alias-in-function": "def g():\n    from safeops.experiment.campaign import freeze\n"
    "    f: object = freeze\n    return f.open_campaign()\n",
}

REEXPORT_FORMS = {
    "package-reexport-from-import": "from safeops.experiment.campaign import open_campaign\n",
    "package-reexport-attribute": "import safeops.experiment.campaign as c\nc.open_campaign()\n",
    "package-reexport-star": "from safeops.experiment.campaign import *\n",
}


@pytest.mark.parametrize("name", sorted(LEGACY_FORMS))
def test_nr3_the_detector_sees_every_legacy_wiring_form(name) -> None:
    assert legacy_open_references(PROBE, LEGACY_FORMS[name], reexports={}), name


@pytest.mark.parametrize("name", sorted(REEXPORT_FORMS))
def test_nr3_the_detector_sees_a_package_reexport(name) -> None:
    """A package re-exporting the legacy primitive (the re-exporter itself is a legacy user)."""
    assert legacy_open_references(PROBE, REEXPORT_FORMS[name], reexports=REEXPORT), name
    assert legacy_open_references(PROBE, REEXPORT_FORMS[name], reexports={}) == [], name


def test_nr3_a_reexporting_module_is_itself_found_and_followed(tmp_path) -> None:
    """production_reexports' rule, on a fabricated package: the re-exporter is a hit, and its
    re-export key resolves an importer to the legacy primitive."""
    text = f"from {F} import open_campaign  # re-export\n"
    probe = PROBE.parent.parent / "__init__.py"
    assert legacy_open_references(probe, text, reexports={})


LOOKALIKES = (
    "from safeops.experiment.campaign.opening import open_campaign\nopen_campaign()\n",
    "from safeops.experiment.campaign import opening\nopening.open_campaign()\n",
    "from safeops.experiment.campaign.freeze import opening_fields\n",
    "from safeops.experiment.campaign import freeze\nfreeze.opening_fields(1)\n",
    "import importlib\n"
    "importlib.import_module('safeops.experiment.campaign.opening').open_campaign\n",
    "from safeops.experiment.campaign import freeze\nf: object = freeze\nf.read_freeze(1)\n",
    "open_campaign = 1\nopen_campaign\n",
    "from .freeze import open_campaign\n",  # resolves to campaign.execution.freeze: not legacy
)


def test_nr3_the_detector_ignores_the_b3b1_opening_and_lookalikes() -> None:
    for source in LOOKALIKES:
        assert legacy_open_references(PROBE, source, reexports={}) == [], source


OPENING_BUILDS = {
    "positional": "from safeops.experiment.campaign.manifest import EventKind, make_event\n"
    "make_event(EventKind.CAMPAIGN_OPENED, 0, 'x')\n",
    "nr3-keyword-kind": "from safeops.experiment.campaign.manifest import EventKind, make_event\n"
    "make_event(kind=EventKind.CAMPAIGN_OPENED, seq=0, at='x')\n",
    "keyword-literal": "from safeops.experiment.campaign.manifest import make_event\n"
    "make_event(kind='campaign_opened', seq=0, at='x')\n",
    "constructor": "from safeops.experiment.campaign.manifest import EventKind, make_event\n"
    "make_event(EventKind('campaign_opened'), 0, 'x')\n",
    "aliased-constant": "from safeops.experiment.campaign.manifest import EventKind, make_event\n"
    "K = EventKind.CAMPAIGN_OPENED\nmake_event(K, 0, 'x')\n",
    "aliased-builder": "from safeops.experiment.campaign.manifest import make_event as mk\n"
    "from safeops.experiment.campaign.manifest import EventKind as EK\n"
    "mk(kind=EK.CAMPAIGN_OPENED, seq=0, at='x')\n",
    "module-attribute": "from safeops.experiment.campaign import manifest as m\n"
    "m.make_event(m.EventKind.CAMPAIGN_OPENED, 0, 'x')\n",
}


@pytest.mark.parametrize("name", sorted(OPENING_BUILDS))
def test_nr3_every_campaign_opened_build_form_is_seen(name) -> None:
    assert opening_event_builds(PROBE, OPENING_BUILDS[name]), name


def test_nr3_other_event_builds_are_not_campaign_opened() -> None:
    for source in (
        "from safeops.experiment.campaign.manifest import EventKind, make_event\n"
        "make_event(EventKind.ATTEMPT_RESERVED, 1, 'x')\n",
        "from safeops.experiment.campaign.manifest import make_event\n"
        "make_event(kind='attempt_started', seq=1, at='x')\n",
    ):
        assert opening_event_builds(PROBE, source) == [], source


def test_nr3_production_holds_no_reexport_and_no_dynamic_import() -> None:
    assert production_reexports() == {}
    for path in _production():
        tree = ast.parse(path.read_text(), filename=str(path))
        names = {
            n.id if isinstance(n, ast.Name) else n.attr
            for n in ast.walk(tree)
            if isinstance(n, (ast.Name, ast.Attribute))
        }
        assert not names & {"import_module", "__import__"}, path


def test_nr3_no_production_module_reaches_the_legacy_primitive() -> None:
    found = {
        p.relative_to(REPO).as_posix(): legacy_open_references(p)
        for p in _production()
        if p.relative_to(REPO).as_posix() != "safeops/experiment/campaign/freeze.py"
    }
    assert {k: v for k, v in found.items() if v} == {}


def test_nr3_only_freeze_and_opening_build_campaign_opened() -> None:
    builders = {p.relative_to(REPO).as_posix() for p in _production() if opening_event_builds(p)}
    assert builders == {
        "safeops/experiment/campaign/freeze.py",
        "safeops/experiment/campaign/opening.py",
    }


# --- B3b-2a boundaries ---------------------------------------------------------------------------


def _git_diff_names(*paths: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", BASELINE, "--", *paths],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:  # no baseline object (a shallow checkout): nothing to compare
        pytest.skip("the B3b-1 baseline commit is not available here")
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


def test_b3b2a_leaves_runner_cli_replay_and_the_b1_schema_unchanged() -> None:
    assert _git_diff_names(
        "safeops/experiment/runner.py",
        "safeops/experiment/replay.py",
        "safeops/experiment/campaign/manifest.py",
        "safeops/experiment/campaign/state.py",
        "safeops/experiment/campaign/admission.py",
        "safeops/experiment/campaign/schedule.py",
        "safeops/environment",
        "safeops/bootstrap.py",
        "config",
        "docs",
        "CLAUDE.md",
    ) == [
        DECISION_0048,
        m14b4b_pin.DECISION_0049,  # M14B-4b: decision 0049, by exact path
        DECISION_0050,
    ]


# --- classification (the frozen 0033 §20.3 classifier, unchanged) ---------------------------------

from safeops.experiment.qualification import invalidation as V  # noqa: E402
from safeops.experiment.qualification.protocol import FAMILY_ORDER  # noqa: E402

B3B2A_PRODUCTION_NEW = (
    "safeops/experiment/campaign/oplock.py",
    "safeops/experiment/campaign/execution/phase_a.py",
    "safeops/experiment/campaign/execution/quarantine.py",
)
B3B2A_PRODUCTION_MODIFIED = (
    "safeops/experiment/campaign/refusal_detail.py",
    "safeops/experiment/campaign/opening.py",
    "safeops/experiment/campaign/execution/qualify.py",
    "safeops/experiment/campaign/execution/rebuild.py",
)
B3B2A_TESTS = (
    "tests/m14b3b2a_fakes.py",
    "tests/test_m14b3b2a_entry.py",
    "tests/test_m14b3b2a_lock.py",
    "tests/test_m14b3b2a_phase_a.py",
    "tests/test_m14b3b2a_repair2.py",
    "tests/test_m14b3b2a_scope.py",
    "tests/test_m14b3b1_scope.py",
    "tests/test_m14b1_classifier.py",
    "tests/test_m14b3a_classifier.py",
)


@pytest.mark.parametrize("path", B3B2A_PRODUCTION_NEW + B3B2A_PRODUCTION_MODIFIED)
@pytest.mark.parametrize(("old", "new"), [("x = 1\n", "x = 2\n"), (None, "x = 1\n")])
def test_every_b3b2a_production_path_invalidates_c1_to_c4(path, old, new) -> None:
    (reason,) = V.classify(V.FileChange(path, old, new))
    assert reason.families == frozenset(FAMILY_ORDER)
    assert reason.why == "shared surface: the M14 campaign evidence core"


@pytest.mark.parametrize("path", (*B3B2A_TESTS, "scripts/mutants.toml"))
def test_every_b3b2a_test_and_tooling_path_is_classified_on_purpose(path) -> None:
    (reason,) = V.classify(V.FileChange(path, "x = 1\n", "x = 2\n"))
    assert reason.families == frozenset()
    assert reason.why.startswith("code M11C never exercised: ")


def test_the_b3b2a_files_exist() -> None:
    for path in B3B2A_PRODUCTION_NEW + B3B2A_PRODUCTION_MODIFIED + B3B2A_TESTS:
        assert (REPO / path).is_file(), path


def _imports(path: Path) -> set[str]:
    out = set()
    for n in ast.walk(ast.parse(path.read_text())):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
    return out


def test_the_campaign_never_imports_replay_or_the_command_line() -> None:
    """Replay is wired only at the authorized CLI/execution boundary (B3b-2b); the B3b-2a
    orchestration imports neither replay nor the CLI."""
    for path in sorted((REPO / "safeops/experiment/campaign").rglob("*.py")):
        names = _imports(path)
        assert "safeops.experiment.replay" not in names, path
        assert not any(n == "safeops.cli" or n.startswith("safeops.cli.") for n in names), path


def test_the_campaign_command_line_is_b3b2b1s_and_never_closes_here() -> None:
    """B3b-2a shipped no command; M14B-3b-2b-1's CLI exists, and its close and population are
    fail-closed stubs (M14B-3b-2b-2), never a Phase-A-only close."""
    text = (REPO / "safeops/cli.py").read_text()
    assert 'app.add_typer(campaign_app, name="campaign")' in text
    assert "phase_a_closed" not in text and "CAMPAIGN_CLOSED" not in text


def test_the_phase_a_orchestration_never_reserves_do_nothing_or_closes() -> None:
    """Do-nothing execution is M14B-4's; close and population are B3b-2b's."""
    path = REPO / "safeops/experiment/campaign/execution/phase_a.py"
    tree = ast.parse(path.read_text())
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "CAMPAIGN_CLOSED" not in attrs and "CAMPAIGN_OPENED" not in attrs
    assert "build_population" not in path.read_text()
    reserves = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and any(kw.arg == "role" for kw in n.keywords)
        and any(isinstance(a, ast.Attribute) and a.attr == "ATTEMPT_RESERVED" for a in n.args)
    ]
    assert len(reserves) == 1
    (role,) = [kw.value for kw in reserves[0].keywords if kw.arg == "role"]
    assert ast.unparse(role) == "Role.PHASE_A.value"


def test_the_schedule_is_consumed_never_rebuilt_by_the_orchestration() -> None:
    text = (REPO / "safeops/experiment/campaign/execution/phase_a.py").read_text()
    for name in ("ranked_pairs", "rank_key", "phase_a_positions", "FROZEN_PAIRS", "random"):
        assert name not in text, name
