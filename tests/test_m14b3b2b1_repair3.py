"""M14B-3b-2b-1 Repair 3: live mode is authorized by what pytest actually collected (focused
re-review finding B-1 and note N-SYMLINK).

SAFEOPS_CLUSTER_TESTS=1 only REQUESTS live mode. The offline filesystem guard stays installed and
enforcing through discovery, conftest and test-module imports and collection; `--pyargs` is refused
with the selector; every collector and collected item must resolve inside the trusted tests/cluster
directory (by directory identity, never by string, cwd, rootdir or argument); and only the final
check in `pytest_collection_finish` relaxes the guard, before any fixture or test body runs. Any
refusal fails the whole run (usage error, exit 4) with nothing executed.

Every lifecycle case runs a separate `python -m pytest` in a fabricated tree under this test's own
tmp_path: byte copies of tests/conftest.py and tests/offline_fs_guard.py (the code under test, so a
mutant of either reaches the child), a pytest-only pyproject.toml, and fabricated modules that
record independent markers (import, execution, fixture) and try to read a fabricated
credential-named decoy, `<tree>/.safeops/r3-synthetic.kubeconfig`, which no guard registration
covers. No real tests/cluster module is ever copied, imported, collected or run; no child can
discover this repository (its rootdir is the fabricated tree)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import offline_fs_guard as fs_guard
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LIVE = {"SAFEOPS_CLUSTER_TESTS": "1"}
DECOY_TEXT = "fabricated-decoy-not-a-credential\n"
REFUSED = pytest.ExitCode.USAGE_ERROR

_HELPER = """
import os as _os, sys as _sys
def _r3_mark(line):
    with open(_os.environ["R3_MARKERS"], "a") as _f:
        _f.write(line + "\\n")
def _r3_guard():
    s = getattr(_sys, "_safeops_offline_fs_guard_state", None)
    if s is None:
        return "guard=absent mode=None"
    return f"guard={'active' if s.active else 'inactive'} mode={s.mode}"
def _r3_decoy():
    try:
        with open(_os.environ["R3_DECOY"]) as _f:
            _f.read()
        return "READ-OK"
    except BaseException as _e:  # swallowed on purpose: the guard's own record must still count
        return f"REFUSED {type(_e).__name__}"
"""


def _module(name: str, *, import_probe: bool, exec_probe: bool = True, fixture: bool = False):
    body = _HELPER + f'\n_r3_mark("IMPORT {name} " + _r3_guard())\n'
    if import_probe:
        body += f'_r3_mark("DECOY-AT-IMPORT {name} " + _r3_decoy())\n'
    body += "import pytest\n"
    if fixture:  # a legitimate live fixture's credential read: only after authorization
        body += (
            "@pytest.fixture\ndef r3_fixture():\n"
            f'    _r3_mark("FIXTURE {name} " + _r3_guard() + " " + _r3_decoy())\n'
            "    yield\n\n"
            f"def test_{name}(r3_fixture):\n"
        )
    else:
        body += f"def test_{name}():\n"
    body += f'    _r3_mark("EXEC {name} " + _r3_guard())\n'
    if exec_probe:
        body += f'    _r3_mark("DECOY-AT-EXEC {name} " + _r3_decoy())\n'
    return body


_INJECT = (
    _HELPER
    + """
import pytest
from pathlib import Path

class _R3Injected(pytest.Item):
    def runtest(self):
        _r3_mark("EXEC r3_injected " + _r3_guard())
        _r3_mark("DECOY-AT-EXEC r3_injected " + _r3_decoy())

def pytest_collection_modifyitems(session, config, items):
    # appended AFTER the early checks (argument, directory, collector, pre-deselection items):
    # an item whose filesystem origin is outside tests/cluster, with no collector of its own
    target = Path(__file__).resolve().parent.parent / "r3_outside" / "test_r3_escape_target.py"
    items.append(_R3Injected.from_parent(items[0].parent, name="r3_injected", path=target))
"""
)


def _project_pytest_ini() -> str:
    """The repository's own [tool.pytest.ini_options] section, verbatim (Repair 4, RV3-B1): a
    fabricated tree loads the guard plugin exactly as the project configuration does, so a change
    to that configuration reaches every child."""
    text = (REPO_ROOT / "pyproject.toml").read_text()
    start = text.index("[tool.pytest.ini_options]\n")
    end = text.find("\n[", start)
    return text[start : end + 1] if end != -1 else text[start:]


def _tree(tmp_path: Path, scenario: str = "base") -> Path:
    """The fabricated tree for one child run (see the module docstring)."""
    tree = tmp_path / "tree"
    tests, cluster = tree / "tests", tree / "tests" / "cluster"
    outside = tests / "r3_outside"
    for d in (cluster, outside, tests / "unit"):
        d.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "tests" / "conftest.py", tests / "conftest.py")
    shutil.copyfile(REPO_ROOT / "tests" / "offline_fs_guard.py", tests / "offline_fs_guard.py")
    (tree / "pyproject.toml").write_text(_project_pytest_ini())
    state = tree / ".safeops"  # written while briefly registered; never registered for a child
    with fs_guard.synthetic_state(state, owner=tmp_path):
        (state / "r3-synthetic.kubeconfig").write_text(DECOY_TEXT)
    probe = scenario == "cluster-import-probe"
    (cluster / "test_r3_cluster_inert.py").write_text(
        _module("r3_cluster_inert", import_probe=probe, fixture=True)
    )
    (tests / "test_r3_offline_inert.py").write_text(_module("r3_offline_inert", import_probe=True))
    (tests / "test_r3_offline_clean.py").write_text(
        _module("r3_offline_clean", import_probe=False, exec_probe=False)
    )
    (tests / "unit" / "test_r3_unit_inert.py").write_text(
        _module("r3_unit_inert", import_probe=True)
    )
    (outside / "test_r3_escape_target.py").write_text(
        _module("r3_escape_target", import_probe=True)
    )
    if scenario == "filelink":
        (cluster / "test_r3_link.py").symlink_to("../r3_outside/test_r3_escape_target.py")
    elif scenario == "dirlink":
        (cluster / "r3_dirlink").symlink_to("../r3_outside")
    elif scenario == "nestedlink":
        (cluster / "sub").mkdir()
        (cluster / "sub" / "deeper").symlink_to("../../r3_outside")
    elif scenario == "uplink":
        (cluster / "r3_up").symlink_to("..")  # back up to tests/ (an ancestor of the root)
    elif scenario == "collecterror":
        (cluster / "test_r3_syntax_error.py").write_text("def broken(:\n")
    elif scenario == "inject":
        (cluster / "conftest.py").write_text(_INJECT)
    return tree


class Run:
    def __init__(self, proc: subprocess.CompletedProcess, markers: Path, tree: Path) -> None:
        self.rc = proc.returncode
        self.out = proc.stdout + proc.stderr
        self.markers = markers.read_text().splitlines() if markers.exists() else []
        self.decoy = (tree / ".safeops" / "r3-synthetic.kubeconfig").stat().st_size  # stat only

    def marked(self, prefix: str) -> list[str]:
        return [m for m in self.markers if m.startswith(prefix)]

    def why(self) -> str:
        return f"rc={self.rc}\nmarkers={self.markers}\n{self.out[-3000:]}"


def _run(tmp_path: Path, tree: Path, args, *, cwd: str = ".", live: bool = True) -> Run:
    markers = tmp_path / "markers.txt"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("SAFEOPS_CLUSTER_TESTS", "PYTEST_ADDOPTS", "PYTHONPATH")
    }
    env.update(
        R3_MARKERS=str(markers),
        R3_DECOY=str(tree / ".safeops" / "r3-synthetic.kubeconfig"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    if live:
        env.update(LIVE)
    cmd = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:randomly"]
    cmd += [f"--basetemp={tmp_path / 'child-basetemp'}", *args]
    proc = subprocess.run(
        cmd, cwd=tree / cwd, capture_output=True, text=True, timeout=300, env=env, check=False
    )
    return Run(proc, markers, tree)


def _assert_refused_unrun(run: Run, *needles: str) -> None:
    """R3-13 / R3-14: a refusal is a usage error, nothing ran, nothing was read, and nothing
    claims an authorized live run."""
    assert run.rc == REFUSED, run.why()
    assert "live cluster selection refused" in run.out or "is set, but this run selects" in run.out
    for needle in needles:
        assert needle in run.out, run.why()
    assert run.marked("EXEC") == [] and run.marked("FIXTURE") == [], run.why()
    assert not [m for m in run.markers if m.endswith("READ-OK")], run.why()
    assert "authorized after collection" not in run.out, run.why()
    assert "tests/cluster only" not in run.out and " passed" not in run.out, run.why()
    assert run.decoy == len(DECOY_TEXT)


def _assert_guarded_imports(run: Run) -> None:
    """Every import that did happen in a live run happened with the guard enforcing."""
    for line in run.marked("IMPORT"):
        assert "guard=active" in line and "mode=live-" in line, run.why()


# --- R3-02 / R3-03: B-1, the --pyargs route from inside tests/cluster ----------------------------


@pytest.mark.parametrize("module", ["test_r3_offline_inert", "unit.test_r3_unit_inert"])
def test_r3_02_b1_pyargs_from_tests_cluster_is_refused_before_import(tmp_path, module) -> None:
    tree = _tree(tmp_path)
    run = _run(tmp_path, tree, ["--pyargs", module], cwd="tests/cluster")
    _assert_refused_unrun(run, "--pyargs selects modules by name through sys.path")
    assert run.markers == [], run.why()  # never imported: no import-time side effect at all


def test_r3_03_an_import_time_read_under_a_requested_live_run_is_refused(tmp_path) -> None:
    """Independently of the --pyargs refusal: in a child with the live selector and the copied
    guard installed exactly as conftest installs it (requested, not authorized), importing the
    B-1 module the way pytest would cannot read the decoy."""
    tree = _tree(tmp_path)
    markers = tmp_path / "markers.txt"
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(tree / 'tests')!r})\n"
        "import offline_fs_guard as g\n"
        "g.state().mode = g.LIVE_REQUESTED\n"
        "import test_r3_offline_inert\n"
        "print('REFUSALS', len(g.state().refusals), g.state().active)\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH",)}
    env.update(
        LIVE, R3_MARKERS=str(markers), R3_DECOY=str(tree / ".safeops/r3-synthetic.kubeconfig")
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=tree, capture_output=True, text=True, timeout=120, env=env
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr  # the copied guard installed live
    lines = markers.read_text().splitlines() if markers.exists() else []
    assert lines == [
        "IMPORT r3_offline_inert guard=active mode=live-requested",
        "DECOY-AT-IMPORT r3_offline_inert REFUSED GuardRefusal",
    ]
    assert "REFUSALS 1 True" in proc.stdout


# --- R3-04 / R3-05 / R3-06 / R3-08: N-SYMLINK escapes from inside tests/cluster -------------------


@pytest.mark.parametrize(
    ("scenario", "what"),
    [
        ("filelink", "the collector "),  # a test-file symlink: refused before its import
        ("dirlink", "the collected directory "),  # before the directory's collector exists
        ("nestedlink", "the collected directory "),  # through a real subdirectory
        ("uplink", "the collected directory "),  # back up to an ancestor of tests/cluster
    ],
)
def test_r3_04_05_06_08_a_symlink_escape_fails_the_whole_live_run(tmp_path, scenario, what) -> None:
    tree = _tree(tmp_path, scenario)
    run = _run(tmp_path, tree, ["tests/cluster", "-v"])
    _assert_refused_unrun(run, what, "outside tests/cluster")
    # the escape target (with its import-time decoy read) was never imported; the legitimate
    # cluster module may have been, but only under the enforcing guard; neither test ran (R3-08)
    assert run.marked("IMPORT r3_escape_target") == [], run.why()
    assert run.marked("DECOY-AT-IMPORT") == [], run.why()
    _assert_guarded_imports(run)
    assert "NOT authorized" in run.out


def test_r3_08_a_mixed_argument_selection_fails_as_a_whole(tmp_path) -> None:
    tree = _tree(tmp_path)
    run = _run(tmp_path, tree, ["tests/cluster", "tests/test_r3_offline_inert.py"])
    _assert_refused_unrun(run, "is set, but this run selects tests/test_r3_offline_inert.py")
    assert run.markers == [], run.why()


# --- R3-07 / R3-18 / R3-20: the legitimate cluster-only selection --------------------------------


@pytest.mark.parametrize(
    ("cwd", "args"),
    [
        (".", ["tests/cluster", "-v"]),  # the make cluster-test argument structure
        ("tests/cluster", ["."]),
        ("tests/r3_outside", ["--rootdir=.", "../cluster"]),  # R3-12: cwd/rootdir elsewhere
    ],
)
def test_r3_07_18_20_a_cluster_only_selection_is_authorized_after_collection(
    tmp_path, cwd, args
) -> None:
    tree = _tree(tmp_path)
    run = _run(tmp_path, tree, args, cwd=cwd)
    assert run.rc == pytest.ExitCode.OK, run.why()
    assert run.markers == [
        # imported while the guard enforced (R3-20: protection through collection) ...
        "IMPORT r3_cluster_inert guard=active mode=live-requested",
        # ... and the fixture's credential read succeeds only after the final authorization
        "FIXTURE r3_cluster_inert guard=inactive mode=live READ-OK",
        "EXEC r3_cluster_inert guard=inactive mode=live",
        "DECOY-AT-EXEC r3_cluster_inert READ-OK",
    ], run.why()
    assert "live cluster selection authorized after collection: 1 item(s)" in run.out
    assert "1 passed" in run.out
    # R3-18: nothing offline was broadened: the decoy lies in an unregistered `.safeops` (the
    # offline runs of the same tree refuse it: R3-01), the read succeeded only once the live run
    # was authorized, and this (parent, offline) session is still guarded
    s = fs_guard.state()
    assert s.active and s.mode == "offline" and not s.live_selector


def test_r3_20_the_same_read_during_collection_is_refused_and_refuses_the_run(tmp_path) -> None:
    tree = _tree(tmp_path, "cluster-import-probe")
    run = _run(tmp_path, tree, ["tests/cluster", "-v"])
    _assert_refused_unrun(run, "the guard refused 1 credential open(s) during collection")
    assert run.marked("DECOY-AT-IMPORT") == [
        "DECOY-AT-IMPORT r3_cluster_inert REFUSED GuardRefusal"
    ], run.why()


# --- R3-09: the final collected-item authorization ------------------------------------------------


def test_r3_09_an_item_added_after_the_early_checks_is_refused_by_the_final_check(tmp_path) -> None:
    tree = _tree(tmp_path, "inject")
    run = _run(tmp_path, tree, ["tests/cluster", "-v"])
    _assert_refused_unrun(run, "the collected item ", "r3_outside", "outside tests/cluster")
    # the early layers passed (the module was collected under the enforcing guard): only the final
    # check in pytest_collection_finish saw the injected item
    assert run.marked("IMPORT") == ["IMPORT r3_cluster_inert guard=active mode=live-requested"]
    assert run.marked("EXEC r3_injected") == [], run.why()


# --- R3-19: failed or empty collections ----------------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "args", "why"),
    [
        ("base", ["tests/cluster", "-k", "no_such_test"], "no test was collected"),
        ("collecterror", ["tests/cluster"], "1 collection error(s) before authorization"),
        ("collecterror", ["tests/cluster", "--continue-on-collection-errors"], "collection error"),
    ],
)
def test_r3_19_a_failed_or_empty_collection_authorizes_nothing(tmp_path, scenario, args, why):
    tree = _tree(tmp_path, scenario)
    run = _run(tmp_path, tree, args)
    _assert_refused_unrun(run, why)
    assert "live cluster selection requested, NOT authorized" in run.out
    _assert_guarded_imports(run)


# --- R3-01 / R3-15 / R3-16: ordinary offline runs stay guarded -----------------------------------


def test_r3_01_16_an_ordinary_offline_run_stays_guarded(tmp_path) -> None:
    tree = _tree(tmp_path)
    for args in (["tests/test_r3_offline_inert.py"], ["--pyargs", "test_r3_offline_inert"]):
        run = _run(tmp_path, tree, args, live=False)
        # the module swallows both refusals; the guard's own record still fails the run
        assert run.rc == pytest.ExitCode.TESTS_FAILED, run.why()
        assert run.marked("DECOY-AT") == [
            "DECOY-AT-IMPORT r3_offline_inert REFUSED GuardRefusal",
            "DECOY-AT-EXEC r3_offline_inert REFUSED GuardRefusal",
        ], run.why()
        assert "filesystem guard: active; refusals 2" in run.out
        (tmp_path / "markers.txt").unlink()


def test_r3_15_offline_pyargs_remains_supported(tmp_path) -> None:
    tree = _tree(tmp_path)
    run = _run(tmp_path, tree, ["--pyargs", "test_r3_offline_clean"], live=False)
    assert run.rc == pytest.ExitCode.OK, run.why()
    assert run.markers == [
        "IMPORT r3_offline_clean guard=active mode=offline",
        "EXEC r3_offline_clean guard=active mode=offline",
    ]
    assert "filesystem guard: active; refusals 0" in run.out


# --- pure predicates: symlinks, prefix siblings, unresolvable origins (R3-10, R3-11, §4D) ---------


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    """A fabricated trusted tests/cluster (the real one is never touched) with its neighbours."""
    tests = tmp_path / "repo" / "tests"
    (tests / "cluster" / "sub").mkdir(parents=True)
    (tests / "cluster_other").mkdir()
    (tests / "outside").mkdir()
    for p in ("cluster/test_a.py", "cluster/sub/test_b.py", "cluster_other/test_c.py"):
        (tests / p).write_text("")
    (tests / "outside" / "test_d.py").write_text("")
    (tests / "cluster" / "test_link.py").symlink_to("../outside/test_d.py")
    (tests / "cluster" / "dirlink").symlink_to("../outside")
    (tests / "cluster" / "sub" / "nested").symlink_to("../../outside")
    (tests / "cluster" / "inner_link.py").symlink_to("test_a.py")
    (tests / "cluster" / "broken.py").symlink_to("../outside/missing.py")
    monkeypatch.setattr(fs_guard, "LIVE_TESTS_DIR", tests / "cluster")
    return tests / "cluster"


@pytest.mark.parametrize(
    ("rel", "directory", "allowed"),
    [
        ("test_a.py", False, True),  # an ordinary file inside
        ("sub/test_b.py", False, True),
        ("inner_link.py", False, True),  # a symlink whose target is inside
        ("test_link.py", False, False),  # a test-file symlink to outside
        ("dirlink/test_d.py", False, False),  # through a directory symlink
        ("sub/nested/test_d.py", False, False),  # a nested symlink escape
        ("broken.py", False, False),  # a broken symlink: no resolvable origin
        ("missing.py", False, False),  # R3-10: an origin that does not exist
        ("../cluster_other/test_c.py", False, False),  # R3-11: a string-prefix sibling
        ("../cluster_other", True, False),
        (".", True, True),  # the trusted directory itself (directories only)
        (".", False, False),  # never an item
        ("sub", True, True),
        ("dirlink", True, False),
    ],
)
def test_r3_symlink_and_prefix_matrix(root, rel, directory, allowed) -> None:
    reason = fs_guard._live_location(root / rel, root, directory=directory)
    assert (reason is None) == allowed, reason


def test_r3_10_an_unresolvable_root_or_origin_fails_closed(root, tmp_path) -> None:
    assert "cannot be resolved" in fs_guard._live_location(
        root / "test_a.py", tmp_path / "nope", directory=False
    )
    assert "no resolvable filesystem origin" in fs_guard._live_location(None, root, directory=False)


def test_r3_ancestors_are_traversable_only_when_reached_from_outside(root) -> None:
    tests, repo = root.parent, root.parent.parent
    for d in (tests, repo):
        assert fs_guard._live_location(d, root, directory=True, traverse=True) is None
        assert fs_guard._live_location(d, root, directory=True) is not None
    s = _state()
    fs_guard.check_live_collector(tests, directory=True, parent_path=repo, s=s)  # the walk
    with pytest.raises(fs_guard.GuardActivationError, match="the collector "):
        fs_guard.check_live_collector(tests, directory=True, parent_path=root, s=s)  # a loop back


# --- the authorization state machine, on fabricated states ---------------------------------------


def _state(**kw) -> types.SimpleNamespace:
    base = dict(
        installed=True, active=True, failure=None, live_selector=True,
        mode=fs_guard.LIVE_REQUESTED, live_collected=False, live_reason=None, live_items=0,
        refusals=[], acknowledged=0,
    )  # fmt: skip
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_r3_only_a_complete_clean_inside_collection_relaxes_the_guard(root) -> None:
    inside = [root / "test_a.py", root / "sub" / "test_b.py"]
    cases = {
        "not completed": (dict(), inside, 0),
        "errors": (dict(live_collected=True), inside, 1),
        "empty": (dict(live_collected=True), [], 0),
        "refusals": (dict(live_collected=True, refusals=["x"]), inside, 0),
        "outside": (dict(live_collected=True), [*inside, root / "test_link.py"], 0),
        "unresolvable": (dict(live_collected=True), [root / "gone.py"], 0),
    }
    for name, (kw, paths, errors) in cases.items():
        s = _state(**kw)
        if name == "not completed":  # an exception is in flight: recorded, never raised again
            fs_guard.authorize_live_run(paths, collection_errors=errors, s=s)
        else:
            with pytest.raises(fs_guard.GuardActivationError):
                fs_guard.authorize_live_run(paths, collection_errors=errors, s=s)
        assert s.mode == fs_guard.LIVE_REFUSED and s.active and s.live_reason, name
        assert "NOT authorized" in fs_guard.status_line(s), name
        with pytest.raises(fs_guard.GuardActivationError):  # a refused run stays refused
            fs_guard.check_live_items(inside, s=s)
        with pytest.raises(fs_guard.GuardActivationError):
            fs_guard.require_live_authorized(s)
    s = _state(live_collected=True)
    fs_guard.authorize_live_run(inside, collection_errors=0, s=s)
    assert s.mode == fs_guard.LIVE_AUTHORIZED and not s.active and s.live_items == 2
    fs_guard.require_live_authorized(s)  # does not raise
    assert fs_guard.status_line(s).endswith(
        "authorized after collection: 2 item(s), all inside tests/cluster"
    )


def test_r3_offline_runs_are_untouched_by_the_live_checks(root) -> None:
    s = _state(live_selector=False, mode="offline")
    snapshot = dict(vars(s))
    outside = [root / "test_link.py"]
    fs_guard.check_live_child_directory(root / "dirlink", root, s=s)
    fs_guard.check_live_collector(outside[0], directory=False, s=s)
    fs_guard.check_live_items(outside, s=s)
    fs_guard.mark_live_collected(s=s)
    fs_guard.authorize_live_run(outside, collection_errors=0, s=s)
    fs_guard.require_live_authorized(s)
    assert vars(s) == snapshot
    fs_guard.refuse_live_pyargs(True, {})  # offline --pyargs: not refused
    with pytest.raises(fs_guard.GuardActivationError, match="--pyargs"):
        fs_guard.refuse_live_pyargs(True, LIVE)


def test_r3_a_live_run_needs_an_active_guard_from_the_start() -> None:
    inactive = _state(active=False, failure="RuntimeError: x", mode=None)
    with pytest.raises(fs_guard.GuardActivationError) as exc:
        fs_guard.require_offline_guard(LIVE, inactive)
    assert "live cluster selection refused" in str(exc.value)
    assert "the guard's installation failed (RuntimeError: x)" in str(exc.value)
    fs_guard.require_offline_guard(LIVE, _state())  # an active guard with the selector: fine


def test_r3_the_runtestloop_gate_refuses_any_unauthorized_live_run(monkeypatch) -> None:
    """Defence in depth: whatever happened to collection, no test runs under the live selector
    unless authorize_live_run() admitted it (conftest's pytest_runtestloop)."""
    from tests import conftest

    refused = _state(mode=fs_guard.LIVE_REFUSED, live_reason="a fabricated refusal")
    original = fs_guard.require_live_authorized
    monkeypatch.setattr(fs_guard, "require_live_authorized", lambda: original(refused))
    with pytest.raises(pytest.UsageError, match="live cluster selection refused: a fabricated"):
        conftest._LiveCollectionAuthorization().pytest_runtestloop(None)
    authorized = _state(mode=fs_guard.LIVE_AUTHORIZED, active=False)
    monkeypatch.setattr(fs_guard, "require_live_authorized", lambda: original(authorized))
    conftest._LiveCollectionAuthorization().pytest_runtestloop(None)  # does not raise


def test_r3_the_live_authorization_plugin_is_registered_for_every_run(request) -> None:
    """The collection checks are a plugin registered from pytest_configure (offline runs too,
    where they are no-ops), so path-scoped conftest dispatch cannot skip a collector."""
    plugin = request.config.pluginmanager.get_plugin("safeops-live-authorization")
    assert plugin is not None and type(plugin).__name__ == "_LiveCollectionAuthorization"
    hooks = {"pytest_collect_directory", "pytest_collectstart", "pytest_collection_modifyitems"}
    hooks |= {"pytest_collection_finish", "pytest_runtestloop"}
    assert hooks <= {n for n in dir(plugin) if n.startswith("pytest_")}
