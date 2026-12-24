"""M14B-3b-2b-1 Repair 2: the offline filesystem guard's activation (focused re-review finding
F-R1) and the live cluster selector on offline entry points (note N-SWITCH).

- F-R1: an inactive guard can no longer hide its own canaries. Without SAFEOPS_CLUSTER_TESTS=1 the
  run is offline, and an inactive guard refuses it at tests/offline_fs_guard.py's import (before
  conftest imports SafeOps) and again in pytest_configure (before collection), naming the cause the
  guard recorded; the canary module has no activation-dependent skip.
- N-SWITCH: SAFEOPS_CLUSTER_TESTS=1 is honored only for a tests/cluster selection (the selection of
  `make cluster-test`, whose recipe is unchanged); any other selection is refused before
  collection, and `make test` refuses the selector before pytest starts.

Every path is synthetic, under this test's own tmp_path. Child processes run either
tests/offline_guard_probes.py (a harmless probe that only ever reads a synthetic decoy) or `make`
with its `$(UV)` command replaced by a recording stub, so nothing here can start the offline suite
recursively, and no live test is ever selected or run: `make cluster-test` is checked from the
Makefile's source and its pytest arguments only, never executed."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import types
from pathlib import Path

import offline_fs_guard as fs_guard
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBES = Path(__file__).resolve().with_name("offline_guard_probes.py")
CANARIES = Path(__file__).resolve().with_name("test_m14b3b2b1_offline_guard.py")
MAKEFILE = REPO_ROOT / "Makefile"
CI_DIR = REPO_ROOT / ".github" / "workflows"
META = json.dumps({"issued_at": 1_800_000_000, "expires_at": 1_800_604_800, "synthetic": True})
LIVE = {"SAFEOPS_CLUSTER_TESTS": "1"}
# the Step-04 baseline of the explicit live target, byte for byte (Repair 2 keeps it unchanged)
CLUSTER_TEST_RECIPE = "SAFEOPS_CLUSTER_TESTS=1 $(UV) run pytest tests/cluster -v"
REFUSAL_PROBE = "test_probe_swallowed_attempt"


def _state(**kw) -> types.SimpleNamespace:
    """A fabricated guard state (the real one is never touched by the pure-decision tests)."""
    base = dict(
        installed=True,
        active=True,
        failure=None,
        live_selector=False,
        mode=None,
        refusals=[],
        acknowledged=0,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


def _decoy(tmp_path: Path, name: str = "safeops-reader.token.json") -> Path:
    """A synthetic credential-named file in an UNREGISTERED `.safeops` directory."""
    state = tmp_path / "disposable-repo" / ".safeops"
    with fs_guard.synthetic_state(state, owner=tmp_path):
        (state / name).write_text(META)
    return state / name


def _child(tmp_path: Path, env: dict, plugin: str | None = None, nodes=(REFUSAL_PROBE,)):
    """A separate `python -m pytest` of the harmless probe module. The live selector is removed
    from the inherited environment and only `env` may set it."""
    run_env = {k: v for k, v in os.environ.items() if k != "SAFEOPS_CLUSTER_TESTS"}
    run_env.update(env, PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"]
    cmd += [f"--basetemp={tmp_path / 'child-basetemp'}"]
    if plugin is not None:
        plugins = tmp_path / "plugins"
        run_env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(plugins), str(REPO_ROOT / "tests"), run_env.get("PYTHONPATH")) if p
        )
        cmd += ["-p", plugin]
    cmd += [f"{PROBES}::{n}" if "::" not in n else n for n in nodes]
    return subprocess.run(
        cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=300, env=run_env, check=False
    )


def _plugin(tmp_path: Path, name: str, body: str) -> str:
    plugins = tmp_path / "plugins"
    plugins.mkdir(exist_ok=True)
    (plugins / f"{name}.py").write_text(body)
    return name


# --- the pure mode decision (D1-D6, S11, R14) ---------------------------------------------------


def test_r2_d6_a_healthy_offline_guard_is_offline_mode() -> None:
    assert fs_guard.decide_mode(["tests"], REPO_ROOT, {}, _state()) == "offline"
    fs_guard.require_offline_guard({}, _state())  # does not raise


@pytest.mark.parametrize(
    ("state", "cause"),
    [
        (_state(installed=False, active=False), "the mandatory offline guard was never installed"),
        (
            _state(active=False, failure="RuntimeError: x"),
            "the guard's installation failed (RuntimeError: x)",
        ),
        (_state(active=False), "inactive for an unknown reason"),
    ],
    ids=["d1-never-installed", "d2-installation-failed", "d5-unknown"],
)
def test_r2_an_inactive_offline_guard_refuses_and_names_its_recorded_cause(state, cause) -> None:
    for refuse in (
        lambda: fs_guard.require_offline_guard({}, state),
        lambda: fs_guard.decide_mode(["tests"], REPO_ROOT, {}, state),
    ):
        with pytest.raises(fs_guard.GuardActivationError) as exc:
            refuse()
        assert cause in str(exc.value)
        assert "SAFEOPS_CLUSTER_TESTS" not in str(exc.value)  # never blamed on an absent selector
    assert cause in fs_guard.status_line(state)
    assert "SAFEOPS_CLUSTER_TESTS" not in fs_guard.status_line(state)


@pytest.mark.parametrize(
    "args",
    [
        ["tests"],  # the testpaths default: what `make test`, CI and the mutation runner select
        ["tests/test_m14b3b2b1_offline_guard.py"],
        ["tests/cluster", "tests/test_cli.py"],  # mixed: the live selection plus offline tests
        [],
        ["tests/cluster/../test_cli.py"],
        ["tests/clusterx"],  # a string-prefix sibling of tests/cluster
        ["tests/cluster-old/test_live.py::test_x"],
        [str(REPO_ROOT)],
    ],
)
@pytest.mark.parametrize("active", [True, False])
def test_r2_d3_an_inherited_live_selector_refuses_every_offline_selection(args, active) -> None:
    with pytest.raises(fs_guard.GuardActivationError) as exc:
        fs_guard.decide_mode(args, REPO_ROOT, LIVE, _state(active=active, live_selector=True))
    assert "SAFEOPS_CLUSTER_TESTS=1 (the live cluster selector) is set" in str(exc.value)
    assert "honored only when every selected path is under tests/cluster" in str(exc.value)


@pytest.mark.parametrize(
    ("args", "where"),
    [
        (["tests/cluster"], REPO_ROOT),
        (["tests/cluster/"], REPO_ROOT),
        (["tests/cluster/test_live.py"], REPO_ROOT),
        (["tests/cluster/test_m9b3_provenance_live.py::test_x"], REPO_ROOT),  # by node id
        (["tests/cluster", "tests/cluster/test_m9a_live.py"], REPO_ROOT),
        ([str(REPO_ROOT / "tests" / "cluster")], REPO_ROOT / "safeops"),
        (["cluster"], REPO_ROOT / "tests"),
    ],
)
def test_r2_d4_the_explicit_live_selection_is_live_mode(args, where) -> None:
    live = _state(active=False, live_selector=True)
    assert fs_guard.decide_mode(args, where, LIVE, live) == "live"
    live.mode = "live"
    assert fs_guard.inactive_reason(live) == (
        "explicit live cluster selection: SAFEOPS_CLUSTER_TESTS=1 with tests/cluster only"
    )
    # distinguishable from an activation failure: a guard inactive without the selector refuses
    with pytest.raises(fs_guard.GuardActivationError, match="unknown reason"):
        fs_guard.decide_mode(args, where, {}, _state(active=False))


@pytest.mark.parametrize("value", ["0", "", "true", "yes", " 1", "1 ", "01", "TRUE"])
def test_r2_s11_any_other_selector_value_is_an_offline_run_that_needs_the_guard(value) -> None:
    env = {"SAFEOPS_CLUSTER_TESTS": value}
    assert fs_guard.decide_mode(["tests/cluster"], REPO_ROOT, env, _state()) == "offline"
    with pytest.raises(fs_guard.GuardActivationError, match="unknown reason"):
        fs_guard.decide_mode(["tests/cluster"], REPO_ROOT, env, _state(active=False))
    with pytest.raises(fs_guard.GuardActivationError):
        fs_guard.require_offline_guard(env, _state(active=False))


def test_r2_r14_the_decision_changes_neither_environment_nor_guard_state() -> None:
    env, state = dict(LIVE, OTHER="x"), _state(active=False, live_selector=True)
    snapshot_env, snapshot_state = dict(env), dict(vars(state))
    fs_guard.decide_mode(["tests/cluster"], REPO_ROOT, env, state)
    with pytest.raises(fs_guard.GuardActivationError):
        fs_guard.decide_mode(["tests"], REPO_ROOT, env, state)
    assert env == snapshot_env and vars(state) == snapshot_state
    real_env, real = dict(os.environ), fs_guard.state()
    assert fs_guard.decide_mode(["tests"], REPO_ROOT, os.environ, real) == "offline"
    assert dict(os.environ) == real_env and real.mode == "offline" and real.active


def test_r2_d6_this_session_is_guarded_offline_and_says_so() -> None:
    s = fs_guard.state()
    assert s.active and s.mode == "offline" and fs_guard.inactive_reason() is None
    assert fs_guard.status_line().startswith("filesystem guard: active; refusals ")


# --- R1 / R4: no canary can be skipped by the guard's own state ----------------------------------


def test_r2_r1_r4_the_guard_canaries_carry_no_skip_and_the_activation_test_exists() -> None:
    spec = importlib.util.spec_from_file_location("_r2_canaries_under_inspection", CANARIES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # the module as pytest imports it, marks evaluated
    marks = getattr(module, "pytestmark", [])  # one MarkDecorator, or a list of them
    marks = list(marks) if isinstance(marks, list | tuple) else [marks]
    tests = {n: f for n, f in vars(module).items() if n.startswith("test_") and callable(f)}
    for f in tests.values():
        marks += list(getattr(f, "pytestmark", []))
    assert [m.name for m in marks if m.name in ("skip", "skipif", "xfail")] == []
    assert "test_the_guard_is_installed_before_any_safeops_module" in tests
    assert len(tests) >= 17  # the 18 Repair 1 canaries (one parametrized over collect/setup)


# --- R2 / R3 / R5 / R8 / R15: an inactive guard stops a real child run, before SafeOps -----------

_MARKER = """
import atexit, os, sys
@atexit.register
def _r2_report():
    with open(os.environ["R2_MARKER"], "w") as f:
        f.write(str(any(m == "safeops" or m.startswith("safeops.") for m in sys.modules)))
"""


def test_r2_r2_r5_r8_an_inactive_guard_stops_the_run_before_safeops_is_imported(tmp_path) -> None:
    decoy, result, marker = _decoy(tmp_path), tmp_path / "result.txt", tmp_path / "marker.txt"
    plugin = _plugin(
        tmp_path,
        "safeops_r2_inactive_guard",
        "import sys, types\n"
        "sys._safeops_offline_fs_guard_state = types.SimpleNamespace(installed=True,"
        " active=False, failure=None, live_selector=False, mode=None, preloaded=(),"
        " refusals=[], acknowledged=0, claims=[])\n" + _MARKER,
    )
    env = {
        "SAFEOPS_FS_GUARD_PROBE": str(decoy),
        "SAFEOPS_FS_GUARD_PROBE_AT": "collect",
        "SAFEOPS_FS_GUARD_RESULT": str(result),
        "R2_MARKER": str(marker),
    }
    proc = _child(tmp_path, env, plugin)
    out = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.USAGE_ERROR, out[-2000:]
    assert "offline test run refused: the mandatory offline filesystem guard is not active" in out
    assert "inactive for an unknown reason" in out
    assert "SAFEOPS_CLUSTER_TESTS=1 was set" not in out and "INACTIVE (SAFEOPS" not in out
    assert marker.read_text() == "False"  # refused before conftest imported any SafeOps module
    assert not result.exists()  # nothing was collected: the probe never ran
    assert decoy.stat().st_size == len(META)  # untouched (stat only)


def test_r2_r3_a_failed_installation_stops_the_run_and_says_why(tmp_path) -> None:
    result, marker = tmp_path / "result.txt", tmp_path / "marker.txt"
    # Repair 4: the project configuration loads the guard plugin before any command-line plugin,
    # so the failure is injected at interpreter start (sitecustomize, on the child's PYTHONPATH)
    plugin = _plugin(
        tmp_path,
        "sitecustomize",
        "import sys\n"
        "def _fail(hook):\n"
        "    raise RuntimeError('synthetic installation failure')\n"
        "sys.addaudithook = _fail\n" + _MARKER,
    )
    env = {"SAFEOPS_FS_GUARD_RESULT": str(result), "R2_MARKER": str(marker)}
    proc = _child(tmp_path, env, plugin)
    out = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.USAGE_ERROR, out[-2000:]
    assert "the guard's installation failed (RuntimeError: synthetic installation failure)" in out
    # Repair 4: refused at the guard plugin's own import (pytest's usage-error line), before any
    # conftest was imported
    [error] = [line for line in out.splitlines() if "offline test run refused:" in line]
    assert error.startswith("ERROR: offline test run refused:")
    assert "while loading conftest" not in out
    assert "SAFEOPS_CLUSTER_TESTS" not in error  # the cause is the failure, not the selector
    assert marker.read_text() == "False" and not result.exists()


def test_r2_r8_an_ineffective_guard_fails_its_canaries_never_skips_them(tmp_path) -> None:
    # installed and nominally active, but every check is short-circuited: only the canaries' real
    # opens can tell, and they must fail (not skip, not pass). Only canaries whose files all lie
    # under the child's own tmp_path: never one that names the repository's own `.safeops`.
    plugin = _plugin(
        tmp_path,
        "safeops_r2_ineffective_guard",
        "import offline_fs_guard as g\ng._busy.on = True\n",
    )
    nodes = [
        f"{CANARIES}::test_hr2_an_unregistered_sibling_under_the_same_parent_is_refused",
        f"{CANARIES}::test_hr4_a_similarly_named_sibling_cannot_use_string_prefix_matching",
        f"{CANARIES}::test_hr11_there_is_no_blanket_temporary_directory_exemption",
    ]
    proc = _child(tmp_path, {}, plugin, nodes)
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, proc.stdout[-2000:]
    assert "3 failed" in proc.stdout and "skipped" not in proc.stdout


# --- R11 / R12 / R15: child processes cannot regain an inherited live selector -------------------


def test_r2_r11_r15_a_child_pytest_with_an_inherited_selector_is_refused_first(tmp_path) -> None:
    decoy, result = _decoy(tmp_path), tmp_path / "result.txt"
    env = {
        **LIVE,
        "SAFEOPS_FS_GUARD_PROBE": str(decoy),
        "SAFEOPS_FS_GUARD_PROBE_AT": "collect",
        "SAFEOPS_FS_GUARD_RESULT": str(result),
    }
    proc = _child(tmp_path, env)
    out = proc.stdout + proc.stderr
    assert proc.returncode == pytest.ExitCode.USAGE_ERROR, out[-2000:]
    assert "SAFEOPS_CLUSTER_TESTS=1 (the live cluster selector) is set" in out
    assert "offline_guard_probes.py" in out  # names the offline selection it refused
    assert not result.exists()  # refused before collection: no read was even attempted
    assert "passed" not in out and "filesystem guard: INACTIVE" not in out


def test_r2_r12_a_mutation_harness_child_cannot_inherit_the_selector(tmp_path, monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("_r2_mutate", REPO_ROOT / "scripts/mutate.py")
    mutate = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_r2_mutate", mutate)  # its dataclasses look it up by name
    spec.loader.exec_module(mutate)
    decoy, result = _decoy(tmp_path), tmp_path / "result.txt"
    monkeypatch.setenv("SAFEOPS_CLUSTER_TESTS", "1")  # inherited by run_pytest's dict(os.environ)
    monkeypatch.setenv("SAFEOPS_FS_GUARD_PROBE", str(decoy))
    monkeypatch.setenv("SAFEOPS_FS_GUARD_PROBE_AT", "collect")
    monkeypatch.setenv("SAFEOPS_FS_GUARD_RESULT", str(result))
    run = mutate.run_pytest(REPO_ROOT, (f"tests/offline_guard_probes.py::{REFUSAL_PROBE}",))
    assert run.returncode == pytest.ExitCode.USAGE_ERROR, run.output[-2000:]
    assert "SAFEOPS_CLUSTER_TESTS=1 (the live cluster selector) is set" in run.output
    assert not result.exists()


# --- R9 / R10 / R14: the make and CI entry points (the $(UV) command is a recording stub) --------


def _make(tmp_path: Path, env_switch: str | None, cmdline_switch: str | None):
    stub, record = tmp_path / "uv-stub", tmp_path / "uv-stub.out"
    stub.write_text(
        "#!/bin/sh\n"  # records what `make test` would have run, and the selector it would see
        'printf \'argv=%s\\nselector=%s\\n\' "$*" "${SAFEOPS_CLUSTER_TESTS-<unset>}"'
        f" > {shlex.quote(str(record))}\n"
    )
    stub.chmod(0o755)
    project = tmp_path / "project"  # recipes run here, never in the repository
    project.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "SAFEOPS_CLUSTER_TESTS"}
    for name in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "GNUMAKEFLAGS"):
        env.pop(name, None)
    if env_switch is not None:
        env["SAFEOPS_CLUSTER_TESTS"] = env_switch
    make = shutil.which("make")
    assert make is not None, "make is required (CI runs `make test`)"
    cmd = [make, "-f", str(MAKEFILE), "-C", str(project), "test", f"UV={stub}"]
    if cmdline_switch is not None:
        cmd.append(f"SAFEOPS_CLUSTER_TESTS={cmdline_switch}")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env, check=False)
    return proc, record


@pytest.mark.parametrize(
    ("env_switch", "cmdline_switch", "refused"),
    [
        (None, None, False),
        ("0", None, False),
        ("true", None, False),
        ("1", None, True),  # inherited from the environment (also what CI's `make test` would see)
        (None, "1", True),  # the equivalent make command-line assignment
        ("0", "1", True),
    ],
)
def test_r2_r9_r10_make_test_refuses_the_live_selector_before_pytest_starts(
    tmp_path, env_switch, cmdline_switch, refused
) -> None:
    before = dict(os.environ)
    proc, record = _make(tmp_path, env_switch, cmdline_switch)
    assert dict(os.environ) == before  # R14: the caller's environment is never modified
    if refused:
        assert proc.returncode != 0, proc.stdout + proc.stderr
        assert "make test: refused: SAFEOPS_CLUSTER_TESTS=1 is the live-cluster selector" in (
            proc.stderr
        )
        assert not record.exists()  # `$(UV) run pytest` never started
    else:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        lines = record.read_text().splitlines()
        assert lines == [
            "argv=run pytest -p offline_fs_guard",  # Repair 4: the explicit guard plugin load
            f"selector={env_switch or '<unset>'}",
        ]


def test_r2_r10_ci_runs_the_offline_tests_only_through_make_test() -> None:
    steps = []
    for path in sorted(CI_DIR.glob("*.y*ml")):
        text = path.read_text()
        assert "SAFEOPS_CLUSTER_TESTS" not in text, path  # CI never sets the live selector
        for job in yaml.safe_load(text)["jobs"].values():
            steps += job.get("steps", [])
    runs = [s.get("run", "") for s in steps]
    assert [s.get("run") for s in steps if s.get("name") == "Offline tests"] == ["make test"]
    assert not [r for r in runs if "pytest" in r]  # no direct pytest path around `make test`


# --- R13 / R16 / R17 / R18: `make cluster-test`, by source and argument inspection only ----------


def _makefile() -> tuple[dict[str, tuple[str, list[str]]], list[str]]:
    """{target: (prerequisites, recipe lines)} and the non-recipe, non-comment lines."""
    targets: dict[str, tuple[str, list[str]]] = {}
    top, current = [], None
    for line in MAKEFILE.read_text().splitlines():
        if line.startswith("\t") and current is not None:
            targets[current][1].append(line[1:])
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        elif ":" in line and "=" not in line.split(":", 1)[0]:
            name, prereqs = line.split(":", 1)
            current = name.strip()
            targets[current] = (prereqs.strip(), [])
        else:
            current = None
            top.append(line)
    return targets, top


def test_r2_r13_r16_r17_r18_make_cluster_test_keeps_its_explicit_live_selection() -> None:
    targets, top = _makefile()
    assert targets["cluster-test"] == ("", [CLUSTER_TEST_RECIPE])  # unchanged, byte for byte
    # no global logic can reach it: no directive or top-level line touches the selector
    assert top == ["UV ?= uv"]
    phony = targets[".PHONY"][0].split()
    assert "cluster-test" in phony and "test" in phony
    refusing = [t for t, (_, recipe) in targets.items() if any("refused" in r for r in recipe)]
    assert refusing == ["test"]  # the offline refusal is the `test` recipe's alone
    # R18: the live recipe's own pytest arguments are a live selection; the offline recipe's
    # (none: the testpaths default) are refused under the same selector
    words = shlex.split(CLUSTER_TEST_RECIPE)
    assert words[0] == "SAFEOPS_CLUSTER_TESTS=1" and words[1:4] == ["$(UV)", "run", "pytest"]
    live_args = [w for w in words[4:] if not w.startswith("-")]
    assert live_args == ["tests/cluster"]
    live = _state(active=False, live_selector=True)
    assert fs_guard.decide_mode(live_args, REPO_ROOT, LIVE, live) == "live"
    assert targets["test"][1][-1] == "$(UV) run pytest -p offline_fs_guard"  # Repair 4
    with pytest.raises(fs_guard.GuardActivationError):
        fs_guard.decide_mode(["tests"], REPO_ROOT, LIVE, live)


def test_r2_the_terminal_summary_reports_the_guards_recorded_cause(monkeypatch) -> None:
    from tests import conftest

    class Reporter:
        lines: list[str] = []

        def write_line(self, line: str) -> None:
            self.lines.append(line)

    # the flag only (the checks never consult it), so the guard keeps protecting this test
    monkeypatch.setattr(fs_guard.state(), "active", False)
    reporter = Reporter()
    conftest.pytest_terminal_summary(reporter)
    [line] = [x for x in reporter.lines if x.startswith("filesystem guard:")]
    assert line.startswith("filesystem guard: INACTIVE (the guard is inactive for an unknown")
    assert "SAFEOPS_CLUSTER_TESTS" not in line
