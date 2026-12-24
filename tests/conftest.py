"""Shared offline fakes. No test here ever touches a cluster."""

# ruff: noqa: E402 - the guard's activation is re-checked (Repair 4) before SafeOps is imported

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import offline_fs_guard as fs_guard  # the registered `-p offline_fs_guard` plugin module (Repair 4)
import pytest

# Repair 4: the guard was installed when pytest imported its plugin (before any conftest); its
# import-time activation check ran then, so it is repeated here, before SafeOps is imported.
fs_guard.require_offline_guard()

from safeops.environment.manager import CleanStateResult, SettledSnapshot
from safeops.environment.snapshot import Snapshot
from safeops.environment.workload import SteadyState, WindowMeasurement, load_workload_settings
from safeops.experiment.records import RunRecordWriter
from safeops.faults.attribution import InjectionEvidence
from safeops.faults.injector import (
    FaultBackendRef,
    FaultVerification,
    InjectedFault,
    SymptomObservation,
)
from safeops.faults.spec import load_fault_spec
from safeops.verify.effectiveness import EffectivenessVerifier

FIXED_TIME = datetime(2026, 11, 19, 18, 0, 0, tzinfo=UTC)

REPO_RUNS_DIR = Path(__file__).resolve().parent.parent / "data" / "runs"
REPO_AUDIT_DIR = Path(__file__).resolve().parent.parent / "data" / "executor_audit"
REPO_STATE_DIR = Path(__file__).resolve().parent.parent / ".safeops"


def scratch_cluster_config(state: Path):
    """The real cluster config with every local path (all of cluster._PATH_KEYS) moved into
    `state`, so code under test that writes or removes local state never touches the real
    .safeops/ (found at Milestone 6: a fixture that missed the new reader paths let offline
    teardown tests delete the real reader credential)."""
    import dataclasses

    from safeops.cluster import _PATH_KEYS, load_cluster_config

    real = load_cluster_config()
    return dataclasses.replace(real, **{k: state / getattr(real, k).name for k in _PATH_KEYS})


@pytest.fixture(autouse=True)
def _offline_filesystem_guard(request):
    """No offline test may open a credential file (`*token*`, `*kubeconfig*` in any `.safeops`
    directory) outside a synthetic state directory it registered for itself (M14B-3b-2b-1 Repair 1,
    F-01; tests/offline_fs_guard.py). The open is refused before the OS is asked; this fixture
    then fails the test even if application code swallowed the refusal, and expires every claim
    the test made (normal, failed or erroring tests alike). Defined first: set up first, torn
    down last."""
    mark = fs_guard.begin_test(request.node.nodeid)
    yield
    problems = fs_guard.end_test(request.node.nodeid, mark)
    if problems:
        pytest.fail("offline filesystem guard: " + "; ".join(problems), pytrace=False)


@pytest.fixture
def synthetic_state(tmp_path) -> Path:
    """`tmp_path/.safeops`, registered with the offline filesystem guard for this test only: the
    one place this test may create or read credential and token-metadata files."""
    return fs_guard.claim_synthetic_state(tmp_path / ".safeops", owner=tmp_path)


def _state_listing() -> dict:
    if not REPO_STATE_DIR.exists():
        return {}
    return {
        str(p.relative_to(REPO_STATE_DIR)): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in REPO_STATE_DIR.rglob("*")
        if p.is_file()
    }


@pytest.fixture(autouse=True)
def _never_touch_the_real_local_state():
    """No offline test may create, change or remove anything in the real .safeops/ (the
    cluster's credentials and ownership record). Live tests (tests/cluster) are exempt:
    the quarantine test rebuilds the cluster for real."""
    import os

    if os.environ.get("SAFEOPS_CLUSTER_TESTS") == "1":
        yield
        return
    before = _state_listing()
    yield
    assert _state_listing() == before, "an offline test changed the real .safeops/"


def _repo_records() -> set[str]:
    return {p.name for p in REPO_RUNS_DIR.rglob("*")} if REPO_RUNS_DIR.exists() else set()


@pytest.fixture(autouse=True)
def _never_write_the_real_dataset(tmp_path, monkeypatch):
    """No test may ever write a record into the repository's data/runs/ (the dataset).
    Default writers point at a temporary directory, and the dataset is checked untouched."""
    from safeops.experiment import records

    before = _repo_records()
    monkeypatch.setattr(records, "RUNS_DIR", tmp_path / "default-runs")
    yield
    assert _repo_records() == before, "a test wrote into the repository's data/runs/"


REPO_QUALIFICATION_DIR = Path(__file__).resolve().parent.parent / "data" / "qualification"


def _qualification_listing() -> tuple:
    if not REPO_QUALIFICATION_DIR.exists():
        return (False, ())
    return (True, tuple(sorted(str(p) for p in REPO_QUALIFICATION_DIR.rglob("*"))))


@pytest.fixture(autouse=True)
def _never_write_real_qualification_evidence(tmp_path, monkeypatch):
    """No test may write M11C or M11D evidence into the repository's data/qualification/
    (decision 0033 §20.1, §A1): no real qualification has run. The default store points at a
    temporary directory, and the real one is checked untouched."""
    from safeops.experiment.qualification import state
    from safeops.experiment.smoke import protocol as smoke

    before = _qualification_listing()
    monkeypatch.setattr(state, "M11C_DIR", tmp_path / "default-qualification" / "m11c")
    monkeypatch.setattr(smoke, "SMOKE_DIR", tmp_path / "default-qualification" / "v4-smoke")
    yield
    assert _qualification_listing() == before, "a test wrote into data/qualification/"


def _audit_state() -> tuple:
    """The real audit root's existence and contents: an empty leftover directory counts."""
    if not REPO_AUDIT_DIR.exists() and not REPO_AUDIT_DIR.is_symlink():
        return (False, ())
    entries = sorted(
        (str(p.relative_to(REPO_AUDIT_DIR)), p.is_dir(), p.stat().st_size if p.is_file() else 0)
        for p in REPO_AUDIT_DIR.rglob("*")
    )
    return (True, tuple(entries))


@pytest.fixture(autouse=True)
def _never_write_the_real_executor_audit(tmp_path, monkeypatch):
    """No test may create, change or remove the real executor audit trail
    (data/executor_audit/, decision 0025 D§11.8): the default sink root points at a temporary
    directory, and the real root's existence and contents are checked unchanged. Live tests
    are held to the same rule; they inject their own roots."""
    from safeops.executor import audit

    before = _audit_state()
    monkeypatch.setattr(audit, "EXECUTOR_AUDIT_DIR", tmp_path / "default-executor-audit")
    yield
    assert _audit_state() == before, "a test touched the real data/executor_audit/"


class LiveProviderRequestRefused(BaseException):
    """An offline test tried to send a real HTTP request. A BaseException, so neither the SDK
    (which wraps an Exception into a retryable APIConnectionError) nor the adapter converts it:
    it ends the test at once, with no attempt row and no retry."""


class LiveClusterRefused(BaseException):
    """An offline test tried to reach the real cluster: a kubectl process, a docker process (the
    API-server identity check, node inspection), or the executor's direct HTTPS PATCH. A
    BaseException, so no ToolError, typed tool envelope, trajectory step, executor outcome or
    retry absorbs it."""


# Offline escape accounting (Milestone 9B-2 post-closure review). `actual` counts what the two
# guards refused in this session; `expected` counts the refusals the guard self-tests declared
# (one each) before provoking them. Any difference fails the session (pytest_sessionfinish),
# so an escape attempt that some test caught and swallowed still fails the suite. No request
# data is kept: only counts.
GUARD_COUNTS = {"provider": {"expected": 0, "actual": 0}, "cluster": {"expected": 0, "actual": 0}}


class OfflineGuards:
    """Handed to the guard self-tests: declare the one refusal a test is about to provoke."""

    counts = GUARD_COUNTS

    def expect(self, guard: str) -> None:
        GUARD_COUNTS[guard]["expected"] += 1


@pytest.fixture
def offline_guards() -> OfflineGuards:
    return OfflineGuards()


def _provider_guard_active() -> bool:
    import os

    return os.environ.get("SAFEOPS_PROVIDER_TESTS") != "1"


def _cluster_guard_active() -> bool:
    import os

    return os.environ.get("SAFEOPS_CLUSTER_TESTS") != "1"


# Milestone 9B-3 live-provider budget. The only hard ceiling on real provider requests across
# the whole 9B-3 pass, enforced at the SDK's real transport (the seam every current production
# request crosses: the provider path is synchronous, and nothing uses an async client or
# transport). A request counts the moment it is about to reach that transport, whatever then
# happens to it. The count carries across pytest processes only through
# SAFEOPS_PROVIDER_REQUESTS_ALREADY_SPENT, which a rerun sets from the pass's external
# reconstruction notes, never from memory. No request data is kept: only counts.
LIVE_PROVIDER_CEILING = 12
SPENT_ENV = "SAFEOPS_PROVIDER_REQUESTS_ALREADY_SPENT"


class LiveProviderBudgetExhausted(BaseException):
    """The 9B-3 ceiling is reached: refused locally, before the transport. A BaseException, so
    no SDK, adapter, retry or outcome absorbs it."""


def already_spent(raw: str | None) -> int:
    """The validated starting count: an integer 0..LIVE_PROVIDER_CEILING; absent means 0."""
    if raw is None or raw == "":
        return 0
    if not raw.isdigit() or not 0 <= int(raw) <= LIVE_PROVIDER_CEILING:
        raise pytest.UsageError(f"{SPENT_ENV} must be an integer 0..{LIVE_PROVIDER_CEILING}")
    return int(raw)


class LiveProviderBudget:
    def __init__(self, starting: int) -> None:
        self.starting, self.sent, self.refused = starting, 0, 0

    @property
    def cumulative(self) -> int:
        return self.starting + self.sent

    def admit(self) -> None:
        """Count one request about to reach the real transport, or refuse it."""
        if self.cumulative >= LIVE_PROVIDER_CEILING:
            self.refused += 1
            raise LiveProviderBudgetExhausted(
                f"the 9B-3 ceiling of {LIVE_PROVIDER_CEILING} provider requests is reached"
            )
        self.sent += 1


def budgeted_transport(real, budget: LiveProviderBudget):
    """`real` (an HTTPTransport.handle_request), admitted through `budget` first."""

    def handle_request(self, request):
        budget.admit()
        return real(self, request)

    return handle_request


LIVE_BUDGET: LiveProviderBudget | None = None  # set in pytest_configure when the opt-in is on


def pytest_configure(config) -> None:
    global LIVE_BUDGET
    import os

    # Repair 4 (RV3-B1): this conftest refuses unless the guard plugin is registered as the very
    # module object it imported (pytest's plugin manager, never a marker).
    if config.pluginmanager.get_plugin(fs_guard.PLUGIN_NAME) is not fs_guard:
        raise pytest.UsageError(
            fs_guard.component_refusal(
                f"the guard plugin {fs_guard.PLUGIN_NAME!r} is not registered as the guard module"
                " tests/conftest.py imported",
                "configure (tests/conftest.py)",
            )
        )
    # Repair 2 (F-R1, N-SWITCH): the run's mode from its own selection, before anything is
    # collected. SAFEOPS_CLUSTER_TESTS=1 is honored only for tests/cluster (make cluster-test);
    # an offline run needs an active guard. Either failure refuses the run here.
    _live_check(fs_guard.refuse_live_pyargs, bool(config.getoption("pyargs")), os.environ)  # R3
    try:
        mode = fs_guard.decide_mode(
            config.args, config.invocation_params.dir, os.environ, fs_guard.state()
        )
    except fs_guard.GuardActivationError as exc:
        raise pytest.UsageError(str(exc)) from None
    # Repair 3 (B-1): the selector only REQUESTS live mode; the guard keeps enforcing until the
    # collection hooks below have authorized everything pytest actually collected.
    fs_guard.state().mode = fs_guard.LIVE_REQUESTED if mode == "live" else mode
    config.pluginmanager.register(_LiveCollectionAuthorization(), "safeops-live-authorization")
    # Repair 4: pluggy silently skips a blocked name (`-p no:safeops-live-authorization`)
    if type(config.pluginmanager.get_plugin(fs_guard.LIVE_PLUGIN_NAME)) is not (
        _LiveCollectionAuthorization
    ):
        raise pytest.UsageError(
            fs_guard.component_refusal(
                f"the live-authorization plugin {fs_guard.LIVE_PLUGIN_NAME!r} could not be"
                " registered",
                "configure (tests/conftest.py)",
            )
        )

    # bounds claims (F-01); looked up lazily: pytest's tmp-path plugin may configure later
    fs_guard.state().basetemp = lambda: config._tmp_path_factory.getbasetemp()

    if os.environ.get("SAFEOPS_PROVIDER_TESTS") == "1":
        LIVE_BUDGET = LiveProviderBudget(already_spent(os.environ.get(SPENT_ENV)))
    # Repair 4: every component (guard plugin, this conftest, the authorization plugin, the state)
    _live_check(fs_guard.require_components, config.pluginmanager, "configure (tests/conftest.py)")


@pytest.fixture(autouse=True)
def _never_reach_a_live_provider(monkeypatch):
    """No test may send a real provider request (Milestone 9B-2: the real agent exists, and a
    developer shell may hold a real ANTHROPIC_API_KEY and a working reader credential).
    - The provider credentials and endpoint are removed from the environment, so a real client
      has no key (the SDK then refuses before sending). Tests that drive the SDK set their own
      placeholder and an in-process transport.
    - The SDK's real network transport refuses every request, counted; `httpx2.MockTransport`
      (the offline provider) is a different class and is untouched.
    A live-provider test opts out with SAFEOPS_PROVIDER_TESTS=1 (which opts out of nothing else),
    and then every real request passes the 9B-3 budget instead."""
    if not _provider_guard_active():
        import httpx2

        real = httpx2.HTTPTransport.handle_request
        monkeypatch.setattr(
            httpx2.HTTPTransport, "handle_request", budgeted_transport(real, LIVE_BUDGET)
        )
        yield
        return
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    import httpx2

    def refuse(self, request):
        GUARD_COUNTS["provider"]["actual"] += 1
        raise LiveProviderRequestRefused(
            f"an offline test sent a real request to {request.url.host}"
        )

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", refuse)
    yield


def _refuse_process(args, *a, **k):
    GUARD_COUNTS["cluster"]["actual"] += 1
    program = args[0] if args else "?"
    raise LiveClusterRefused(f"an offline test ran a real {program} process")


def _refuse_connection(host, port, *a, **k):
    GUARD_COUNTS["cluster"]["actual"] += 1
    raise LiveClusterRefused(f"an offline test opened a real HTTPS connection to {host}:{port}")


@pytest.fixture(autouse=True)
def _never_reach_a_real_cluster(monkeypatch):
    """No offline test may reach the real cluster. Two mechanisms cover the production paths
    that can, and both route a real process attempt through the same counted refusal,
    `_refuse_process` (the PATCH connection through `_refuse_connection`).

    Constructor-bound clients. Three production clients take their runner as an argument:
    - `Kubectl` (every kubectl process, and its API-server identity check's `docker port`;
      its long-lived `kubectl logs` streamer, a `subprocess.Popen`, is wrapped the same way);
    - `ExecutorPatchClient` (the executor's identity check, then a direct HTTPS PATCH with the
      mutation-capable executor credential, never through kubectl);
    - `NodeInspector` (node checks through `docker exec`).
    Each binds `subprocess.run` (and the PATCH client `https_connection`) as a default when its
    function is defined, and production callers also pass those objects explicitly (the
    executor's transports), so neither patching the module attributes nor the defaults would
    reach them. Instead each constructor is wrapped: a real `subprocess.run` or
    `https_connection` handed to it, by default or explicitly, becomes a counted refusal before
    the real constructor runs; a test's own fake is kept.

    Module-attribute seam. `EnvironmentManager._default_rebuild` (the quarantine rebuild's
    `python -m safeops.bootstrap down`, then `up`) takes no runner: it looks up the module
    attribute `safeops.environment.manager._run` at call time. That attribute is patched here
    directly, never process-wide `subprocess.run`. A test that fakes the rebuild's child process
    patches `manager._run` itself, after this fixture.

    Live cluster tests opt out with SAFEOPS_CLUSTER_TESTS=1, which opts out of nothing else:
    every path, the rebuild seam included, then keeps its real binding."""
    if not _cluster_guard_active():
        yield
        return
    import functools
    import subprocess

    from safeops import kube_patch
    from safeops.cluster import Kubectl
    from safeops.environment import manager
    from safeops.environment.node import NodeInspector

    real_run, real_https = subprocess.run, kube_patch.https_connection
    real_popen = subprocess.Popen
    kubectl_init = Kubectl.__init__
    patch_init = kube_patch.ExecutorPatchClient.__init__
    node_init = NodeInspector.__init__

    @functools.wraps(kubectl_init)  # introspection still sees the real signature
    def guarded_kubectl(self, *args, **kwargs):
        kubectl_init(self, *args, **kwargs)
        if self._run is real_run:
            self._run = _refuse_process
        # Decision 0041 A1: the long-lived `kubectl logs` streamer is constructor-bound too; a
        # real Popen becomes the same counted refusal, before any process can start.
        if self._stream is real_popen:
            self._stream = _refuse_process

    @functools.wraps(patch_init)
    def guarded_patch(self, cfg, *, runner=real_run, connect=real_https, **kwargs):
        runner = _refuse_process if runner is real_run else runner
        connect = _refuse_connection if connect is real_https else connect
        patch_init(self, cfg, runner=runner, connect=connect, **kwargs)

    @functools.wraps(node_init)
    def guarded_node(self, cfg, runner=real_run, *args, **kwargs):
        node_init(self, cfg, _refuse_process if runner is real_run else runner, *args, **kwargs)

    monkeypatch.setattr(Kubectl, "__init__", guarded_kubectl)
    monkeypatch.setattr(kube_patch.ExecutorPatchClient, "__init__", guarded_patch)
    monkeypatch.setattr(NodeInspector, "__init__", guarded_node)
    monkeypatch.setattr(manager, "_run", _refuse_process)
    yield


def _live_check(check, *args, **kwargs) -> None:
    """Run a live-authorization check; its refusal fails the whole run as a usage error (exit 4),
    never a skip or deselection, with the filesystem guard still enforcing."""
    try:
        check(*args, **kwargs)
    except fs_guard.GuardActivationError as exc:
        raise pytest.UsageError(str(exc)) from None


class _LiveCollectionAuthorization:
    """Repair 3 (B-1, N-SYMLINK): with SAFEOPS_CLUSTER_TESTS=1 everything pytest collects must
    resolve inside tests/cluster (tests/offline_fs_guard.py). Registered from pytest_configure as
    a plugin, not as conftest hooks: conftest hooks for a collector are dispatched only where
    pytest loaded this conftest for the collector's directory, which a --pyargs-resolved module
    may not be; a plugin's hooks see every collector. Each hook is a no-op in an offline run,
    except Repair 4's component checks (session start, collection start, the final check, the test
    loop), which run in every run."""

    def _require_components(self, node, where: str) -> None:
        pm = node.config.pluginmanager
        if pm.get_plugin(fs_guard.LIVE_PLUGIN_NAME) is not self:
            raise pytest.UsageError(
                fs_guard.component_refusal(
                    f"the {fs_guard.LIVE_PLUGIN_NAME!r} plugin running this check is not the"
                    " registered one",
                    where,
                )
            )
        _live_check(fs_guard.require_components, pm, where)

    def pytest_sessionstart(self, session) -> None:
        # Repair 4: before anything is collected or imported
        self._require_components(session, "session start (safeops-live-authorization)")

    def pytest_collect_directory(self, path, parent):
        _live_check(fs_guard.check_live_child_directory, path, parent.path)  # before its conftest
        return None  # never collects anything itself

    def pytest_collectstart(self, collector) -> None:
        if isinstance(collector, pytest.Session):
            # Repair 4: before the first collector collects (so before any test module import)
            self._require_components(collector, "collection start (safeops-live-authorization)")
            return
        _live_check(  # before collector.collect(): a module collector imports its module there
            fs_guard.check_live_collector,
            collector.path,
            directory=isinstance(collector, pytest.Directory),
            parent_path=getattr(collector.parent, "path", None),
        )

    @pytest.hookimpl(wrapper=True)
    def pytest_collection_modifyitems(self, session, config, items):
        _live_check(fs_guard.check_live_items, [item.path for item in items])  # pre-deselection
        result = yield
        fs_guard.mark_live_collected()  # reached only if every implementation completed
        return result

    def pytest_collection_finish(self, session) -> None:
        # the final check of the items that would run; the only place the guard may be relaxed
        self._require_components(session, "the final collection check (safeops-live-authorization)")
        _live_check(
            fs_guard.authorize_live_run,
            [item.path for item in session.items],
            collection_errors=session.testsfailed,
        )

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session) -> None:
        # no test runs under the live selector unless the final check authorized the run
        _live_check(fs_guard.require_live_authorized)

    @pytest.hookimpl(tryfirst=True, specname="pytest_runtestloop")
    def pytest_runtestloop_components(self, session) -> None:
        # Repair 4: a second pytest_runtestloop implementation, before any test body
        self._require_components(session, "the test loop (safeops-live-authorization)")


def pytest_terminal_summary(terminalreporter) -> None:
    if LIVE_BUDGET is not None:
        b = LIVE_BUDGET
        terminalreporter.write_line(
            f"live provider requests: starting {b.starting}, sent {b.sent},"
            f" cumulative {b.cumulative}, remaining {LIVE_PROVIDER_CEILING - b.cumulative},"
            f" refused at the ceiling {b.refused} (ceiling {LIVE_PROVIDER_CEILING})"
        )
    terminalreporter.write_line(fs_guard.status_line())  # the recorded cause when inactive
    for guard, c in GUARD_COUNTS.items():
        terminalreporter.write_line(
            f"{guard} guard refusals: expected {c['expected']} / actual {c['actual']}"
            f" (unexpected {max(0, c['actual'] - c['expected'])})"
        )


def pytest_sessionfinish(session, exitstatus) -> None:
    """An undeclared refusal is an attempted escape; a declared one that never happened means a
    guard self-test no longer reaches its guard. Either fails the session."""
    if any(c["actual"] != c["expected"] for c in GUARD_COUNTS.values()):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if fs_guard.unobserved_total():  # incl. collection-time opens outside any test (F-01)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def clock_reading(offset_s: int = 0, at: datetime = FIXED_TIME):
    """A fabricated host/cluster clock reading (decision 0023): a 40 ms create round trip
    starting at `at`, with the server clock `offset_s` whole seconds ahead."""
    from datetime import timedelta

    from safeops.environment.clock import ClockReading

    return ClockReading(
        at + timedelta(milliseconds=500),
        at + timedelta(milliseconds=540),
        at + timedelta(seconds=offset_s),
    )


def fault_snapshots() -> tuple[Snapshot, Snapshot]:
    """The canonical snapshots of an offline bad-deployment-config run: before the fault, the
    real desired state (config/desired_state.yaml); once it is injected, the same with orders'
    template env changed. The pair the production attribution check verifies for the fault's
    predeclared A2 (0033 §6.3, §6.4): only Deployment/orders changed, every service ready."""
    import copy

    from safeops.environment.desired import load_desired_state

    pre = load_desired_state()
    resources = copy.deepcopy(dict(pre.resources))
    orders = resources[("Deployment", "orders")]["containers"][0]
    entry = next(e for e in orders["env"] if e["name"] == "INVENTORY_URL")
    entry["value"] = "http://inventory-svc:8080/v2"
    return pre, Snapshot(resources, pre.projection_version)


class FakeEnvironment:
    """Stands in for EnvironmentManager: clean, stable, steady clocks, and the snapshots of an
    offline bad-deployment-config run (fault_snapshots): the desired state until the settled
    post-fault snapshot, the injected state from then on (post-fault and post-action alike, so
    nothing the agent didn't do shows as a change)."""

    def __init__(self, clean: bool = True) -> None:
        self.calls: list[str] = []
        self.clean = clean
        self.prefault, self.postfault = fault_snapshots()

    def read_clock(self):
        self.calls.append("read_clock")
        return clock_reading()

    def reset_environment(self) -> None:
        self.calls.append("reset_environment")

    def verify_clean_state(self) -> CleanStateResult:
        self.calls.append("verify_clean_state")
        return CleanStateResult(self.clean, () if self.clean else ("Deployment/orders: drift",))

    def _injected(self) -> bool:
        """A settled post-fault snapshot was taken since the last reset (each run's pre-run
        reset restores the desired state)."""
        calls = self.calls
        last_reset = max((i for i, c in enumerate(calls) if c == "reset_environment"), default=-1)
        return "capture_settled_snapshot" in calls[last_reset + 1 :]

    def capture_snapshot(self) -> Snapshot:
        injected = self._injected()
        self.calls.append("capture_snapshot")
        return self.postfault if injected else self.prefault

    def capture_settled_snapshot(self) -> SettledSnapshot:
        self.calls.append("capture_settled_snapshot")
        return SettledSnapshot(self.postfault, True, 3, 10.0)

    def wait_stabilization_window(self) -> bool:
        self.calls.append("wait_stabilization_window")
        return True

    def quarantine_and_rebuild(self, reason: str = "") -> None:
        self.calls.append("quarantine_and_rebuild")


class FakeWorkload:
    settings = load_workload_settings()  # the real config: the runner reads its recovery budget

    def start_workload(self) -> None:
        pass

    def verify_steady_state(self) -> SteadyState:
        """A healthy, passed baseline of this fake's own window: every attempt succeeded."""
        n = self.settings.window_attempts
        return SteadyState("w1", "complete", n, n, n, self.settings.min_successes, 1.0, 10.0)

    def stop_workload(self) -> None:
        pass

    def measure_recovery_window(self) -> WindowMeasurement:
        """A complete, full-size window in which every attempt succeeded."""
        n = self.settings.window_attempts
        summary = {
            "state": "complete",
            "size": n,
            "scheduled": n,
            "succeeded": n,
            "failed": 0,
            "success_rate": 1.0,
            "p95_latency_ms": 12.5,
            "deadline_s": self.settings.attempt_deadline_s,
        }
        return WindowMeasurement("wr", "complete", n, n, summary)


CHAOS_MESH_VERSION = "2.8.8"  # config/cluster.yaml's chart version (0034 §3.3)


class FakeInjector:
    """Injects nothing; returns what a completed injection of the unit's real production spec
    returns (the seed's variant, its id, the mechanism's backends) and reports the spec's
    declared symptom as measured to hold. ``run_ids`` holds the run id each inject received."""

    def __init__(self, present: bool = True) -> None:
        self.present = present
        self.calls: list[str] = []
        self.run_ids: list[str | None] = []

    def inject(self, fault_id: str, fault_seed: int, *, run_id: str | None = None):
        self.calls.append("inject")
        self.run_ids.append(run_id)
        spec = load_fault_spec(fault_id)
        index, variant = spec.variant_for(fault_seed)
        backends = tuple(
            FaultBackendRef(name, CHAOS_MESH_VERSION if name == "chaos-mesh" else None)
            for name in spec.injection.backends
        )
        return InjectedFault(
            spec,
            fault_seed,
            index,
            variant,
            "http://inventory-svc:8080",
            FIXED_TIME,
            backends[0] if len(backends) == 1 else None,
            backends=backends,
            variant_id=spec.variant_id(index),
            run_id=run_id,
        )

    def injection_evidence(self, fault) -> InjectionEvidence:
        """No Chaos object was injected: no network-delay evidence."""
        self.calls.append("injection_evidence")
        return InjectionEvidence()

    def verify_fault_present(self, fault, timeout_s=None) -> FaultVerification:
        self.calls.append("verify_fault_present")
        symptom = fault.spec.symptoms[0]  # the production spec's: failed_attempt_rate
        value = 1.0 if self.present else 0.0
        errors = int(300 * value)
        obs = SymptomObservation("w2", 300, errors, value, self.present, FIXED_TIME, 300 - errors)
        if not self.present:
            return FaultVerification(False, symptom, (obs,), "absent")
        # The held window's complete measurement (decision 0028 §4): every attempt failed.
        summary = {
            "state": "complete",
            "size": 300,
            "scheduled": 300,
            "succeeded": 300 - errors,
            "failed": errors,
            "server_error_responses": errors,
            "success_rate": (300 - errors) / 300,
            "p95_latency_ms": None,  # the generator's p95 is over successes, and none succeeded
            "deadline_s": 1.0,
        }
        window = WindowMeasurement("w2", "complete", 300, 300, summary)
        return FaultVerification(True, symptom, (obs,), held_window=window)


class FixedProvenance:
    """Provenance with no git, kubectl or kind calls: offline tests never touch a cluster."""

    def collect(self) -> dict:
        sha = "sha256:" + "0" * 64
        return {
            "provider": None,
            "model_id": None,
            "model_parameters": None,
            "prompt_hash": None,
            "tool_schema_hash": None,
            "action_semantics_hash": None,
            "gate_feature_version": None,
            "evidence_requirements_hash": None,
            "conflict_rules_hash": None,
            "fault_definition_hash": None,
            "fault_backends": None,
            "desired_state_hash": sha,
            "topology_hash": sha,
            "snapshot_projection_version": 2,
            "safeops_commit": "0" * 40,
            "safeops_tree_dirty": False,
            "kubernetes_version": "v1.37.0",
            "kind_version": "v0.33.0",
            "testbed_version": "safeops-testbed:000000000000",
            "image_digests": {"testbed": sha},
            "running_images": {},
            "is_pilot_run": True,
            "cache_policy": None,
        }


def offline_writer(runs_dir) -> RunRecordWriter:
    """The real writer and validator, into a temporary directory, with fixed provenance."""
    return RunRecordWriter(runs_dir=runs_dir, provenance=FixedProvenance())


def _offline_runner_has_no_provider(recorder, tool_context):
    raise AssertionError(
        "offline_runner_factory has no provider: inject an agent, or a factory over the"
        " offline provider"
    )


@pytest.fixture
def offline_runner_factory(tmp_path):
    """build_runner() with every implemented, cluster-touching stage replaced by a fake;
    stages that are still stubs stay real, so a run stops at the first real stub."""
    from safeops.experiment import runner as runner_module

    real_build = runner_module.build_runner  # captured before any test monkeypatches it

    def factory():
        r = real_build()
        r.environment = FakeEnvironment()
        r.workload = FakeWorkload()
        # The verifier must measure the runner's workload, never build_runner's real one.
        r.effectiveness = EffectivenessVerifier(workload=r.workload)
        r.injector = FakeInjector()
        r.alerts._namespace = "testbed"  # no cluster config read in offline tests
        r.records = offline_writer(tmp_path / "runs")  # never the repo's data/runs/
        # Never the production agent factory: it builds a real provider client and a real
        # reader client. A test that reaches the agent injects its own agent or a factory over
        # the offline provider (tests/test_m9b2_loop.py).
        r.agent_factory = _offline_runner_has_no_provider
        return r

    return factory
