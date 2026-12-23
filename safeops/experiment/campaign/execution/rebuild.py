"""The campaign rebuild orchestrator and its physical backend (decision 0047 §6.4, §16, A8,
A16.2, A16.3, A17.1, A17.2, A19.6; 0022 §3). M14B-3b-1. No command reaches it yet: the
`safeops campaign rebuild` CLI that wires its live inputs is M14B-3b-2's.

**One rebuild, in this order** (the state rules are campaign/rebuild.py's and B1's):
1. reconstruct from disk: the manifest and the retained bindings; an unconcluded binding is
   resumed, never bound again (a restart never mints a second initiation);
2. otherwise bind: the retained authority (an outstanding obligation, or one retained
   `cluster_credentials` condition-6 STOP) is durably bound before anything physical happens,
   consuming a credential STOP's one-shot authority (rebuild.bind); no authority, no binding;
3. the `started` marker, written exclusively, immediately before the physical mutation is
   invoked through the backend: a binding whose mutation was ever invoked never invokes it again;
4. the `physical` marker with what the backend reported;
5. verification on a fresh observation (rebuild.verify_rebuild: new instance, bootstrap
   invariants, frozen topology, valid credentials, the campaign image lock), repeated whenever
   a restart finds the mutation invoked but its result not recorded;
6. one `cluster_rebuilt`, verified only if every check passed, failed otherwise (and for a
   physical failure), then every STOP it requires, immediately (A17.1's halted-worker STOP, a
   condition-4 STOP).
**Runner-quarantine recovery comes first (A19.6; M14B-3b-2a Repair 1, CW-1).** Before any
authority is evaluated or bound, `run` consults the one authoritative runner-quarantine recovery
record (execution/quarantine.py `unrecorded_quarantines`, the same query Phase-A `run` uses). A
runner-quarantine rebuild retained as possibly begun but without a `cluster_rebuilt` of its own is
recovered, never rebuilt again, even though B1 shows the obligation it would discharge: its
verification and image-lock check are repeated on a fresh observation and it is recorded (naming
its attempt) verified if they pass, failed otherwise, then every STOP that requires (A17.1). That
call then ends (`QuarantineRecovered`, nothing physical): rebuild authority is evaluated only by a
later call, against the recovered outcome. While its attempt is unresolved, or beside an
unconcluded binding, `run` refuses and writes nothing.

A failed rebuild is never retried automatically: the next `run` finds no authority until the
owner's retained `resume` of its STOP (A17.1), and then only from the obligation it left. After
the first `terminate` nothing is executed or recorded (A17.2): a bound rebuild stays truthfully
unconcluded. A rebuild never resolves a STOP, and nothing here reviews one.

**The physical backend.** `RebuildBackend` is the seam: `rebuild()` performs the physical
mutation and raises on failure; `observe()` reports the rebuilt cluster (non-secret evidence
only). `BootstrapRebuildBackend` is the production one: the established environment abstraction
(`EnvironmentManager.quarantine_and_rebuild`: `python -m safeops.bootstrap down` then `up`
through the guarded `safeops.environment.manager._run` seam, with a timeout, the argv fixed and
never the ownership override, the context and phase from config/cluster.yaml, then the clean-state
verification), plus injected readers for the instance, images, credentials and topology, which the
live preflight wires (A7, A19.8). Ordinary bootstrap and quarantine are unchanged: the campaign
image-lock check is applied here, after the ordinary machinery returns, and nowhere else.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.execution import quarantine as qu
from safeops.experiment.campaign.manifest import (
    EventKind,
    RebuildResult,
    make_event,
    parse_manifest,
)
from safeops.experiment.campaign.oplock import campaign_operation
from safeops.experiment.campaign.state import append, reconstruct

MANIFEST_NAME = "manifest.jsonl"


class RebuildRefused(Exception):
    """The bound rebuild can't proceed now (nothing physical happened in this call)."""


class RebuildBackend(Protocol):
    def rebuild(self) -> None:
        """Perform the physical rebuild. Raises on failure."""

    def observe(self) -> rb.RebuildObservation:
        """Report the rebuilt cluster, non-secret evidence only."""


def _at(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class RebuildOutcome:
    binding: rb.Binding
    result: RebuildResult | None  # None: bound but unrecordable (terminated, A17.2)
    seq: int | None  # the concluding cluster_rebuilt's seq
    mutated: bool  # whether this call invoked the physical mutation
    resumed: bool  # whether this call continued an earlier binding
    problems: tuple[str, ...]  # this call's verification codes (empty if not verified here)


@dataclass(frozen=True)
class QuarantineRecovered:
    """`run` recovered an outcome-unknown runner-quarantine rebuild from its durable binding
    (A19.6): re-verified and recorded, nothing physical (`mutated` is always False)."""

    reservation_id: str
    result: RebuildResult
    seq: int  # the recorded cluster_rebuilt's seq
    problems: tuple[str, ...]  # the repeated verification's codes (empty when verified)
    mutated: bool = False


@dataclass(frozen=True)
class RebuildStatus:
    """The retained rebuild state, for status and for later orchestration (read-only)."""

    authority: rb.Authority | None
    no_authority: str | None  # why not, when authority is None
    unconcluded: rb.Binding | None
    concluded: tuple[tuple[rb.Binding, int, RebuildResult], ...]
    consumed_stops: frozenset[int]
    obligation_outstanding: bool
    necessity_count: int


class CampaignRebuild:
    """The only campaign path that initiates a physical rebuild outside the runner's own
    quarantine lifecycle. Every decision is reconstructed from disk; there is no caller input
    beyond the wiring (no reason, no STOP selection, no force)."""

    def __init__(
        self,
        *,
        campaign_dir: Path,
        repo_root: Path,
        backend: RebuildBackend,
        topology_sha256: str,
        qualification_run_ids: frozenset,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
        checkpoint: Callable[[str], None] = lambda name: None,
    ) -> None:
        self.campaign_dir = Path(campaign_dir)
        self.repo_root = Path(repo_root)
        self.backend = backend
        self.topology_sha256 = topology_sha256
        self.qualification_run_ids = qualification_run_ids
        self._clock = clock
        self._new_id = new_id
        self._checkpoint = checkpoint  # a test seam: named points a crash can be injected at

    @property
    def manifest_path(self) -> Path:
        return self.campaign_dir / MANIFEST_NAME

    def _raw(self) -> bytes:
        path = self.manifest_path
        if path.is_symlink() or not path.is_file():
            raise RebuildRefused("no regular campaign manifest")
        return path.read_bytes()

    def _now(self) -> tuple[datetime, str]:
        t = self._clock()
        return t, _at(t)

    # --- read-only ---------------------------------------------------------------------------

    def status(self) -> RebuildStatus:
        raw = self._raw()
        events = parse_manifest(raw)
        state = reconstruct(events, qualification_run_ids=self.qualification_run_ids)
        bindings = rb.read_bindings(self.campaign_dir)
        unconcluded = rb.check_bindings(bindings, raw)
        consumed = rb.consumed_stops(bindings)
        try:
            authority, why = (
                rb.determine_authority(
                    raw, qualification_run_ids=self.qualification_run_ids, consumed=consumed
                ),
                None,
            )
        except rb.NoRebuildAuthority as exc:
            authority, why = None, exc.code
        concluded = []
        for b in bindings:
            c = rb.conclusion(b, events)
            if c is not None:
                concluded.append((b, c[0], c[1]))
        return RebuildStatus(
            authority,
            why,
            unconcluded,
            tuple(concluded),
            consumed,
            state.obligation is not None,
            state.rebuild_necessity_count,
        )

    # --- the action --------------------------------------------------------------------------

    @campaign_operation  # B3b-2a N-8: the whole rebuild under the exclusive campaign lock
    def run(self) -> RebuildOutcome | QuarantineRecovered:
        """Recover an outcome-unknown runner-quarantine rebuild first (A19.6, CW-1); otherwise
        resume the unconcluded bound rebuild, or bind a new one from retained authority and
        perform it. Raises NoRebuildAuthority (nothing written) when nothing authorizes one."""
        raw = self._raw()
        recovered = self._recover_quarantine(raw)
        if recovered is not None:
            return recovered
        unconcluded = rb.check_bindings(rb.read_bindings(self.campaign_dir), raw)
        if unconcluded is not None:
            return self._drive(unconcluded, resumed=True)
        binding = rb.bind(
            self.campaign_dir,
            raw,
            qualification_run_ids=self.qualification_run_ids,
            binding_id=self._new_id(),
            at=self._now()[1],
        )
        self._checkpoint("bound")
        return self._drive(binding, resumed=False)

    def _drive(self, binding: rb.Binding, *, resumed: bool) -> RebuildOutcome:
        raw = self._raw()
        events = parse_manifest(raw)
        state = reconstruct(events, qualification_run_ids=self.qualification_run_ids)
        done = rb.conclusion(binding, events)
        if done is not None:
            return RebuildOutcome(binding, done[1], done[0], False, resumed, ())
        if state.terminated_by is not None:
            return RebuildOutcome(binding, None, None, False, resumed, ())  # A17.2
        if state.pending() is not None:
            raise RebuildRefused("a reservation is unresolved: no rebuild is recorded now")
        mutated = False
        physical = binding.physical
        if physical is None and not binding.started:
            if rb.mark_started(self.campaign_dir, binding, at=self._now()[1]):
                self._checkpoint("started")
                mutated = True
                try:
                    self.backend.rebuild()
                    physical = rb.PhysicalResult.COMPLETED
                except Exception:
                    physical = rb.PhysicalResult.FAILED
                rb.mark_physical(self.campaign_dir, binding, physical, at=self._now()[1])
                self._checkpoint("physical")
        if physical is rb.PhysicalResult.FAILED:
            return self._record(
                binding, RebuildResult.FAILED, None, ("physical_rebuild_failed",), mutated, resumed
            )
        # COMPLETED, or invoked earlier with no recorded result: never invoked again; the
        # rebuild is recorded only after its verification is repeated (A19.6).
        now, _ = self._now()
        try:
            observation = self.backend.observe()
        except Exception:
            observation = None
        if observation is None:
            problems: tuple[str, ...] = ("observation_unavailable",)
        else:
            problems = rb.verify_rebuild(
                observation,
                state=state,
                campaign_dir=self.campaign_dir,
                repo_root=self.repo_root,
                topology_sha256=self.topology_sha256,
                now=now,
            )
        self._checkpoint("verified")
        if problems:
            return self._record(binding, RebuildResult.FAILED, None, problems, mutated, resumed)
        return self._record(
            binding,
            RebuildResult.VERIFIED,
            observation.cluster_instance,
            (),
            mutated,
            resumed,
        )

    def _recover_quarantine(self, raw: bytes) -> QuarantineRecovered | None:
        """A19.6 for the runner's own quarantine rebuild (CW-1): None when the one authoritative
        record holds nothing unrecorded (or the campaign is terminated: nothing is recorded after
        it, A17.2, and authority then refuses); otherwise re-verify and record, never rebuild."""
        pending = qu.unrecorded_quarantines(self.campaign_dir, raw)
        if not pending:
            return None
        state = reconstruct(parse_manifest(raw), qualification_run_ids=self.qualification_run_ids)
        if state.terminated_by is not None:
            return None
        if state.pending() is not None:
            raise RebuildRefused(
                "a runner-quarantine rebuild's attempt is unresolved: `run` recovers it first"
            )
        if len(pending) > 1 or rb.check_bindings(rb.read_bindings(self.campaign_dir), raw):
            raise RebuildRefused("the runner-quarantine recovery record is inconsistent")
        (binding,) = pending
        now, at = self._now()
        try:
            observation = self.backend.observe()
        except Exception:
            observation = None
        if observation is None:
            problems: tuple[str, ...] = ("observation_unavailable",)
        else:
            problems = rb.verify_rebuild(
                observation,
                state=state,
                campaign_dir=self.campaign_dir,
                repo_root=self.repo_root,
                topology_sha256=self.topology_sha256,
                now=now,
            )
        self._checkpoint("quarantine_reverified")
        result = RebuildResult.FAILED if problems else RebuildResult.VERIFIED
        event = make_event(
            EventKind.CLUSTER_REBUILT,
            len(parse_manifest(raw)),
            at,
            result=result.value,
            cluster_instance=None if problems else observation.cluster_instance,
            trigger_reservation_id=binding.reservation_id,
        )
        ids = self.qualification_run_ids
        raw = append(self.manifest_path, raw, event, qualification_run_ids=ids)
        self._checkpoint("quarantine_recovered")
        seq = len(parse_manifest(raw)) - 1
        rb.record_stops(
            self.manifest_path, raw, at=at, qualification_run_ids=self.qualification_run_ids
        )
        return QuarantineRecovered(binding.reservation_id, result, seq, tuple(problems))

    def _record(self, binding, result, instance, problems, mutated, resumed) -> RebuildOutcome:
        raw = rb.record_rebuild(
            self.manifest_path,
            self._raw(),
            binding,
            result=result,
            cluster_instance=instance,
            at=self._now()[1],
            qualification_run_ids=self.qualification_run_ids,
        )
        self._checkpoint("recorded")
        seq, recorded = rb.conclusion(binding, parse_manifest(raw))
        return RebuildOutcome(binding, recorded, seq, mutated, resumed, tuple(problems))


class BootstrapRebuildBackend:
    """The production physical backend over the established environment abstraction."""

    def __init__(
        self,
        *,
        environment,
        instance: Callable[[], str],
        images: Callable[[], dict],
        credentials: Callable[[], list],
        topology_sha256: Callable[[], str],
    ) -> None:
        self._env = environment  # an EnvironmentManager bound to the process's ClusterConfig
        self._instance = instance
        self._images = images
        self._credentials = credentials
        self._topology = topology_sha256

    def rebuild(self) -> None:
        # cluster-down then cluster-up via manager._run (fixed argv, timeout, no override), then
        # the clean-state verification; any failure raises QuarantineFailed.
        self._env.quarantine_and_rebuild(reason="M14 campaign rebuild (0047 A19.6)")

    def observe(self) -> rb.RebuildObservation:
        return rb.RebuildObservation(
            cluster_instance=self._instance(),
            bootstrap_clean=self._env.verify_clean_state().clean,
            topology_sha256=self._topology(),
            images=self._images(),
            cluster_credentials=self._credentials(),
        )
