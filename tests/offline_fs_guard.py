"""Offline filesystem guard for credential files (M14B-3b-2b-1 Repair 1, review finding F-01).

Test infrastructure only. Nothing in `safeops/` imports this module, it adds no command, option,
configuration field or environment switch to SafeOps, and it changes no production rule.

**What it protects.** A *credential file* is any file whose name contains `token` or `kubeconfig`
(case-insensitively) directly inside a directory named `.safeops` (case-insensitively): bootstrap's
three `*.token.json` lifetime-metadata files and the `*.kubeconfig` / `kubeconfig` files that hold
the credentials themselves (decision 0009; config/cluster.yaml). During an offline test run every
attempt to open one is refused BEFORE the operating system is asked (no content is ever returned,
and the guard never reads a protected file to classify it) unless the file's directory is exactly
a synthetic state directory a test registered for itself (`claim_synthetic_state`). This holds
wherever the `.safeops` directory is: the repository's own `.safeops` is refused even when the
whole repository is a disposable clone under a temporary directory, and there is no `/tmp`,
`tmp_path`, pytest basetemp, clone or working-directory exemption.

**How.** `install()` runs from the first lines of tests/conftest.py, before that module (or any
test module) imports SafeOps. It adds a process audit hook for the `open` event (builtin `open`,
`io.open`, `Path.open/read_*/write_*`, `os.open` with a path; absolute, relative and path-like
spellings) and wraps `os.open` so an `os.open(name, dir_fd=fd)` is checked against the directory
`fd` actually names (fcntl F_GETPATH on macOS, /proc/self/fd on Linux; unresolvable → a
credential-like name is refused). Paths are compared by directory identity (device and inode of
the real parent directory), never by string prefix or case-folded text, so a similarly named
sibling, a changed-case spelling, `..` segments or a symlink alias cannot borrow a registration;
a symlinked credential file is refused even inside a registered directory.

**Swallowed refusals still fail.** Every refusal is recorded in this process's guard state. The
per-test fixture in conftest fails the test (at teardown) if any refusal happened during it that
the test did not explicitly observe with `observe_refusals()`, and the session fails if the totals
differ, so application code that catches the PermissionError and carries on cannot hide one.

**Registration.** `claim_synthetic_state(state, owner=tmp_path)` registers exactly one directory:
it must be named `.safeops`, lie strictly inside `owner`, `owner` must be a pytest `tmp_path`
(a direct child of this session's basetemp), and neither may be inside this repository; no path
component may be a symlink. The claim belongs to the current test and expires at its teardown
(normal, failed or erroring); `synthetic_state(...)` is the same as a context manager that ends
earlier. Nested claims of one directory are reference-counted, so an inner exit never removes an
outer claim. A claim outside a running test is refused.

**Scope and limits (an interpreter-level guard, not an operating-system sandbox).** It covers this
Python process: collection, setup, call and teardown. A child `python -m pytest` (the mutation
harness, subprocess canaries) loads conftest and installs its own guard; any other child process,
native code, or a direct `posix.open(name, dir_fd=…)` call that bypasses `os.open` is outside it
(for the latter, the audit hook still sees the bare name, resolved against the working
directory). `stat`/`exists` are not intercepted (they return no content). Also outside it: a
symlink or hardlink with a non-credential name, outside any `.safeops`, that points at a protected
file, and a credential-named file in a subdirectory of a `.safeops` (review note N-R1; no supported
code uses any of these on credential paths). It is not a sandbox: the clone-only rule and an
independent OS-level boundary for mutation runs (N-DOCKER) stay in force.

**Mode, and an inactive guard (M14B-3b-2b-1 Repair 2: F-R1, N-SWITCH).** `SAFEOPS_CLUSTER_TESTS=1`
is the established selector of the live cluster tests that legitimately use the real credentials
(it also disables the cluster guard). The selector is honored only for the run it was meant for:
`decide_mode()` (called from conftest's `pytest_configure`, before anything is collected) accepts it
only when every selected path is under `tests/cluster` (`make cluster-test`); with any other
selection it refuses the run as an inherited live selector on an offline entry point. Without the
selector the run is offline, and the guard must be active: an inactive guard refuses the run at this
module's import (conftest imports it before SafeOps) and again in `decide_mode()`, with the cause
the guard actually recorded (never installed, installation failed, or unknown); guard inactivity is
never read as live mode.

**Live mode is authorized by what pytest collected, not by its arguments (Repair 3: B-1,
N-SYMLINK).** The selector only REQUESTS live mode. The guard is installed and enforcing in a live
run too, from conftest's import through discovery, conftest and test-module imports and
collection; argument strings are never authorization (`--pyargs` resolves module names through
`sys.path`, and a directory walk follows symlinks). With the selector, `decide_mode()` also refuses
`--pyargs`, and conftest then checks pytest's own collection: a child directory of tests/cluster
before its collector (or conftest) exists, every collector before it collects (before any test
module is imported), every collected item before deselection, and finally every item that would
run. Each must resolve (`realpath`, strict) to a file or directory whose real ancestry contains the
trusted directory `LIVE_TESTS_DIR` (this module's own repository's tests/cluster; compared by
device and inode, never by string, cwd, rootdir or argument). Only `authorize_live_run()`, after
that final check passed for a non-empty, error-free, completed collection during which the guard
refused nothing, relaxes the guard (`mode == "live"`), before any fixture or test body runs. Any
refusal fails the whole run (pytest usage error, exit 4) with the guard still enforcing; nothing is
deselected or skipped. The hook is never removed: relaxation is a state the checks consult.
This confines a live run to tests/cluster by the filesystem origin of what pytest collected; it is
not a defence against a malicious plugin or code that replaces this module.

**Installed as a pytest plugin, independent of conftest discovery (Repair 4: RV3-B1).** This module
is the pytest plugin `offline_fs_guard` (PLUGIN_NAME). The project configuration loads it
(pyproject.toml `[tool.pytest.ini_options]`: `pythonpath = ["tests"]` makes it importable when
pytest processes `-p`, and `addopts` holds `-p offline_fs_guard`), and `make test` requests it
again explicitly, so the standard target loads it even if configuration addopts are replaced. pytest
imports `-p` plugins before any conftest, so the guard is installed and enforcing before
tests/conftest.py (or anything else) is imported, whether or not a conftest is ever loaded. Exactly
one module object may own the guard: the first copy records itself on `sys` and a second copy of
this module (under any name) refuses at its import; tests/conftest.py's `import offline_fs_guard`
returns the registered plugin module itself. The three required components then check each other
from pytest's own plugin-manager state, never a marker: this plugin refuses (exit 4) at configure,
collection and the test loop unless tests/conftest.py (identified by file identity, using this very
module object) and its `safeops-live-authorization` plugin (LIVE_PLUGIN_NAME, an instance of that
conftest's class) are registered and the guard state is determinate; conftest refuses unless this
module is the registered `offline_fs_guard` plugin and its authorization plugin actually registered;
the authorization plugin refuses at session start, the final collection check and the test loop on
the same conditions. Every refusal happens before any test module is imported or any test body
runs. `--noconftest` (on the command line or in PYTEST_ADDOPTS) and `--confcutdir` below tests/
therefore refuse the run instead of running it unguarded. Outside this guarantee, by owner ruling:
deliberate overrides that disable the project plugins (`-o addopts=`, `-c` with a replacement
configuration, `-p no:offline_fs_guard`, `-p no:safeops-live-authorization`); for that class the
clone-only rule and the HIST-3 credential regeneration requirement are the controls.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

STATE_DIR_NAME = ".safeops"
CREDENTIAL_MARKERS = ("token", "kubeconfig")
REPO_ROOT = Path(__file__).resolve().parent.parent
_STATE_ATTR = "_safeops_offline_fs_guard_state"  # one guard per process, however often imported
_MODULE_ATTR = (
    "_safeops_offline_fs_guard_module"  # Repair 4: the one module object owning the guard
)
PLUGIN_NAME = (
    "offline_fs_guard"  # Repair 4: this module, as the pytest plugin `-p offline_fs_guard`
)
LIVE_PLUGIN_NAME = "safeops-live-authorization"  # tests/conftest.py's collection authorization
CONFTEST_PATH = Path(__file__).resolve().parent / "conftest.py"  # the required conftest
_SELF = sys.modules.get(__name__)  # this module object (in sys.modules while a normal import runs)


class GuardActivationError(pytest.UsageError, RuntimeError):
    """The run cannot proceed: offline without an active guard, an inherited live selector, a
    live selection whose collection is not confined to tests/cluster, or (Repair 4) a required test
    component missing or indeterminate. A pytest usage error: wherever it is raised (this module's
    import as a `-p` plugin, conftest, a hook), pytest stops with exit 4 before any test runs."""


class GuardRefusal(PermissionError):
    """An offline test tried to open a credential file outside a registered synthetic root."""


@dataclass
class _Claim:
    identity: tuple[int, int]  # (st_dev, st_ino) of the registered directory
    path: str
    test: str
    count: int = 1


@dataclass
class _State:
    installed: bool = False
    active: bool = False
    preloaded: tuple[str, ...] = ()
    failure: str | None = None  # why install() could not activate the guard (Repair 2, F-R1)
    live_selector: bool = False  # SAFEOPS_CLUSTER_TESTS=1 when install() ran (a request only)
    # "offline"; or "live-requested" -> "live" (authorize_live_run only) / "live-refused"
    mode: str | None = None
    live_collected: bool = False  # every collection-modifying hook completed (Repair 3)
    live_reason: str | None = None  # why live authorization was refused
    live_items: int = 0  # the items the final live authorization admitted
    hook_installs: int = 0  # Repair 4: audit-hook installations in this process (exactly 1)
    component_refused: str | None = None  # Repair 4: the first component refusal, kept
    refusals: list[str] = field(default_factory=list)
    acknowledged: int = 0
    claims: list[_Claim] = field(default_factory=list)
    current_test: str | None = None
    basetemp: object = None  # a zero-argument callable returning pytest's basetemp
    lock: threading.RLock = field(default_factory=threading.RLock)


def state() -> _State:
    s = getattr(sys, _STATE_ATTR, None)
    if s is None:
        s = _State()
        setattr(sys, _STATE_ATTR, s)
    return s


_busy = threading.local()


def _is_state_dir_name(name: str) -> bool:
    return name.casefold() == STATE_DIR_NAME


def _is_credential_name(name: str) -> bool:
    n = name.casefold()
    return any(m in n for m in CREDENTIAL_MARKERS)


def _identity(directory: str) -> tuple[int, int] | None:
    try:
        st = os.stat(directory)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _registered(directory: str) -> bool:
    ident = _identity(directory)
    return ident is not None and any(c.identity == ident for c in state().claims)


def _decide(path: str) -> str | None:
    """None if the open may proceed; otherwise the reason it is refused. Never opens `path`."""
    lit = os.path.abspath(path)  # normalizes `..` and relative spellings against the cwd
    lit_parent, name = os.path.split(lit)
    if not _is_credential_name(name):
        return None
    real_parent = os.path.realpath(lit_parent)  # resolves directory symlinks (lstat only)
    if not (
        _is_state_dir_name(os.path.basename(lit_parent))
        or _is_state_dir_name(os.path.basename(real_parent))
    ):
        return None
    if not _registered(real_parent):
        return "a credential file outside every registered synthetic state directory"
    if os.path.islink(os.path.join(real_parent, name)):  # inside a synthetic directory: lstat
        return "a symlinked credential file (a symlink can never borrow a registration)"
    return None


def _refuse(op: str, path: str, reason: str) -> None:
    s = state()
    entry = f"{op} {path} ({reason}) in {s.current_test or '<no test: collection or session>'}"
    with s.lock:
        s.refusals.append(entry)
    raise GuardRefusal(f"offline filesystem guard refused {op} of {path}: {reason}")


def _relaxed() -> bool:
    """True only after authorize_live_run() admitted this live run's final collection."""
    s = state()
    return getattr(s, "live_selector", False) and getattr(s, "mode", None) == LIVE_AUTHORIZED


def _check(op: str, raw: object) -> None:
    if getattr(_busy, "on", False) or _relaxed():
        return
    try:
        path = os.fsdecode(raw)  # str, bytes or os.PathLike; an int descriptor is not a path
    except TypeError:
        return
    _busy.on = True
    try:
        reason = _decide(path)
    finally:
        _busy.on = False
    if reason is not None:
        _refuse(op, path, reason)


def _hook(event: str, args: tuple) -> None:
    if event == "open" and args and isinstance(args[0], str | bytes | os.PathLike):
        _check("open", args[0])


def _dir_fd_path(fd: int) -> str | None:
    try:
        import fcntl

        if hasattr(fcntl, "F_GETPATH"):
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
            return raw.split(b"\0", 1)[0].decode()
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def _wrap_os_open(real):
    def os_open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None and not getattr(_busy, "on", False) and not _relaxed():
            try:
                name = os.fsdecode(path)
            except TypeError:
                name = None
            if name is not None and not os.path.isabs(name):
                base = _dir_fd_path(dir_fd)
                if base is not None:
                    _check("os.open(dir_fd)", os.path.join(base, name))
                elif _is_credential_name(os.path.basename(name)):
                    _refuse("os.open(dir_fd)", name, "an unresolvable directory descriptor")
        return real(path, flags, mode, dir_fd=dir_fd)

    os_open.__wrapped__ = real
    os_open.__doc__ = real.__doc__
    return os_open


def install() -> _State:
    """Install once per process, before SafeOps is imported. Idempotent."""
    s = state()
    if s.installed:
        return s
    s.installed = True
    s.preloaded = tuple(m for m in sys.modules if m == "safeops" or m.startswith("safeops."))
    # Repair 3: the selector only requests live mode; the guard is installed and enforcing anyway,
    # until authorize_live_run() admits the collected tests/cluster items.
    s.live_selector = os.environ.get(LIVE_SELECTOR) == "1"
    try:
        sys.addaudithook(_hook)
        s.hook_installs += 1
        wrapped = _wrap_os_open(os.open)
        native = getattr(sys.modules.get(os.name), "open", None)  # posix.open: the real primitive
        if os.open in os.supports_dir_fd or native in os.supports_dir_fd:
            os.supports_dir_fd.add(wrapped)  # keep `os.open in os.supports_dir_fd` true
        os.open = wrapped
    except Exception as exc:  # recorded, then the offline run is refused (require_offline_guard)
        s.failure = f"{type(exc).__name__}: {exc}"
        return s
    s.active = True
    return s


# --- mode and activation (Repair 2: F-R1, N-SWITCH) ---------------------------------------------

LIVE_SELECTOR = "SAFEOPS_CLUSTER_TESTS"
LIVE_TESTS_DIR = REPO_ROOT / "tests" / "cluster"  # the only selection the live selector may run
LIVE_REQUESTED = "live-requested"  # selector + tests/cluster arguments: requested, not authorized
LIVE_REFUSED = "live-refused"  # a live-mode check refused the run; the guard keeps enforcing
LIVE_AUTHORIZED = "live"  # set only by authorize_live_run(); the one relaxed state


def inactive_reason(s=None) -> str | None:
    """None if the guard is active; otherwise the cause the guard itself recorded."""
    s = state() if s is None else s
    if s.active:
        return None
    if not s.installed:
        return "the mandatory offline guard was never installed"
    if getattr(s, "failure", None):
        return f"the guard's installation failed ({s.failure})"
    if getattr(s, "live_selector", False):
        if getattr(s, "mode", None) == LIVE_AUTHORIZED:
            return (
                "explicit live cluster selection: SAFEOPS_CLUSTER_TESTS=1 with tests/cluster only"
            )
        return (
            "an unknown cause left the guard inactive"
            " (installed with the live selector, no installation error, not authorized)"
        )
    return (
        "the guard is inactive for an unknown reason"
        " (installed, no installation error recorded, no live selector)"
    )


def _offline_refusal(reason: str) -> str:
    return (
        f"offline test run refused: the mandatory offline filesystem guard is not active: {reason}."
        " Offline tests never run unguarded."
    )


def _live_refusal(reason: str) -> str:
    return (
        f"live cluster selection refused: {reason}. SAFEOPS_CLUSTER_TESTS=1 is honored only when"
        " everything pytest collects resolves inside tests/cluster (make cluster-test); the"
        " filesystem guard stayed active and no test ran."
    )


def require_offline_guard(environ=None, s=None) -> None:
    """Runs at this module's import, so before conftest imports SafeOps. An inactive guard refuses
    the run here: offline, and also with the live selector (Repair 3: a live run is guarded until
    its collection is authorized); which selection the selector may run waits for decide_mode."""
    environ = os.environ if environ is None else environ
    reason = inactive_reason(s)
    if reason is None:
        return
    if environ.get(LIVE_SELECTOR) == "1":
        raise GuardActivationError(_live_refusal(f"the filesystem guard is not active: {reason}"))
    raise GuardActivationError(_offline_refusal(reason))


def _selects_live_tests(arg: str, invocation_dir) -> bool:
    """True only when `arg` (a path or node id) names tests/cluster or something inside it, by the
    resolved path, never by string prefix."""
    path = str(arg).split("::", 1)[0]
    if not path:
        return False
    p = Path(path)
    if not p.is_absolute():
        p = Path(invocation_dir) / p
    return _inside(Path(os.path.realpath(p)), Path(os.path.realpath(LIVE_TESTS_DIR)))


def refuse_live_pyargs(pyargs: bool, environ) -> None:
    """Repair 3, B-1: with the live selector, --pyargs is refused before pytest resolves (and, for
    dotted names, imports) anything: module names resolve through sys.path, never as the
    tests/cluster paths decide_mode() checks. Offline --pyargs is unaffected."""
    if pyargs and environ.get(LIVE_SELECTOR) == "1":
        raise GuardActivationError(
            _live_refusal(
                "--pyargs selects modules by name through sys.path, so the selection is not a"
                " tests/cluster path; run `pytest tests/cluster` without --pyargs"
            )
        )


def decide_mode(args, invocation_dir, environ, s) -> str:
    """The run's intended mode, from its own selection: "live" (requested only: conftest records
    LIVE_REQUESTED, and the collection decides) or "offline". Raises GuardActivationError for an
    inherited live selector or an inactive offline guard. Changes nothing (conftest records the
    result)."""
    if environ.get(LIVE_SELECTOR) == "1":
        args = [str(a) for a in args]
        outside = [a for a in args if not _selects_live_tests(a, invocation_dir)]
        if not args or outside:
            raise GuardActivationError(
                "offline test run refused: SAFEOPS_CLUSTER_TESTS=1 (the live cluster selector) is"
                f" set, but this run selects {', '.join(outside) or 'the default test paths'}; the"
                " selector is honored only when every selected path is under tests/cluster"
                " (make cluster-test). An inherited selector would disable the offline guards:"
                " unset SAFEOPS_CLUSTER_TESTS to run offline tests."
            )
        return "live"
    reason = inactive_reason(s)
    if reason is not None:
        raise GuardActivationError(_offline_refusal(reason))
    return "offline"


# --- live authorization from the actual collection (Repair 3: B-1, N-SYMLINK) -------------------


def _resolved(path) -> str | None:
    """The real path of an existing filesystem origin, or None (fail closed)."""
    try:
        return os.path.realpath(os.fspath(path), strict=True)
    except (OSError, TypeError, ValueError):
        return None


def _ancestry_contains(real: str, ident: tuple[int, int]) -> bool:
    """True when a proper ancestor directory of the resolved `real` IS the directory `ident`
    (device and inode); `real` itself is never compared."""
    p = os.path.dirname(real)
    while True:
        if _identity(p) == ident:
            return True
        parent = os.path.dirname(p)
        if parent == p:
            return False
        p = parent


def _live_location(path, root, *, directory: bool, traverse: bool = False) -> str | None:
    """None when the collected node at `path` may be part of a live run whose trusted directory is
    `root`; otherwise why not. Files and items must resolve strictly inside `root`; a directory may
    also be `root` itself and, with `traverse`, an ancestor the walk to `root` passes through."""
    real_root = _resolved(root)
    root_ident = _identity(real_root) if real_root is not None else None
    if root_ident is None:
        return f"the trusted directory {root} cannot be resolved"
    real = _resolved(path)
    if real is None:
        return f"{path} has no resolvable filesystem origin"
    if _ancestry_contains(real, root_ident):
        return None
    if directory:
        ident = _identity(real)
        if ident == root_ident:
            return None
        if traverse and ident is not None and _ancestry_contains(real_root, ident):
            return None
    return f"{path} resolves to {real}, outside tests/cluster ({real_root})"


def _refuse_live(s, reason: str) -> None:
    s.mode = LIVE_REFUSED
    s.live_reason = reason
    raise GuardActivationError(_live_refusal(reason))


def _live_requested(s) -> bool:
    """True while a live run still awaits authorization. A run already refused stays refused:
    every later check raises again (pytest may turn a refusal inside a directory walk into a
    collection error and continue; nothing further may then be collected or imported)."""
    if not getattr(s, "live_selector", False):
        return False
    mode = getattr(s, "mode", None)
    if mode == LIVE_REFUSED:
        raise GuardActivationError(_live_refusal(getattr(s, "live_reason", None) or "refused"))
    return mode == LIVE_REQUESTED


def check_live_child_directory(path, parent_path, s=None) -> None:
    """pytest_collect_directory: before a child directory of tests/cluster (or of a directory
    inside it) gets a collector, so before its conftest.py could be imported."""
    s = state() if s is None else s
    if not _live_requested(s):
        return
    if _live_location(parent_path, LIVE_TESTS_DIR, directory=True) is not None:
        return  # an ancestor's other children: pytest prunes them, they are never collected
    reason = _live_location(path, LIVE_TESTS_DIR, directory=True)
    if reason is not None:
        _refuse_live(s, f"the collected directory {reason}")


def check_live_collector(path, *, directory: bool, parent_path=None, s=None) -> None:
    """pytest_collectstart: before a collector collects (a module collector imports its module).
    An ancestor of tests/cluster is traversable only when reached from outside tests/cluster (a
    symlink inside it that points back up is refused)."""
    s = state() if s is None else s
    if not _live_requested(s):
        return
    traverse = directory and (
        parent_path is None
        or _live_location(parent_path, LIVE_TESTS_DIR, directory=True) is not None
    )
    reason = _live_location(path, LIVE_TESTS_DIR, directory=directory, traverse=traverse)
    if reason is not None:
        _refuse_live(s, f"the collector {reason}")


def check_live_items(paths, s=None) -> None:
    """Every collected item, before any deselection: an unauthorized one fails the whole run."""
    s = state() if s is None else s
    if not _live_requested(s):
        return
    for path in paths:
        reason = _live_location(path, LIVE_TESTS_DIR, directory=False)
        if reason is not None:
            _refuse_live(s, f"the collected item {reason}")


def mark_live_collected(s=None) -> None:
    """Every pytest_collection_modifyitems implementation completed (no exception)."""
    s = state() if s is None else s
    if _live_requested(s):
        s.live_collected = True


def authorize_live_run(paths, *, collection_errors: int, s=None) -> None:
    """pytest_collection_finish: the FINAL check of the items that would run, and the only
    transition that relaxes the guard. Collection that did not complete (an exception in flight)
    leaves the run refused without raising again; everything else that fails raises."""
    s = state() if s is None else s
    if getattr(s, "mode", None) == LIVE_REFUSED:
        return  # already refused (and raised); the run fails with that refusal
    if not _live_requested(s):
        return
    if not getattr(s, "live_collected", False):
        s.mode, s.live_reason = LIVE_REFUSED, "collection did not complete"
        return
    paths = list(paths)
    if collection_errors:
        _refuse_live(s, f"{collection_errors} collection error(s) before authorization")
    if not paths:
        _refuse_live(s, "no test was collected (an empty selection authorizes nothing)")
    if s.refusals:
        _refuse_live(s, f"the guard refused {len(s.refusals)} credential open(s) during collection")
    for path in paths:
        reason = _live_location(path, LIVE_TESTS_DIR, directory=False)
        if reason is not None:
            _refuse_live(s, f"the collected item {reason}")
    s.live_items = len(paths)
    s.mode = LIVE_AUTHORIZED
    s.active = False  # relaxed for this live run's own tests/cluster items only


def require_live_authorized(s=None) -> None:
    """pytest_runtestloop: no test runs under the live selector unless authorized."""
    s = state() if s is None else s
    if getattr(s, "live_selector", False) and getattr(s, "mode", None) != LIVE_AUTHORIZED:
        _refuse_live(s, getattr(s, "live_reason", None) or "the collection was never authorized")


def status_line(s=None) -> str:
    """The terminal-summary line: the actual state and, when inactive, the recorded cause."""
    s = state() if s is None else s
    status = "active" if s.active else f"INACTIVE ({inactive_reason(s)})"
    line = (
        f"filesystem guard: {status}; refusals {len(s.refusals)}, observed by canaries"
        f" {s.acknowledged}, unobserved {len(s.refusals) - s.acknowledged}"
    )
    mode = getattr(s, "mode", None)
    if mode in (LIVE_REQUESTED, LIVE_REFUSED):
        why = getattr(s, "live_reason", None) or "collection never authorized"
        line += f"; live cluster selection requested, NOT authorized ({why})"
    elif mode == LIVE_AUTHORIZED and getattr(s, "live_selector", False):
        line += (
            f"; live cluster selection authorized after collection:"
            f" {getattr(s, 'live_items', 0)} item(s), all inside tests/cluster"
        )
    return line


# --- one module object; the required components check each other (Repair 4: RV3-B1) ------------

OFFLINE = "offline"
_MODES = (OFFLINE, LIVE_REQUESTED, LIVE_REFUSED, LIVE_AUTHORIZED)


def claim_module(module=None) -> None:
    """Runs at this module's import, before install(): the first module object records itself as
    the guard's owner; any other copy of this module (another name, a reload from the file) refuses,
    so exactly one module object holds the guard's functions, state and audit hook."""
    if module is None:
        module = _SELF
        if module is None or vars(module) is not globals():  # executed without a module entry
            raise GuardActivationError(
                "offline test run refused: the offline filesystem guard was executed without being"
                " imported as a module; exactly one imported module object may own the guard"
            )
    owner = getattr(sys, _MODULE_ATTR, None)
    if owner is None:
        setattr(sys, _MODULE_ATTR, module)
        return
    if owner is not module:
        raise GuardActivationError(
            f"offline test run refused: a second copy of the offline filesystem guard module was"
            f" imported (as {getattr(module, '__name__', '?')!r}; the guard is owned by"
            f" {getattr(owner, '__name__', '?')!r}); exactly one module object may own the guard"
        )


def _is_required_conftest(plugin) -> bool:
    """True for the module object pytest registered from CONFTEST_PATH (by file identity)."""
    raw = getattr(plugin, "__file__", None)
    if not raw or getattr(plugin, "__name__", None) is None:
        return False
    ident = _identity(os.path.realpath(raw))
    return ident is not None and ident == _identity(str(CONFTEST_PATH))


def component_problem(pluginmanager, s=None) -> str | None:
    """None when every required component is present and determinate, from pytest's own plugin
    manager and this process's guard state; otherwise what is missing. Fails closed: anything that
    cannot be established is a problem."""
    s = state() if s is None else s
    if getattr(sys, _MODULE_ATTR, None) is not _SELF:
        return "the module object that owns the guard is not this plugin's module"
    try:
        guard_plugin = pluginmanager.get_plugin(PLUGIN_NAME)
        live_plugin = pluginmanager.get_plugin(LIVE_PLUGIN_NAME)
        conftests = [p for p in pluginmanager.get_plugins() if _is_required_conftest(p)]
    except Exception as exc:  # an unreadable plugin manager is indeterminate
        return f"pytest's plugin registry cannot be read ({type(exc).__name__}: {exc})"
    if guard_plugin is not _SELF:
        return f"the guard plugin {PLUGIN_NAME!r} is not registered as this guard module"
    installs = getattr(s, "hook_installs", None)
    if not getattr(s, "installed", False) or getattr(s, "failure", None) or installs != 1:
        return (
            "the guard's installation is indeterminate (installed="
            f"{getattr(s, 'installed', None)}, audit-hook installations={installs},"
            f" failure={getattr(s, 'failure', None)})"
        )
    if len(conftests) != 1:
        return (
            f"the required conftest {CONFTEST_PATH} is not loaded"
            if not conftests
            else f"the required conftest is registered {len(conftests)} times"
        )
    [conftest] = conftests
    if getattr(conftest, "fs_guard", None) is not _SELF:
        return "tests/conftest.py does not use this guard module object"
    authorization = getattr(conftest, "_LiveCollectionAuthorization", None)
    if live_plugin is None or authorization is None or type(live_plugin) is not authorization:
        return f"the live-authorization plugin {LIVE_PLUGIN_NAME!r} is not registered"
    mode, selector = getattr(s, "mode", None), getattr(s, "live_selector", None)
    if mode not in _MODES or not isinstance(selector, bool):
        return f"the guard's mode is indeterminate (mode={mode!r}, live selector={selector!r})"
    if (mode == OFFLINE) == selector:
        return f"the guard's mode {mode!r} contradicts the live selector ({selector})"
    if mode == OFFLINE and not getattr(s, "active", False):
        return "offline mode with an inactive guard"
    return None


def component_refusal(problem: str, where: str) -> str:
    return (
        f"test run refused at {where}: a required test component is missing or indeterminate:"
        f" {problem}. The offline filesystem guard plugin ({PLUGIN_NAME}), tests/conftest.py and"
        f" its {LIVE_PLUGIN_NAME} plugin must all load (the project configuration and `make test`"
        " load them); no test ran."
    )


def require_components(pluginmanager, where: str, s=None) -> None:
    """Raise unless every component is present and determinate. The first refusal is kept: pytest
    runs pytest_collection_finish in a `finally`, so a later check may replace an earlier refusal
    in flight; every later check then reports the first one (where it actually happened)."""
    s = state() if s is None else s
    first = getattr(s, "component_refused", None)
    problem = component_problem(pluginmanager, s)
    if first is None and problem is None:
        return
    if first is None:
        first = component_refusal(problem, where)
        s.component_refused = first
    raise GuardActivationError(first)


# This module's own pytest hooks (it is the `offline_fs_guard` plugin). trylast: after conftest's
# pytest_configure has decided the mode and registered the authorization plugin.


@pytest.hookimpl(trylast=True)
def pytest_configure(config) -> None:
    require_components(config.pluginmanager, "configure (guard plugin)")


@pytest.hookimpl(tryfirst=True)
def pytest_collection(session) -> None:
    require_components(session.config.pluginmanager, "collection start (guard plugin)")


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session) -> None:
    require_components(session.config.pluginmanager, "the test loop (guard plugin)")


# --- per-test lifecycle (driven by tests/conftest.py) -------------------------------------------


def begin_test(nodeid: str) -> tuple[int, int]:
    s = state()
    with s.lock:
        s.current_test = nodeid
        return len(s.refusals), s.acknowledged


def end_test(nodeid: str, mark: tuple[int, int]) -> list[str]:
    """Expire every claim (this test's own, and report any other test's as a leak); return the
    refusals during this test that it did not observe, and the leaks."""
    s = state()
    with s.lock:
        leaked = [c.path for c in s.claims if c.test != nodeid]
        s.claims = []
        during = list(s.refusals[mark[0] :])
        unobserved = len(during) - (s.acknowledged - mark[1])
        s.current_test = None
    out = [f"refused (not observed by the test): {p}" for p in during] if unobserved else []
    out += [f"claim leaked from another test: {p}" for p in leaked]
    return out


def unobserved_total() -> int:
    s = state()
    return len(s.refusals) - s.acknowledged


@dataclass
class Observed:
    refusals: list[str] = field(default_factory=list)


@contextlib.contextmanager
def observe_refusals() -> Iterator[Observed]:
    """Collect the refusals made inside the block, so the test can ASSERT on them (a canary
    expects some; a mutant-killing test expects none). Observed refusals are acknowledged, so
    the per-test check does not fail the test a second time; the test's own assertion decides."""
    s = state()
    seen = Observed()
    with s.lock:
        start = len(s.refusals)
    try:
        yield seen
    finally:
        with s.lock:
            seen.refusals = list(s.refusals[start:])
            s.acknowledged += len(seen.refusals)


# --- registration ------------------------------------------------------------------------------


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


def _has_symlink(path: Path, stop: Path) -> bool:
    p = path
    while True:
        if p.is_symlink():
            return True
        if p == stop or p.parent == p:
            return False
        p = p.parent


def claim_synthetic_state(state_dir: Path, *, owner: Path) -> Path:
    """Register exactly `state_dir` (created if absent) for the current test; see the module
    docstring for the conditions. Returns it. Raises ValueError when they don't hold."""
    s = state()
    if s.current_test is None:
        raise ValueError("a synthetic state directory can only be claimed inside a running test")
    if not callable(s.basetemp):
        raise ValueError("the offline guard has no pytest basetemp to bound claims")
    state_dir, owner = Path(state_dir), Path(owner)
    if not (state_dir.is_absolute() and owner.is_absolute()):
        raise ValueError("claims take absolute paths")
    if state_dir.name != STATE_DIR_NAME:
        raise ValueError(f"only a directory named exactly {STATE_DIR_NAME} can be claimed")
    if os.path.normpath(state_dir) != str(state_dir) or os.path.normpath(owner) != str(owner):
        raise ValueError("claims take normalized paths")
    basetemp = Path(os.path.realpath(s.basetemp()))
    if Path(os.path.realpath(owner)) != owner or owner.parent != basetemp:
        raise ValueError("the owner must be this session's pytest tmp_path (basetemp/<test>)")
    if state_dir == owner or not _inside(state_dir, owner):
        raise ValueError("the claimed directory must lie strictly inside its owner tmp_path")
    repo = Path(os.path.realpath(REPO_ROOT))
    if _inside(owner, repo) or _inside(repo, owner):
        raise ValueError("a directory inside (or containing) the repository cannot be claimed")
    if _has_symlink(state_dir, owner):
        raise ValueError("no component of a claimed directory may be a symlink")
    state_dir.mkdir(parents=True, exist_ok=True)
    if state_dir.is_symlink() or not state_dir.is_dir():
        raise ValueError("the claimed path is not a real directory")
    ident = _identity(str(state_dir))
    if ident is None:  # pragma: no cover - created just above
        raise ValueError("the claimed directory cannot be identified")
    with s.lock:
        for c in s.claims:
            if c.identity == ident:
                if c.test != s.current_test:
                    raise ValueError("that directory is already claimed by another test")
                c.count += 1
                return state_dir
        s.claims.append(_Claim(ident, str(state_dir), s.current_test))
    return state_dir


def release_synthetic_state(state_dir: Path) -> None:
    s = state()
    ident = _identity(str(state_dir))
    with s.lock:
        for c in list(s.claims):
            if c.identity == ident and c.test == s.current_test:
                c.count -= 1
                if c.count == 0:
                    s.claims.remove(c)
                return
    raise ValueError("no claim of that directory is held by this test")


@contextlib.contextmanager
def synthetic_state(state_dir: Path, *, owner: Path) -> Iterator[Path]:
    """`claim_synthetic_state` for the duration of the block only (released on any exit)."""
    path = claim_synthetic_state(state_dir, owner=owner)
    try:
        yield path
    finally:
        release_synthetic_state(path)


def claimed_paths() -> list[str]:
    return [c.path for c in state().claims]


claim_module()  # Repair 4: exactly one module object owns the guard (a second copy refuses here)
install()  # on import: pytest imports this `-p` plugin before any conftest, so before SafeOps
require_offline_guard()  # F-R1: an inactive offline guard stops the run here, before SafeOps
