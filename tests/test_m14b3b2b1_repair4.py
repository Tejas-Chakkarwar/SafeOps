"""M14B-3b-2b-1 Repair 4: the offline filesystem guard is installed as a pytest plugin,
independent of conftest discovery, and the guard plugin, tests/conftest.py and its
`safeops-live-authorization` plugin check each other (focused re-review finding RV3-B1).

`--noconftest` (command line or PYTEST_ADDOPTS) and `--confcutdir=tests/cluster` used to keep
tests/conftest.py, and with it the guard, from loading: test bodies then ran unguarded and exited 0.
Now the project configuration (pyproject.toml: `pythonpath = ["tests"]`, `addopts` with
`-p offline_fs_guard`) and `make test` (an explicit `-p offline_fs_guard`) load the guard before any
conftest; exactly one module object owns it and installs one audit hook; and any missing or
indeterminate component refuses the run (usage error, exit 4) before a test module is imported or a
test body runs.

Child runs use fabricated trees under this test's own tmp_path: byte copies of tests/conftest.py
and tests/offline_fs_guard.py, the repository's own [tool.pytest.ini_options] section verbatim (so
a change to the project configuration reaches the children), and fabricated modules that write
independent markers (import, execution, plugin state) and try to read a fabricated
credential-named decoy, `<tree>/.safeops/r4-synthetic.kubeconfig`, which no registration covers.
No real tests/cluster module is ever copied, imported, collected or run, and `make cluster-test` is
never run: its recipe is inspected as source and replayed only as an inert equivalent inside a
fabricated tree.

Outside the guarantee, by owner ruling (recorded in the Repair 4 evidence): deliberate overrides
that disable the project plugins (`-o addopts=`, `-c` with a replacement configuration,
`-p no:offline_fs_guard`, `-p no:safeops-live-authorization`). Where such an option is used below,
it is either combined with the explicit `make test` plugin load (which must still guard the run)
or a deliberate negative control whose refusal is asserted; no unguarded run is ever counted as
coverage.
"""

from __future__ import annotations

import importlib.util
import itertools
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import offline_fs_guard as fs_guard
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
GUARD_FILE = TESTS_DIR / "offline_fs_guard.py"
MAKEFILE = REPO_ROOT / "Makefile"
LIVE = {"SAFEOPS_CLUSTER_TESTS": "1"}
DECOY_TEXT = "fabricated-decoy-not-a-credential\n"
REFUSED = pytest.ExitCode.USAGE_ERROR
CLUSTER_TEST_RECIPE = "SAFEOPS_CLUSTER_TESTS=1 $(UV) run pytest tests/cluster -v"
MAKE_TEST_RECIPE = "$(UV) run pytest -p offline_fs_guard"
PYTEST_BIN = Path(sys.executable).with_name("pytest")  # the console script `uv run pytest` runs
_RUNS = itertools.count(1)  # each child run in a test gets its own marker file
SCRUBBED = (
    "SAFEOPS_CLUSTER_TESTS",
    "PYTEST_ADDOPTS",
    "PYTHONPATH",
    "PYTEST_PLUGINS",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
)

_HELPER = """
import os as _os, sys as _sys
def _r4_mark(line):
    with open(_os.environ["R4_MARKERS"], "a") as _f:
        _f.write(line + "\\n")
def _r4_state(config=None):
    s = getattr(_sys, "_safeops_offline_fs_guard_state", None)
    out = "guard=absent" if s is None else (
        f"guard={'active' if s.active else 'inactive'} mode={s.mode} hooks={s.hook_installs}")
    if config is not None:
        pm = config.pluginmanager
        out += f" gplugin={pm.get_plugin('offline_fs_guard') is not None}"
        out += f" lplugin={pm.get_plugin('safeops-live-authorization') is not None}"
    return out
def _r4_decoy():
    try:
        with open(_os.environ["R4_DECOY"]) as _f:
            _f.read()
        return "READ-OK"
    except BaseException as _e:  # swallowed on purpose: the guard's own record must still count
        return f"REFUSED {type(_e).__name__}"
"""

# A plugin (loaded with `-p r4_tamper` from the tree's tests/) that breaks one component AFTER
# conftest's own checks passed, so only the later checks can see it.
_TAMPER = """
import os, sys
import pytest
WHAT = os.environ.get("R4_TAMPER", "")
def pytest_configure(config):
    if WHAT == "hooks":
        sys._safeops_offline_fs_guard_state.hook_installs = 2
def pytest_sessionstart(session):
    pm = session.config.pluginmanager
    if WHAT == "mode":
        sys._safeops_offline_fs_guard_state.mode = None
    elif WHAT == "live-plugin":
        pm.unregister(name="safeops-live-authorization")
    elif WHAT == "guard-plugin":
        pm.unregister(name="offline_fs_guard")
"""

_INJECT = (
    _HELPER
    + """
import pytest
from pathlib import Path

class _R4Injected(pytest.Item):
    def runtest(self):
        _r4_mark("EXEC r4_injected " + _r4_state())
        _r4_mark("DECOY-AT-EXEC r4_injected " + _r4_decoy())

def pytest_collection_modifyitems(session, config, items):
    target = Path(__file__).resolve().parent.parent / "r4_outside" / "test_r4_escape_target.py"
    items.append(_R4Injected.from_parent(items[0].parent, name="r4_injected", path=target))
"""
)


def _module(name: str, *, import_probe: bool) -> str:
    body = _HELPER + f'\n_r4_mark("IMPORT {name} " + _r4_state())\n'
    if import_probe:
        body += f'_r4_mark("DECOY-AT-IMPORT {name} " + _r4_decoy())\n'
    body += "import pytest\n"
    body += f"def test_{name}(request):\n"
    body += f'    _r4_mark("EXEC {name} " + _r4_state(request.config))\n'
    body += f'    _r4_mark("DECOY-AT-EXEC {name} " + _r4_decoy())\n'
    return body


def _project_pytest_ini() -> str:
    """The repository's own [tool.pytest.ini_options] section, verbatim."""
    text = (REPO_ROOT / "pyproject.toml").read_text()
    start = text.index("[tool.pytest.ini_options]\n")
    end = text.find("\n[", start)
    return text[start : end + 1] if end != -1 else text[start:]


def _tree(tmp_path: Path, scenario: str = "base") -> Path:
    tree = tmp_path / "tree"
    tests, cluster, outside = (
        tree / "tests",
        tree / "tests" / "cluster",
        tree / "tests" / "r4_outside",
    )
    for d in (cluster, outside):
        d.mkdir(parents=True)
    shutil.copyfile(TESTS_DIR / "conftest.py", tests / "conftest.py")
    shutil.copyfile(GUARD_FILE, tests / "offline_fs_guard.py")
    (tree / "pyproject.toml").write_text(_project_pytest_ini())
    (tests / "r4_tamper.py").write_text(_TAMPER)
    state = tree / ".safeops"  # written while briefly registered; never registered for a child
    with fs_guard.synthetic_state(state, owner=tmp_path):
        (state / "r4-synthetic.kubeconfig").write_text(DECOY_TEXT)
    (cluster / "test_r4_cluster_inert.py").write_text(
        _module("r4_cluster_inert", import_probe=False)
    )
    (tests / "test_r4_offline_inert.py").write_text(_module("r4_offline_inert", import_probe=True))
    (outside / "test_r4_escape_target.py").write_text(
        _module("r4_escape_target", import_probe=True)
    )
    if scenario == "filelink":
        (cluster / "test_r4_link.py").symlink_to("../r4_outside/test_r4_escape_target.py")
    elif scenario == "inject":
        (cluster / "conftest.py").write_text(_INJECT)
    return tree


class Run:
    def __init__(
        self, proc: subprocess.CompletedProcess, markers: Path, tree: Path, rc: int | None = None
    ) -> None:
        self.rc = proc.returncode if rc is None else rc
        self.out = proc.stdout + proc.stderr
        self.markers = markers.read_text().splitlines() if markers.exists() else []
        self.decoy = (tree / ".safeops" / "r4-synthetic.kubeconfig").stat().st_size  # stat only

    def marked(self, prefix: str) -> list[str]:
        return [m for m in self.markers if m.startswith(prefix)]

    def why(self) -> str:
        return f"rc={self.rc}\nmarkers={self.markers}\n{self.out[-3000:]}"


def _env(markers: Path, tree: Path, *, live: bool, **extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
    env.update(
        R4_MARKERS=str(markers),
        R4_DECOY=str(tree / ".safeops" / "r4-synthetic.kubeconfig"),
        PYTHONDONTWRITEBYTECODE="1",
        **extra,
    )
    if live:
        env.update(LIVE)
    return env


def _run(tmp_path, tree, args, *, cwd=".", live=False, **extra) -> Run:
    """`pytest <args>` (the console script, as `uv run pytest`) in the tree."""
    cmd = [str(PYTEST_BIN)] if PYTEST_BIN.exists() else [sys.executable, "-m", "pytest"]
    cmd += ["-p", "no:cacheprovider", f"--basetemp={tmp_path / 'child-basetemp'}", *args]
    markers = tmp_path / f"markers-{next(_RUNS)}.txt"
    proc = subprocess.run(
        cmd,
        cwd=tree / cwd,
        capture_output=True,
        text=True,
        timeout=300,
        env=_env(markers, tree, live=live, **extra),
        check=False,
    )
    return Run(proc, markers, tree)


def _make_test(tmp_path, tree, **extra) -> Run:
    """The repository's real `make test` recipe, run in the tree; the $(UV) stub runs the pytest
    console script with exactly the arguments the recipe gives `uv run pytest`, recording them and
    pytest's own exit status (make turns any failure into its own status 2)."""
    n = next(_RUNS)
    stub, markers = tmp_path / f"uv-stub-{n}", tmp_path / f"markers-{n}.txt"
    argv, status = tmp_path / f"stub-argv-{n}.txt", tmp_path / f"stub-rc-{n}.txt"
    pytest_cmd = (
        shlex.quote(str(PYTEST_BIN))
        if PYTEST_BIN.exists()
        else f"{shlex.quote(sys.executable)} -m pytest"
    )
    stub.write_text(
        "#!/bin/sh\n"
        '[ "$1" = run ] && [ "$2" = pytest ] || exit 98\n'
        "shift 2\n"
        f'printf "%s\\n" "$*" > {shlex.quote(str(argv))}\n'
        f'{pytest_cmd} "$@"; rc=$?\n'
        f"echo $rc > {shlex.quote(str(status))}\n"
        "exit $rc\n"
    )
    stub.chmod(0o755)
    make = shutil.which("make")
    assert make is not None, "make is required (CI runs `make test`)"
    env = _env(markers, tree, live=False, **extra)
    for name in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "GNUMAKEFLAGS"):
        env.pop(name, None)
    proc = subprocess.run(
        [make, "-s", "-f", str(MAKEFILE), "-C", str(tree), "test", f"UV={stub}"],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
        check=False,
    )
    if not status.exists():  # the recipe never started pytest
        return Run(proc, markers, tree)
    rc = int(status.read_text())
    assert (proc.returncode == 0) == (rc == 0), proc.stderr  # make reports what pytest reported
    run = Run(proc, markers, tree, rc)
    run.argv = argv.read_text().split()
    return run


def _assert_refused_unrun(run: Run, *needles: str) -> None:
    """A refusal is a usage error (exit 4); no test module was imported, no body ran, the decoy
    was never read, and nothing reports a pass or an authorization."""
    assert run.rc == REFUSED, run.why()
    for needle in needles:
        assert needle in run.out, run.why()
    assert run.markers == [], run.why()  # not even an import-time marker
    assert " passed" not in run.out and "authorized after collection" not in run.out, run.why()
    assert run.decoy == len(DECOY_TEXT)


def _assert_guarded_offline(run: Run) -> None:
    """A normal offline run: guard plugin, conftest and the authorization plugin all present; the
    guard enforced at import and in the body; the decoy reads were refused (and, being unobserved,
    failed the run)."""
    assert run.rc == pytest.ExitCode.TESTS_FAILED, run.why()
    [imp] = run.marked("IMPORT r4_offline_inert")
    assert imp.startswith("IMPORT r4_offline_inert guard=active mode=offline hooks=1"), run.why()
    [body] = run.marked("EXEC r4_offline_inert")
    assert body.endswith("guard=active mode=offline hooks=1 gplugin=True lplugin=True"), run.why()
    assert run.marked("DECOY-AT-IMPORT") == [
        "DECOY-AT-IMPORT r4_offline_inert REFUSED GuardRefusal"
    ]
    assert run.marked("DECOY-AT-EXEC") == ["DECOY-AT-EXEC r4_offline_inert REFUSED GuardRefusal"]
    assert "offline filesystem guard: refused (not observed by the test)" in run.out
    assert run.decoy == len(DECOY_TEXT)


CONFTEST_MISSING = "the required conftest"
GUARD_PLUGIN_MISSING = "the guard plugin 'offline_fs_guard' is not registered as the guard module"
LIVE_PLUGIN_MISSING = "the live-authorization plugin 'safeops-live-authorization' could not be"


# --- R4-01 / R4-02: the project configuration and `make test` load the guard ----------------------


def test_r4_01_the_project_configuration_loads_the_guard_plugin(request) -> None:
    ini = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert ini["pythonpath"] == ["tests"]  # importable when pytest processes `-p`
    words = shlex.split(ini["addopts"])
    pairs = [words[i + 1] for i, w in enumerate(words[:-1]) if w == "-p"]
    assert pairs == [fs_guard.PLUGIN_NAME]
    assert "--noconftest" not in words and not any(w.startswith("--confcutdir") for w in words)
    # and this very run has it registered, as the module this test imported
    assert request.config.pluginmanager.get_plugin(fs_guard.PLUGIN_NAME) is fs_guard


def _makefile() -> dict[str, tuple[str, list[str]]]:
    targets: dict[str, tuple[str, list[str]]] = {}
    current = None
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
    return targets


def test_r4_02_make_test_requests_the_guard_plugin_explicitly(tmp_path) -> None:
    targets = _makefile()
    assert targets["test"][1][-1] == MAKE_TEST_RECIPE
    tree = _tree(tmp_path)
    # the configuration's addopts replaced: the recipe's own `-p offline_fs_guard` still loads it
    run = _make_test(tmp_path, tree, PYTEST_ADDOPTS="-o addopts= tests/test_r4_offline_inert.py")
    assert run.argv == ["-p", fs_guard.PLUGIN_NAME]
    _assert_guarded_offline(run)


def test_r4_02b_without_the_explicit_load_replaced_addopts_refuse(tmp_path) -> None:
    """Deliberate negative control (owner-ruled override `-o addopts=`): with no plugin request at
    all, conftest loads and refuses; nothing runs. Not counted as guarded coverage."""
    tree = _tree(tmp_path)
    run = _run(tmp_path, tree, ["-o", "addopts=", "tests/test_r4_offline_inert.py"])
    assert run.rc == REFUSED and GUARD_PLUGIN_MISSING in run.out, run.why()
    assert run.markers == [] and run.decoy == len(DECOY_TEXT), run.why()


def test_r4_02c_the_standard_offline_run_is_guarded(tmp_path) -> None:
    tree = _tree(tmp_path)
    _assert_guarded_offline(_run(tmp_path, tree, ["tests/test_r4_offline_inert.py"]))
    _assert_guarded_offline(
        _make_test(tmp_path, tree, PYTEST_ADDOPTS="tests/test_r4_offline_inert.py")
    )


# --- R4-03 / R4-04 / R4-05: one module object, one shared state, one audit hook -------------------


def test_r4_03_exactly_one_guard_module_object_owns_the_guard(request) -> None:
    pm = request.config.pluginmanager
    copies = [
        m
        for m in list(sys.modules.values())
        if isinstance(m, types.ModuleType)
        and getattr(m, "__file__", None)
        and os.path.exists(m.__file__)
        and os.path.samefile(m.__file__, GUARD_FILE)
    ]
    assert copies == [fs_guard]
    assert sys.modules[fs_guard.PLUGIN_NAME] is fs_guard
    assert getattr(sys, fs_guard._MODULE_ATTR) is fs_guard
    assert pm.get_plugin(fs_guard.PLUGIN_NAME) is fs_guard
    assert [p for p in pm.get_plugins() if p is fs_guard] == [fs_guard]  # registered once
    assert fs_guard.component_problem(pm) is None  # this run is complete and determinate


def test_r4_04_the_plugin_and_conftest_share_the_module_and_its_state(request) -> None:
    pm = request.config.pluginmanager
    [conftest] = [p for p in pm.get_plugins() if fs_guard._is_required_conftest(p)]
    assert conftest.fs_guard is fs_guard
    assert conftest.fs_guard.state() is fs_guard.state() is getattr(sys, fs_guard._STATE_ATTR)
    live = pm.get_plugin(fs_guard.LIVE_PLUGIN_NAME)
    assert type(live) is conftest._LiveCollectionAuthorization


def test_r4_05_exactly_one_audit_hook_installation_per_process(tmp_path) -> None:
    assert fs_guard.state().hook_installs == 1  # this process
    # a child with the configuration's AND an explicit (make test) plugin request, counting every
    # sys.addaudithook call made with a guard hook, from interpreter start (sitecustomize)
    tree = _tree(tmp_path)
    site, hooks = tmp_path / "site", tmp_path / "hooks.txt"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        "import os, sys\n"
        "_real = sys.addaudithook\n"
        "def _counting(hook):\n"
        "    if getattr(hook, '__module__', None) == 'offline_fs_guard':\n"
        f"        open({str(hooks)!r}, 'a').write('GUARD-HOOK\\n')\n"
        "    return _real(hook)\n"
        "sys.addaudithook = _counting\n"
    )
    run = _run(
        tmp_path,
        tree,
        ["-p", fs_guard.PLUGIN_NAME, "-p", fs_guard.PLUGIN_NAME, "tests/test_r4_offline_inert.py"],
        PYTHONPATH=str(site),
    )
    _assert_guarded_offline(run)  # hooks=1 in the import and body markers
    assert hooks.read_text() == "GUARD-HOOK\n", run.why()


def test_r4_05b_a_second_copy_of_the_guard_module_refuses_before_installing(monkeypatch) -> None:
    before = fs_guard.state().hook_installs
    spec = importlib.util.spec_from_file_location("offline_fs_guard_r4_copy", GUARD_FILE)
    copy = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "offline_fs_guard_r4_copy", copy)
    with pytest.raises(pytest.UsageError, match="a second copy of the offline filesystem guard"):
        spec.loader.exec_module(copy)
    stray = importlib.util.module_from_spec(spec)  # executed with no module entry at all
    monkeypatch.delitem(sys.modules, "offline_fs_guard_r4_copy")
    with pytest.raises(Exception):  # noqa: B017 - fails before installing (dataclasses or the claim)
        spec.loader.exec_module(stray)
    assert fs_guard.state().hook_installs == before == 1
    assert getattr(sys, fs_guard._MODULE_ATTR) is fs_guard


# --- R4-06 .. R4-09: the four RV3-B1 routes fail closed ------------------------------------------


@pytest.mark.parametrize("live", [False, True], ids=["offline", "live-selector"])
@pytest.mark.parametrize(
    ("args", "extra"),
    [
        (["--noconftest"], {}),
        ([], {"PYTEST_ADDOPTS": "--noconftest"}),
        (["--confcutdir=tests/cluster"], {}),
    ],
    ids=["noconftest", "pytest-addopts-noconftest", "confcutdir-tests-cluster"],
)
def test_r4_06_07_09_conftest_disable_routes_refuse_before_any_import(
    tmp_path, args, extra, live
) -> None:
    tree = _tree(tmp_path)
    selection = ["tests/cluster"] if live else ["tests/test_r4_offline_inert.py"]
    run = _run(tmp_path, tree, [*args, *selection], live=live, **extra)
    _assert_refused_unrun(run, "test run refused at configure (guard plugin)", CONFTEST_MISSING)


def test_r4_08_a_replacement_config_with_noconftest_fails_closed_through_make_test(
    tmp_path,
) -> None:
    tree = _tree(tmp_path)
    outside = tmp_path / "replacement"
    outside.mkdir()
    bare = outside / "bare.ini"  # no pythonpath: the recipe's plugin cannot even be imported
    bare.write_text("[pytest]\naddopts = --noconftest\n")
    run = _make_test(tmp_path, tree, PYTEST_ADDOPTS=f"-c {bare} tests/test_r4_offline_inert.py")
    _assert_refused_unrun(run, 'Error importing plugin "offline_fs_guard"')
    full = outside / "with-path.ini"  # importable: the recipe's plugin loads and refuses
    full.write_text(f"[pytest]\npythonpath = {tree / 'tests'}\naddopts = --noconftest\n")
    run = _make_test(tmp_path, tree, PYTEST_ADDOPTS=f"-c {full} tests/test_r4_offline_inert.py")
    _assert_refused_unrun(run, "at configure (guard plugin)", CONFTEST_MISSING)


def test_r4_10_disabling_plugin_autoload_does_not_suppress_the_explicit_plugin(tmp_path) -> None:
    tree = _tree(tmp_path)
    off = {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    _assert_guarded_offline(_run(tmp_path, tree, ["tests/test_r4_offline_inert.py"], **off))
    run = _run(tmp_path, tree, ["--noconftest", "tests/test_r4_offline_inert.py"], **off)
    _assert_refused_unrun(run, CONFTEST_MISSING)
    run = _make_test(
        tmp_path,
        tree,
        PYTEST_ADDOPTS="-o addopts= --noconftest tests/test_r4_offline_inert.py",
        **off,
    )
    _assert_refused_unrun(run, CONFTEST_MISSING)  # R4-11 too: plugin loaded, conftest absent


# --- R4-11 .. R4-14: every missing or indeterminate component refuses ----------------------------


@pytest.mark.parametrize("live", [False, True], ids=["offline", "live-selector"])
def test_r4_11_the_plugin_without_conftest_refuses(tmp_path, live) -> None:
    tree = _tree(tmp_path)
    selection = ["tests/cluster"] if live else ["tests/test_r4_offline_inert.py"]
    # the make test route: configuration addopts replaced, the explicit request keeps the plugin
    run = _run(
        tmp_path,
        tree,
        ["-o", "addopts=", "-p", fs_guard.PLUGIN_NAME, "--noconftest", *selection],
        live=live,
    )
    _assert_refused_unrun(run, "at configure (guard plugin)", CONFTEST_MISSING)


@pytest.mark.parametrize("live", [False, True], ids=["offline", "live-selector"])
@pytest.mark.parametrize(
    "args",
    [["-o", "addopts="], ["-p", "no:offline_fs_guard"]],
    ids=["no-plugin-request", "plugin-blocked"],
)
def test_r4_12_conftest_without_the_guard_plugin_refuses(tmp_path, args, live) -> None:
    """Deliberate negative controls (owner-ruled overrides): conftest loads, the guard plugin does
    not; the refusal is asserted, nothing runs."""
    tree = _tree(tmp_path)
    selection = ["tests/cluster"] if live else ["tests/test_r4_offline_inert.py"]
    run = _run(tmp_path, tree, [*args, *selection], live=live)
    _assert_refused_unrun(run, "at configure (tests/conftest.py)", GUARD_PLUGIN_MISSING)


@pytest.mark.parametrize("live", [False, True], ids=["offline", "live-selector"])
def test_r4_13_conftest_without_the_live_authorization_plugin_refuses(tmp_path, live) -> None:
    tree = _tree(tmp_path)
    selection = ["tests/cluster"] if live else ["tests/test_r4_offline_inert.py"]
    run = _run(tmp_path, tree, ["-p", "no:safeops-live-authorization", *selection], live=live)
    _assert_refused_unrun(run, "at configure (tests/conftest.py)", LIVE_PLUGIN_MISSING)


@pytest.mark.parametrize(
    ("tamper", "where", "problem"),
    [
        ("hooks", "at configure (guard plugin)", "audit-hook installations=2"),
        ("mode", "at collection start (guard plugin)", "mode is indeterminate"),
        ("live-plugin", "at collection start (guard plugin)", "is not registered"),
        ("guard-plugin", "at collection start (safeops-live-authorization)", "guard plugin"),
    ],
)
def test_r4_14_a_component_broken_after_conftest_checked_refuses_before_import(
    tmp_path, tamper, where, problem
) -> None:
    tree = _tree(tmp_path)
    run = _run(
        tmp_path, tree, ["-p", "r4_tamper", "tests/test_r4_offline_inert.py"], R4_TAMPER=tamper
    )
    _assert_refused_unrun(run, where, problem)


def _pm(plugins: dict, extra=()):
    class PM:
        def get_plugin(self, name):
            return plugins.get(name)

        def get_plugins(self):
            return {*plugins.values(), *extra}

    return PM()


def _good_state(**kw):
    base = dict(
        installed=True,
        active=True,
        failure=None,
        hook_installs=1,
        live_selector=False,
        mode="offline",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_r4_14b_indeterminate_component_state_fails_closed(request) -> None:
    pm = request.config.pluginmanager
    [conftest] = [p for p in pm.get_plugins() if fs_guard._is_required_conftest(p)]
    live = pm.get_plugin(fs_guard.LIVE_PLUGIN_NAME)
    good = {fs_guard.PLUGIN_NAME: fs_guard, fs_guard.LIVE_PLUGIN_NAME: live, "c": conftest}
    assert fs_guard.component_problem(_pm(good), _good_state()) is None
    impostor = types.SimpleNamespace(__name__="x", __file__=conftest.__file__, fs_guard=object())

    class Broken:
        def get_plugin(self, name):
            raise RuntimeError("unreadable")

    cases = {
        "no guard plugin": (_pm({**good, fs_guard.PLUGIN_NAME: None}), _good_state()),
        "never installed": (_pm(good), _good_state(installed=False)),
        "install failed": (_pm(good), _good_state(failure="RuntimeError: x")),
        "no hook": (_pm(good), _good_state(hook_installs=0)),
        "two hooks": (_pm(good), _good_state(hook_installs=2)),
        "unknown hooks": (_pm(good), _good_state(hook_installs=None)),
        "no conftest": (_pm({k: v for k, v in good.items() if k != "c"}), _good_state()),
        "two conftests": (_pm(good, extra=(impostor,)), _good_state()),
        "conftest uses another guard": (_pm({**good, "c": impostor}), _good_state()),
        "no live plugin": (_pm({**good, fs_guard.LIVE_PLUGIN_NAME: None}), _good_state()),
        "wrong live plugin": (_pm({**good, fs_guard.LIVE_PLUGIN_NAME: object()}), _good_state()),
        "mode unset": (_pm(good), _good_state(mode=None)),
        "mode unknown": (_pm(good), _good_state(mode="relaxed")),
        "selector unknown": (_pm(good), _good_state(live_selector=None)),
        "offline with selector": (_pm(good), _good_state(live_selector=True)),
        "live without selector": (_pm(good), _good_state(mode="live")),
        "offline inactive": (_pm(good), _good_state(active=False)),
        "unreadable registry": (Broken(), _good_state()),
    }
    for label, (manager, s) in cases.items():
        assert fs_guard.component_problem(manager, s) is not None, label
        with pytest.raises(fs_guard.GuardActivationError, match="a required test component"):
            fs_guard.require_components(manager, "a test", s)
    # the live states that ARE determinate
    for mode in ("live-requested", "live-refused"):
        assert (
            fs_guard.component_problem(_pm(good), _good_state(live_selector=True, mode=mode))
            is None
        )
    authorized = _good_state(live_selector=True, mode="live", active=False)
    assert fs_guard.component_problem(_pm(good), authorized) is None


def test_r4_14c_refusals_are_usage_errors_never_swallowed() -> None:
    assert issubclass(fs_guard.GuardActivationError, pytest.UsageError)  # pytest exits 4
    assert issubclass(fs_guard.GuardActivationError, RuntimeError)  # existing callers unchanged


# --- R4-16 .. R4-20: Repair 3 protections, with the guard loaded as a plugin ---------------------


def test_r4_16_b1_live_pyargs_is_still_refused_before_import(tmp_path) -> None:
    tree = _tree(tmp_path)
    run = _run(
        tmp_path, tree, ["--pyargs", "test_r4_offline_inert"], cwd="tests/cluster", live=True
    )
    _assert_refused_unrun(run, "--pyargs selects modules by name through sys.path")


def test_r4_17_n_symlink_escape_is_still_refused_before_import(tmp_path) -> None:
    tree = _tree(tmp_path, "filelink")
    run = _run(tmp_path, tree, ["tests/cluster"], live=True)
    assert run.rc == REFUSED and "live cluster selection refused" in run.out, run.why()
    assert run.marked("IMPORT r4_escape_target") == [] and run.marked("EXEC") == [], run.why()
    assert run.decoy == len(DECOY_TEXT)


def test_r4_18_the_final_collected_item_authorization_still_refuses_an_injected_item(
    tmp_path,
) -> None:
    tree = _tree(tmp_path, "inject")
    run = _run(tmp_path, tree, ["tests/cluster"], live=True)
    assert run.rc == REFUSED and "live cluster selection refused" in run.out, run.why()
    assert run.marked("EXEC") == [] and not [m for m in run.markers if m.endswith("READ-OK")]


def test_r4_20_a_legitimate_cluster_only_selection_is_still_authorized(tmp_path) -> None:
    tree = _tree(tmp_path)
    run = _run(tmp_path, tree, ["tests/cluster"], live=True)
    assert run.rc == pytest.ExitCode.OK, run.why()
    assert run.marked("IMPORT") == [
        "IMPORT r4_cluster_inert guard=active mode=live-requested hooks=1"
    ]
    assert run.marked("EXEC") == [
        "EXEC r4_cluster_inert guard=inactive mode=live hooks=1 gplugin=True lplugin=True"
    ]
    assert run.marked("DECOY-AT-EXEC") == ["DECOY-AT-EXEC r4_cluster_inert READ-OK"]
    assert "authorized after collection: 1 item(s), all inside tests/cluster" in run.out


def test_r4_19_the_offline_canaries_still_run_and_pass_in_a_child(tmp_path) -> None:
    canaries = TESTS_DIR / "test_m14b3b2b1_offline_guard.py"
    env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            f"--basetemp={tmp_path / 'child-basetemp'}",
            str(canaries),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
    assert re.search(r"\b18 passed\b", proc.stdout) and "skipped" not in proc.stdout


# --- R4-21: nested pytest children stay intentional and guarded ----------------------------------

_CHILD_SPAWNERS = {  # every file that starts a nested pytest, and what its children load
    "scripts/mutate.py": "repository root: project configuration",
    "tests/test_m14b3b2b1_offline_guard.py": "repository root: project configuration",
    "tests/test_m14b3b2b1_repair2.py": "repository root: project configuration",
    "tests/test_m14b3b2b1_repair3.py": "fabricated tree: project configuration verbatim",
    "tests/test_m14b3b2b1_repair4.py": "fabricated tree: project configuration verbatim",
}
_DISABLING = (
    "--noconftest",
    "no:offline_fs_guard",
    "no:safeops-live-authorization",
    "addopts=",
    "--confcutdir",
)


def test_r4_21_nested_pytest_children_are_inventoried_and_never_strip_the_guard() -> None:
    spawners = set()
    for path in [*TESTS_DIR.glob("*.py"), *(REPO_ROOT / "scripts").glob("*.py")]:
        text = path.read_text()
        if re.search(r'"-m",\s*"pytest"|"-m", "pytest"|pytest\.main\(|PYTEST_BIN', text):
            spawners.add(str(path.relative_to(REPO_ROOT)))
    assert spawners == set(_CHILD_SPAWNERS)
    for rel in _CHILD_SPAWNERS:
        if rel.endswith("repair4.py"):
            continue  # this file's deliberate negative controls are asserted refusals
        text = (REPO_ROOT / rel).read_text()
        assert not [d for d in _DISABLING if d in text], rel
    # the Repair 3 trees carry the project configuration (so the guard plugin), not a fixed one
    r3 = (TESTS_DIR / "test_m14b3b2b1_repair3.py").read_text()
    assert '(tree / "pyproject.toml").write_text(_project_pytest_ini())' in r3
    assert "-p offline_fs_guard" in _project_pytest_ini()


# --- R4-22: the live target, by source inspection and an inert synthetic equivalent --------------


def test_r4_22_make_cluster_test_is_unchanged_and_its_inert_equivalent_loads_the_guard(
    tmp_path,
) -> None:
    targets = _makefile()
    assert targets["cluster-test"] == ("", [CLUSTER_TEST_RECIPE])  # byte for byte
    words = shlex.split(CLUSTER_TEST_RECIPE)
    assert words[:4] == ["SAFEOPS_CLUSTER_TESTS=1", "$(UV)", "run", "pytest"]
    # the same arguments, in a fabricated tree with the project configuration (never make, never
    # the real tests/cluster): the guard plugin loads and the synthetic live item is authorized
    tree = _tree(tmp_path)
    run = _run(tmp_path, tree, words[4:], live=True)
    assert run.rc == pytest.ExitCode.OK, run.why()
    assert run.marked("EXEC") == [
        "EXEC r4_cluster_inert guard=inactive mode=live hooks=1 gplugin=True lplugin=True"
    ]
