"""Shared fakes for the M14B-3b-2a tests. Offline: no provider, no cluster, no Docker; every file
lives under a pytest tmp_path.

`other_process_holding(...)` starts a real second Python process that takes the campaign lock (and,
optionally, the qualification lock inside it) through the production primitive and holds it until
released. Synchronization is deterministic: the parent waits (bounded) for the child's "held" line,
acts, then tells the child to release and waits (bounded) for it to exit. No sleep anywhere."""

from __future__ import annotations

import contextlib
import os
import select
import subprocess
import sys
from pathlib import Path

CHILD = r"""
import sys
from pathlib import Path
from safeops.experiment.campaign import oplock
campaign, root = Path(sys.argv[1]), sys.argv[2]
with oplock.campaign_lock(campaign):
    if root != "-":
        with oplock.qualification_lock(Path(root), campaign_dir=campaign):
            print("held", flush=True)
            sys.stdin.readline()
    else:
        print("held", flush=True)
        sys.stdin.readline()
print("released", flush=True)
"""

TIMEOUT_S = 60


def _env() -> dict:
    env = dict(os.environ)
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "SAFEOPS_PROVIDER_TESTS",
        "SAFEOPS_CLUSTER_TESTS",
    ):
        env.pop(name, None)
    return env


def _line(proc: subprocess.Popen) -> str:
    ready, _, _ = select.select([proc.stdout], [], [], TIMEOUT_S)
    if not ready:
        proc.kill()
        raise AssertionError("the lock-holding process did not answer in time")
    return proc.stdout.readline().strip()


@contextlib.contextmanager
def other_process_holding(campaign_dir: Path, qualification_root: Path | None = None):
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(campaign_dir), str(qualification_root or "-")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=_env(),
    )
    try:
        assert _line(proc) == "held"
        yield proc
        proc.stdin.write("release\n")
        proc.stdin.flush()
        assert _line(proc) == "released"
        assert proc.wait(timeout=TIMEOUT_S) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=TIMEOUT_S)


# --- a fabricated opened final campaign and the Phase-A service over it --------------------------

import uuid  # noqa: E402
from collections.abc import Mapping  # noqa: E402
from datetime import timedelta  # noqa: E402

from m14b1_fakes import COMMIT, INSTANCE  # noqa: E402
from m14b2_fakes import IMAGES, NOW, credentials  # noqa: E402
from m14b3a_fakes import QWorld, Server, real_runner  # noqa: E402

from safeops.analysis.rate_card import load_rate_cards  # noqa: E402
from safeops.environment.manager import QuarantineFailed, WorkerQuarantined  # noqa: E402
from safeops.experiment.campaign import opening as op  # noqa: E402
from safeops.experiment.campaign import qualification as q  # noqa: E402
from safeops.experiment.campaign.evidence import CAPACITY_FILENAME  # noqa: E402
from safeops.experiment.campaign.execution import identity as idn  # noqa: E402
from safeops.experiment.campaign.execution import phase_a as pa  # noqa: E402
from safeops.experiment.campaign.execution import provider as pv  # noqa: E402
from safeops.experiment.campaign.execution import quarantine as qu  # noqa: E402
from safeops.experiment.campaign.execution import wiring as wi  # noqa: E402
from safeops.experiment.campaign.manifest import parse_manifest  # noqa: E402
from safeops.experiment.campaign.state import reconstruct  # noqa: E402
from tests.conftest import FakeEnvironment  # noqa: E402
from tests.m8_executor_fakes import Rig as ExecutorRig  # noqa: E402
from tests.m11b4c_fakes import no_action  # noqa: E402
from tests.test_m9b1_adapter import Clock  # noqa: E402
from tests.test_m9b2_loop import Sleeps  # noqa: E402


class KeysOnly(Mapping):
    """An environment whose values can never be read (A19.7: presence by key only)."""

    def __init__(self, *names: str) -> None:
        self._names = names

    def __getitem__(self, key):
        raise AssertionError("an environment value was read")

    def __iter__(self):
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)


def worker_marker(campaign_dir: Path) -> Path:
    """The fake worker's quarantine marker (EnvironmentManager's `cfg.state_dir/quarantine.json`):
    one path per fabricated campaign, shared by every environment of its worker."""
    return Path(campaign_dir).parent / "worker-state" / "quarantine.json"


def write_marker(marker: Path, reason: str) -> None:
    """EnvironmentManager.quarantine_and_rebuild's marker write, byte for byte in shape."""
    import json
    import time

    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"since": f"t{time.time_ns()}", "reason": reason[:2000]}))


class SeamEnvironment(FakeEnvironment):
    """The fake environment with the EnvironmentManager rebuild seam and EnvironmentManager's own
    quarantine marker (manager.py): `quarantine_and_rebuild` writes the marker first, runs
    `_rebuild` (the campaign's QuarantineAttempt.rebuild), then its own clean-state verification
    (`after_clean`), and removes the marker only then; `reset_environment` refuses while the marker
    exists, before anything else (WorkerQuarantined)."""

    def __init__(self, rebuild, *, marker: Path, clean: bool = True, after_clean: bool = True):
        super().__init__(clean=clean)
        self._rebuild = rebuild
        self._marker = marker
        self.after_clean = after_clean

    def quarantine_and_rebuild(self, reason: str = "") -> None:
        self.calls.append("quarantine_and_rebuild")
        write_marker(self._marker, reason)
        try:
            self._rebuild()
        except QuarantineFailed:
            raise
        except Exception as exc:
            raise QuarantineFailed(f"rebuild failed: {exc}") from exc
        if not self.after_clean:
            raise QuarantineFailed("rebuilt environment is still not clean")
        self.clean = True
        self._marker.unlink()

    def reset_environment(self) -> None:
        if self._marker.is_file():
            raise WorkerQuarantined(f"worker is quarantined ({self._marker.read_text().strip()})")
        super().reset_environment()


class WorkerEnvironment(FakeEnvironment):
    """The campaign-side environment of the worker's own marker (Repair 2): the once-bound objects
    (identity), the worker's marker, and a clean-state check that answers `flow.worker_clean`."""

    def __init__(self, flow) -> None:
        super().__init__(clean=flow.worker_clean)
        bound = flow.conditions.bound()
        self._cfg, self._topology = bound.cluster, bound.condition.topology
        self._marker = flow.marker


class Script:
    """A scripted runner for no-record cases (a record is never written by it)."""

    def __init__(self, wiring, behaviour: str) -> None:
        self.wiring = wiring
        self.behaviour = behaviour
        self.agent_factory = wiring.agent_factory
        self.records = type(
            "R", (), {"runs_dir": wiring.records_dir, "provenance": type("P", (), {})()}
        )()
        self.records.provenance.is_pilot_run = False
        self.environment = SeamEnvironment(
            wiring.quarantine.rebuild, marker=worker_marker(Path(wiring.records_dir).parent)
        )
        wiring.quarantine.env = self.environment
        self.units: list = []

    def run(self, unit, *, run_id=None) -> None:
        self.units.append((unit, run_id))
        if self.behaviour == "post_agent_no_record":
            self.agent_factory.marker.persist()  # the agent stage began, then nothing was written
            raise RuntimeError("the record could not be written")
        if self.behaviour == "pre_agent_no_record":
            raise RuntimeError("a failure before the agent stage, with no record")
        if self.behaviour == "quarantine_then_no_record":
            self.environment.quarantine_and_rebuild("dirty pre-run; the record failed")
            raise RuntimeError("no record")
        raise AssertionError(f"unknown behaviour {self.behaviour}")


class PFlow:
    """One fabricated opened final campaign (a retained successful qualification, the B3b-1
    opening) and a Phase-A service over it. `plan(*behaviours)` queues what the next attempts do:
    "complete" (no_action: a completed record), "dirty" (pre_run_dirty discard), "dirty_post"
    (completed, reset_verified false), "provider" (post-agent provider_failure), or a Script
    behaviour. The cluster (instance, rebuilds) and every reader are fakes."""

    def __init__(self, tmp_path: Path, *, environ=None, hours_left: float = 24 * 6) -> None:
        self.tmp = tmp_path
        self.qw = QWorld(tmp_path)
        self.w = self.qw.w
        (self.w.campaign / CAPACITY_FILENAME).write_bytes(self.w.proof)
        loaded = self.qw.open()
        loaded, aid, self.qrid = self.qw.started(loaded)
        loaded = self.qw.outcome(loaded, self.qrid, ok=True)
        loaded = self.qw.account(loaded, aid)
        q.close(loaded, at=self.qw.at())
        op.open_campaign(
            manifest_path=self.w.manifest,
            campaign_dir=self.w.campaign,
            qualification_root=self.qw.root,
            observation=op.CheckoutObservation(head_commit=COMMIT, tree_clean=True),
            cluster_instance=INSTANCE,
            at="2027-01-10T00:00:00Z",
        )
        self.cluster = INSTANCE  # what the (fake) cluster really is
        self.rebuilds = 0
        self.fail_physical = False
        self.observe_override: dict = {}
        self.hours_left = hours_left
        self.evidence_override: dict = {}
        self.t = NOW
        self.ids = 0
        self.plans: list = []
        self.servers: list = []
        self.runners: list = []
        self.clock = None
        self.conditions = wi.ProcessConditions()
        self.environ = environ or KeysOnly("PATH", idn.PROVIDER_KEY_ENV)
        self.checkpoint = lambda name: None
        self.marker = worker_marker(self.w.campaign)  # the worker's quarantine marker
        self.worker_clean = True  # what the campaign-side clean-state check answers
        self.worker_envs: list = []
        self.svc = self.service()

    # wiring ------------------------------------------------------------------------------------

    def verifier(self) -> qu.Verifier:
        topology = self.w.surface["config/topology.yaml"]
        return qu.Verifier(
            campaign_dir=self.w.campaign,
            repo_root=self.w.root,
            topology_sha256=topology,
            instance=lambda: self.cluster,
            images=lambda: dict(self.observe_override.get("images", IMAGES)),
            credentials=lambda: self.observe_override.get("credentials", credentials()),
            observed_topology=lambda: topology,
            bootstrap_clean=lambda: self.observe_override.get("bootstrap_clean", True),
            clock=self.wall,
        )

    def service(self) -> pa.PhaseACampaign:
        return pa.PhaseACampaign(
            campaign_dir=self.w.campaign,
            qualification_root=self.qw.root,
            conditions=self.conditions,
            evidence=self.evidence,
            rate_rows=load_rate_cards,
            instance=lambda: self.cluster,
            verifier=self.verifier(),
            runner_factory=self.runner_factory,
            worker_environment=self.worker_environment,
            agent_factory=self.agent_factory,
            physical=self.physical,
            environ=self.environ,
            clock=self.wall,
            new_id=self.new_id,
            checkpoint=lambda name: self.checkpoint(name),
        )

    def worker_environment(self) -> WorkerEnvironment:
        env = WorkerEnvironment(self)
        self.worker_envs.append(env)
        return env

    def evidence(self) -> dict:
        return self.w.evidence(hours_left=self.hours_left, **self.evidence_override)

    def physical(self, env) -> None:
        self.rebuilds += 1
        if self.fail_physical:
            raise RuntimeError("injected physical rebuild failure")
        self.cluster = f"rebuilt-{self.rebuilds}"

    def wall(self):
        self.t += timedelta(seconds=1)
        return self.t

    def new_id(self) -> str:
        self.ids += 1
        return str(uuid.UUID(int=9000 + self.ids, version=4))

    def plan(self, *behaviours: str) -> None:
        self.plans.extend(behaviours)

    def agent_factory(self, marker, journal):
        self.clock = Clock()
        behaviour = self.plans[0] if self.plans else "complete"
        responses = {"complete": [no_action], "dirty_post": [no_action]}.get(behaviour, [])
        if behaviour == "provider":  # transient errors until the frozen retries are exhausted
            from tests.test_m9b1_adapter import status

            responses = [lambda: status(500, "api_error")] * 4
        if behaviour == "bad_request":  # non-transient: a post-agent infrastructure failure
            from tests.m11b4c_fakes import bad_request

            responses = [bad_request]
        responses = [r() if callable(r) else r for r in responses]
        server = Server(*responses, clock=self.clock, request_s=1.5)
        self.servers.append(server)
        return pv.guarded_agent_factory(
            marker, journal, client=server.client(), monotonic=self.clock, sleep=Sleeps(self.clock)
        )

    def runner_factory(self, wiring):
        behaviour = self.plans.pop(0) if self.plans else "complete"
        if behaviour in (
            "post_agent_no_record",
            "pre_agent_no_record",
            "quarantine_then_no_record",
        ):
            runner = Script(wiring, behaviour)
        else:
            production = wi.final_runner(self.conditions, wiring)
            runner = real_runner(
                wiring.records_dir,
                wiring.agent_factory,
                self.clock,
                executor=ExecutorRig([]).executor,
                is_pilot_run=production.records.provenance.is_pilot_run,
            )
            if behaviour != "attribution":
                # The fake snapshots are bad-deployment-config's (conftest); every other fault's
                # attribution would fail on them, so it is faked here (a fabricated dependency).
                runner._require_attribution = lambda *a, **k: None
            env = SeamEnvironment(
                wiring.quarantine.rebuild, marker=self.marker, clean=behaviour != "dirty"
            )
            env.clock = self.clock
            if behaviour == "dirty_post":
                real_reset = env.reset_environment
                calls = {"n": 0}

                def reset_then_dirty():
                    calls["n"] += 1
                    real_reset()
                    if calls["n"] > 1:  # the post-run cleanup's reset leaves drift behind
                        env.clean = False

                env.reset_environment = reset_then_dirty
            runner.environment = _clocked(env, self.clock)
            wiring.quarantine.env = runner.environment
        self.runners.append(runner)
        return runner

    # reading -----------------------------------------------------------------------------------

    def raw(self) -> bytes:
        return self.w.manifest.read_bytes()

    def events(self) -> list[dict]:
        return list(parse_manifest(self.raw()))

    def kinds(self) -> list[str]:
        return [e["kind"] for e in self.events()]

    def state(self):
        return reconstruct(parse_manifest(self.raw()), qualification_run_ids=frozenset({self.qrid}))


def _clocked(env: SeamEnvironment, clock) -> SeamEnvironment:
    """The M9B-2 ClockedEnvironment behaviour on a SeamEnvironment (the stabilization wait takes
    the loop's STABILIZE_S on the shared fake clock)."""
    from tests.test_m9b2_loop import STABILIZE_S

    real = env.wait_stabilization_window

    def wait() -> bool:
        clock.advance(STABILIZE_S)
        return real()

    env.wait_stabilization_window = wait
    return env
