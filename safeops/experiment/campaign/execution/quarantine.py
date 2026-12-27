"""Campaign verification for the runner's own quarantine rebuild and for the pre-qualification
refresh (decision 0047 §6.4, §16, A8, A16.2, A16.3, A17.1, A19.6; 0022 §1, §3; the B3b-1
handover's N-4(a)). M14B-3b-2a.

**The runner's quarantine (N-4(a)).** The frozen lifecycle quarantines and rebuilds inside the
run, right after its record is written (0022 §1; runner.py, unchanged): `ExperimentRunner
._quarantine` calls `environment.quarantine_and_rebuild`, which runs the environment's rebuild
seam (`EnvironmentManager(rebuild=...)`, the existing injection point; its default is the
established `_default_rebuild`, `python -m safeops.bootstrap down` then `up` through the guarded
`safeops.environment.manager._run`). For a Phase-A attempt the campaign gives the fresh runner an
`EnvironmentManager` built from exactly the process's bound topology and cluster configuration
with that seam set to `QuarantineAttempt.rebuild`, which:
1. durably binds the rebuild before anything physical happens (Repair 1, CW-1): one write-once
   `quarantines/<reservation_id>.started.json` naming its source (`runner_quarantine`, never a
   STOP or an obligation), a fresh rebuild id, the attempt (reservation, run, position, unit,
   attempt number), the freeze anchor and the instance it replaces, and the state "physical
   mutation authorized", created exclusively, fsynced with its directory and read back; only
   then is the physical rebuild invoked, so a quarantine is never invoked twice for one attempt
   and a restart knows it may have happened. If the binding can't be made durable nothing
   physical happens;
2. runs the established physical rebuild (`_default_rebuild`), the one rebuild implementation;
3. observes the rebuilt cluster (non-secret evidence only) and applies B3b-1's
   `rebuild.verify_rebuild` (a new instance, the bootstrap invariants, the frozen topology, valid
   credentials, the campaign image lock, 0022 §3 check 1); any problem raises QuarantineFailed, so
   the runner halts exactly as for any failed quarantine (§6.5's halted worker).
The environment then drops its old clients and verifies clean state, as always. The campaign
records the result as one `cluster_rebuilt` naming the attempt (verified only when the seam
verified it and the quarantine completed; failed otherwise), through B1, which decides the
obligation, the necessity count and every STOP (A16.3, A17.1). This is not a second rebuild
path: it is the established quarantine with the campaign checks applied after its physical
rebuild, as B3b-1's `BootstrapRebuildBackend` applies them after `quarantine_and_rebuild` returns.

**The single authoritative recovery record (A19.6; Repair 1, CW-1).** That binding is the one
restart record of a runner-quarantine rebuild. `unrecorded_quarantines` is the one query over it:
the bindings with no `cluster_rebuilt` of their own (one naming the attempt that concludes no
B3b-1 binding). Phase-A `run` (settlement, then never a reservation beside one) and campaign
`rebuild` (before any authority is evaluated or bound) both ask it, and nothing else: there is no
second marker, hint or flag, and it is no scientific state machine (B1 alone decides the
obligation, the necessity and every STOP). A binding whose rebuild may have happened is never
rebuilt again: it is recovered by repeating the verification and image-lock check (A19.6),
recorded verified if they pass and failed otherwise (A17.1). A binding written just before a crash
that preceded the physical call is therefore recorded failed (the cluster is unchanged), a
conservative count accepted under A19.6/A17.1; a physical rebuild is never left uncounted.

**The worker's own quarantine marker after a recovery (A19.6, §6.4; Repair 2, CWN2-SC-1).**
`EnvironmentManager.quarantine_and_rebuild` (unchanged) writes its marker
(`cfg.state_dir/quarantine.json`) before it calls the rebuild seam and removes it only after its own
clean verification, so a crash inside it leaves the marker behind even when the campaign's A19.6
recovery later verifies the rebuild; the next attempt's reset would then refuse and an innocent unit
would be charged an A16 no-record. The seam therefore binds the marker it runs under: before the
binding is written it reads the environment's marker bytes (the environment's own path, read only;
the marker format is untouched) and the binding records their SHA-256 (`environment_marker_sha256`).
`attributed_binding` ties a present marker to exactly one binding by that byte-exact digest, and
only when that binding's own `cluster_rebuilt` is verified and is the campaign's latest rebuild.
Phase-A `run` (execution/phase_a.py) resolves the worker quarantine before any reservation: an
attributed marker is lifted only after a fresh clean verification (`clean_problems`: the
environment's clean-state check and B3b-1's `verify_bootstrap`), anything else blocks operationally
(never an attempt). The campaign-owned ledger (`worker-quarantine/`, write-once) records every
marker the campaign observed there and every clean verification it established for one, so a marker
removed by any other means (an operator's `safeops quarantine-clear`, which is never campaign
authority) is re-verified clean before the next reservation. Nothing here is a scientific event: no
manifest event, rebuild, necessity, count or STOP.

**A ledger record is never torn (the M14 repair, WQL-N1; OD-9; decision 0051).** Each record is
written complete to a staging file in `worker-quarantine.staging/` beside the ledger, fsynced, and
then hard-linked to its final name, which a link never replaces; the ledger directory is fsynced
before the staging file is unlinked. A crash at any point leaves the final name absent or complete;
a leftover staging file is never a ledger record and is never deleted automatically. A present but
unreadable or invalid `cleared` record is nevertheless refused, persistently: every `campaign run`
(Phase A and do-nothing) ends WORKER_QUARANTINED and `campaign status` shows it, a STOP for the
owner's decision (OD-9) with no automatic recovery. It is not a B1 STOP event; nothing reads past
the record, deletes it or rewrites it.

**The pre-qualification refresh (N-4(a), A8).** The credential refresh before the qualification
is the supported full rebuild lifecycle (the established backend), followed by B3b-1's
`rebuild.verify_bootstrap` against the freeze actually present. It runs only before the campaign
manifest exists (A19.1: qualification-time rebuilds stay outside the campaign manifest) and
writes nothing but its own result to the caller.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from safeops.environment.manager import EnvironmentManager, QuarantineFailed
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.durable import (
    DurableEvidenceError,
    canonical,
    durable_directory,
    read_regular,
    strict_object,
    sync_directory,
    write_once,
)
from safeops.experiment.campaign.freeze import FreezeError, read_freeze
from safeops.experiment.campaign.manifest import EventKind, RebuildResult, parse_manifest
from safeops.experiment.campaign.oplock import campaign_operation
from safeops.experiment.campaign.state import CampaignState

QUARANTINES_DIR = "quarantines"
STARTED_FORMAT = "safeops-m14-quarantine-started"
FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.jsonl"
SOURCE = "runner_quarantine"  # never a STOP or an obligation binding (B3b-1's rebuilds/)
MUTATION_AUTHORIZED = "physical_mutation_authorized"  # the physical rebuild may have begun
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_STARTED_NAME = re.compile(r"(.+)\.started\.json")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_BINDING_FIELDS = frozenset(
    {
        "format",
        "format_version",
        "source",
        "rebuild_id",
        "state",
        "reservation_id",
        "run_id",
        "position",
        "fault_id",
        "fault_seed",
        "trial_index",
        "attempt_number",
        "freeze_sha256",
        "prior_instance",
        "environment_marker_sha256",
        "at",
    }
)


def _at(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def started_path(campaign_dir: Path, reservation_id: str) -> Path:
    return Path(campaign_dir) / QUARANTINES_DIR / f"{reservation_id}.started.json"


class QuarantineBindingError(ValueError):
    """Runner-quarantine binding evidence that is inconsistent with the retained manifest (a
    foreign file, another attempt's identity, another anchor). Fails closed; nothing written."""


@dataclass(frozen=True)
class QuarantineBinding:
    """One retained runner-quarantine rebuild binding. `rebuild_id` is None when the file exists
    but can't be read or parsed: the rebuild is then outcome-unknown, as invoked (fail closed:
    re-verified, never rebuilt again). `marker_sha256` is the SHA-256 of the environment quarantine
    marker the seam ran under (Repair 2); None exactly when `rebuild_id` is."""

    reservation_id: str
    rebuild_id: str | None
    marker_sha256: str | None = None


def _attempt_identity(events: tuple[dict, ...], reservation_id: str) -> dict | None:
    """The retained identity a binding of `reservation_id` must carry, or None if the attempt
    was never reserved and started in this manifest."""
    reserved = next(
        (
            e
            for e in events
            if e["kind"] == EventKind.ATTEMPT_RESERVED.value
            and e["reservation_id"] == reservation_id
        ),
        None,
    )
    started = any(
        e["kind"] == EventKind.ATTEMPT_STARTED.value and e["reservation_id"] == reservation_id
        for e in events
    )
    if reserved is None or not started:
        return None
    keys = ("run_id", "position", "fault_id", "fault_seed", "trial_index", "attempt_number")
    return {k: reserved[k] for k in keys}


def read_quarantine_bindings(campaign_dir: Path, raw: bytes) -> tuple[QuarantineBinding, ...]:
    """Every retained runner-quarantine binding, from disk alone, checked against the retained
    manifest `raw`: its source, its attempt's identity and the freeze anchor. A file that exists
    but can't be read or parsed is outcome-unknown (as invoked). Anything foreign, or a binding
    that names another attempt, anchor or source, fails closed (QuarantineBindingError)."""
    directory = Path(campaign_dir) / QUARANTINES_DIR
    if not directory.exists() and not directory.is_symlink():
        return ()
    if directory.is_symlink() or not directory.is_dir():
        raise QuarantineBindingError("the quarantine binding directory is not a directory")
    events = parse_manifest(raw)
    anchor = events[0].get("freeze_sha256")
    out = []
    for name in sorted(p.name for p in directory.iterdir()):
        m = _STARTED_NAME.fullmatch(name)
        if m is None or _UUID.fullmatch(m.group(1)) is None:
            raise QuarantineBindingError(f"{name}: a foreign file among the quarantine bindings")
        rid = m.group(1)
        identity = _attempt_identity(events, rid)
        if identity is None:
            raise QuarantineBindingError(f"{name}: names no started attempt of this campaign")
        try:
            doc = strict_object(read_regular(directory / name))
        except (OSError, DurableEvidenceError, ValueError):
            out.append(QuarantineBinding(rid, None, None))  # outcome-unknown: as invoked
            continue
        if (
            set(doc) != _BINDING_FIELDS
            or (doc["format"], doc["format_version"]) != (STARTED_FORMAT, FORMAT_VERSION)
            or doc["source"] != SOURCE
            or doc["state"] != MUTATION_AUTHORIZED
            or doc["reservation_id"] != rid
            or doc["freeze_sha256"] != anchor
            or {k: doc[k] for k in identity} != identity
            or type(doc["rebuild_id"]) is not str
            or _UUID.fullmatch(doc["rebuild_id"]) is None
            or type(doc["environment_marker_sha256"]) is not str
            or _HEX64.fullmatch(doc["environment_marker_sha256"]) is None
        ):
            raise QuarantineBindingError(f"{name}: not this attempt's runner-quarantine binding")
        out.append(QuarantineBinding(rid, doc["rebuild_id"], doc["environment_marker_sha256"]))
    return tuple(out)


def own_record(
    events: tuple[dict, ...], bindings: tuple[rb.Binding, ...], reservation_id: str
) -> tuple[int, RebuildResult] | None:
    """The runner quarantine's own `cluster_rebuilt` for `reservation_id`: the first naming the
    attempt that concludes no B3b-1 binding (an obligation rebuild for the same attempt is that
    binding's, never the quarantine's). None if it has none."""
    concluded = {c[0] for b in bindings if (c := rb.conclusion(b, events)) is not None}
    for e in events:
        if (
            e["kind"] == EventKind.CLUSTER_REBUILT.value
            and e["trigger_reservation_id"] == reservation_id
            and e["seq"] not in concluded
        ):
            return e["seq"], RebuildResult(e["result"])
    return None


def unrecorded_quarantines(campaign_dir: Path, raw: bytes) -> tuple[QuarantineBinding, ...]:
    """THE single authoritative recovery query (A19.6; Repair 1, CW-1): every retained
    runner-quarantine binding whose rebuild has no `cluster_rebuilt` of its own yet. Phase-A
    `run` and campaign `rebuild` both consult exactly this, and nothing else."""
    events = parse_manifest(raw)
    bindings = rb.read_bindings(campaign_dir)
    return tuple(
        b
        for b in read_quarantine_bindings(campaign_dir, raw)
        if own_record(events, bindings, b.reservation_id) is None
    )


# --- the worker's own quarantine marker (Repair 2, CWN2-SC-1) -----------------------------------

LEDGER_DIR = "worker-quarantine"
STAGING_DIR = "worker-quarantine.staging"  # WQL-N1: beside the ledger, never inside it
TORN = (
    "a torn worker-quarantine record: STOP for the owner's decision (OD-9); no automatic"
    " recovery; never edit or delete ledger files"
)
LEDGER_FORMAT = "safeops-m14-worker-quarantine"
OBSERVED, CLEARED = "observed", "cleared"
ATTRIBUTED_RECOVERY = "attributed_recovery"  # the campaign lifted a marker it attributed
REVERIFIED_AFTER_REMOVAL = "reverified_after_removal"  # gone otherwise; re-verified clean
_LEDGER_NAME = re.compile(r"([0-9a-f]{64})\.(observed|cleared)\.json")
_CLEARED_FIELDS = frozenset(
    {"format", "format_version", "kind", "marker_sha256", "basis", "reservation_id", "at"}
)


class WorkerQuarantineError(ValueError):
    """The worker-quarantine ledger or marker can't be relied on (a foreign file, a marker that
    is not a regular file). Fails closed: nothing is reserved."""


def marker_bytes(env: EnvironmentManager) -> bytes | None:
    """The exact bytes of `env`'s own quarantine marker (its own path, never through a symlink),
    or None when absent. Anything else there fails closed (WorkerQuarantineError)."""
    try:
        return read_regular(env._marker)
    except FileNotFoundError:
        return None
    except (OSError, DurableEvidenceError) as exc:
        raise WorkerQuarantineError(f"the worker quarantine marker is unreadable: {exc}") from None


def marker_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def attributed_binding(campaign_dir: Path, raw: bytes, digest: str) -> QuarantineBinding | None:
    """The one runner-quarantine binding that owns the marker whose bytes hash to `digest`: its
    seam bound exactly those bytes, its own `cluster_rebuilt` is verified, and that is the
    campaign's latest rebuild. None (unattributed) otherwise: no match, several, a failed or
    missing own record, or a later rebuild."""
    events = parse_manifest(raw)
    matches = [b for b in read_quarantine_bindings(campaign_dir, raw) if b.marker_sha256 == digest]
    if len(matches) != 1:
        return None
    own = own_record(events, rb.read_bindings(campaign_dir), matches[0].reservation_id)
    if own is None or own[1] is not RebuildResult.VERIFIED:
        return None
    latest = max(e["seq"] for e in events if e["kind"] == EventKind.CLUSTER_REBUILT.value)
    return matches[0] if own[0] == latest else None


@dataclass(frozen=True)
class WorkerLedger:
    observed: frozenset[str]
    cleared: frozenset[str]

    def unresolved(self) -> tuple[str, ...]:
        """Markers the campaign observed for which it never established clean verification."""
        return tuple(sorted(self.observed - self.cleared))


def _cleared_valid(doc: dict, digest: str) -> bool:
    return (
        set(doc) == _CLEARED_FIELDS
        and (doc["format"], doc["format_version"], doc["kind"]) == (LEDGER_FORMAT, 1, CLEARED)
        and doc["marker_sha256"] == digest
        and doc["basis"] in (ATTRIBUTED_RECOVERY, REVERIFIED_AFTER_REMOVAL)
        and (doc["reservation_id"] is None or type(doc["reservation_id"]) is str)
    )


def read_worker_ledger(campaign_dir: Path) -> WorkerLedger:
    """The ledger, from disk alone. A foreign name fails closed; an observed file counts by its
    name; a cleared file counts only when it reads back strictly valid."""
    directory = Path(campaign_dir) / LEDGER_DIR
    if not directory.exists() and not directory.is_symlink():
        return WorkerLedger(frozenset(), frozenset())
    if directory.is_symlink() or not directory.is_dir():
        raise WorkerQuarantineError("the worker-quarantine ledger is not a directory")
    observed, cleared = set(), set()
    for name in sorted(p.name for p in directory.iterdir()):
        m = _LEDGER_NAME.fullmatch(name)
        if m is None:
            raise WorkerQuarantineError(f"{name}: a foreign file in the worker-quarantine ledger")
        digest, kind = m.groups()
        if kind == OBSERVED:
            observed.add(digest)
            continue
        try:
            valid = _cleared_valid(strict_object(read_regular(directory / name)), digest)
        except (OSError, DurableEvidenceError, ValueError):
            valid = False
        if not valid:  # WQL-N1 (OD-9): never counted silently, never read past
            raise WorkerQuarantineError(f"{name}: {TORN}")
        cleared.add(digest)
    return WorkerLedger(frozenset(observed), frozenset(cleared))


def _staged_link(directory: Path, name: str, data: bytes) -> None:
    """Write `data` to `directory/name` so the final name is only ever absent or complete: a
    complete, fsynced staging file is hard-linked to it (a link never replaces an existing name:
    FileExistsError), the directory is fsynced, then the staging file is unlinked (WQL-N1)."""
    staging = directory.parent / STAGING_DIR
    durable_directory(staging, exist_ok=True)
    tmp = staging / f"{name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o644)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(tmp, directory / name)
    except FileExistsError:
        os.unlink(tmp)  # this call's own staging file; the existing record is untouched
        raise
    sync_directory(directory)
    os.unlink(tmp)
    sync_directory(staging)


def _ledger_write(campaign_dir: Path, digest: str, kind: str, doc: dict) -> None:
    directory = Path(campaign_dir) / LEDGER_DIR
    durable_directory(directory, exist_ok=True)
    path = directory / f"{digest}.{kind}.json"
    try:
        _staged_link(directory, path.name, canonical(doc))
    except FileExistsError:
        if kind != CLEARED:
            return
        try:
            valid = _cleared_valid(strict_object(read_regular(path)), digest)
        except (OSError, DurableEvidenceError, ValueError):
            valid = False
        if not valid:
            raise WorkerQuarantineError(f"{path.name}: {TORN}") from None


def record_observed(campaign_dir: Path, digest: str, *, at: str) -> None:
    """Durably note that the campaign saw this marker at its pre-reservation point (idempotent)."""
    doc = {"format": LEDGER_FORMAT, "format_version": 1, "kind": OBSERVED, "at": at}
    _ledger_write(campaign_dir, digest, OBSERVED, {**doc, "marker_sha256": digest})


def record_cleared(
    campaign_dir: Path, digest: str, *, basis: str, reservation_id: str | None, at: str
) -> None:
    """Durably note the clean verification the campaign established for this marker, BEFORE any
    removal it performs (idempotent: an existing valid record for the digest is kept)."""
    _ledger_write(
        campaign_dir,
        digest,
        CLEARED,
        {
            "format": LEDGER_FORMAT,
            "format_version": 1,
            "kind": CLEARED,
            "marker_sha256": digest,
            "basis": basis,
            "reservation_id": reservation_id,
            "at": at,
        },
    )


def clean_problems(
    env: EnvironmentManager, verifier: Verifier, state: CampaignState
) -> tuple[str, ...]:
    """The campaign's clean verification of the worker's cluster as it is now: the environment's
    own clean-state check (desired state, inventory, chaos objects, node residue; what
    quarantine_and_rebuild and `safeops quarantine-clear` require) and B3b-1's `verify_bootstrap`
    (bootstrap invariants, the anchored freeze, the frozen topology, the campaign image lock and
    the running images at their locked digests, valid credentials). () when both pass. Reads
    only."""
    try:
        clean = env.verify_clean_state().clean is True
    except Exception:
        return ("environment_clean_state_unavailable",)
    problems = () if clean else ("environment_not_clean",)
    return problems + tuple(verifier.verify_bootstrap(state.freeze_sha256))


def remove_marker(env: EnvironmentManager, digest: str) -> None:
    """Remove `env`'s marker only if it still has exactly the bytes hashing to `digest`, then make
    the removal durable (its directory fsynced). Raises WorkerQuarantineError otherwise."""
    data = marker_bytes(env)
    if data is None or marker_sha256(data) != digest:
        raise WorkerQuarantineError("the worker quarantine marker changed during verification")
    try:
        env._marker.unlink()
        sync_directory(env._marker.parent)
    except OSError as exc:
        raise WorkerQuarantineError(f"the worker quarantine marker wasn't cleared: {exc}") from None


class Verifier:
    """The live, non-secret readers a campaign rebuild verification observes (the same readers
    B3b-1's BootstrapRebuildBackend takes) and the checks B3b-1 defines."""

    def __init__(
        self,
        *,
        campaign_dir: Path,
        repo_root: Path,
        topology_sha256: str,
        instance: Callable[[], str],
        images: Callable[[], dict],
        credentials: Callable[[], list],
        observed_topology: Callable[[], str],
        bootstrap_clean: Callable[[], bool],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.campaign_dir = Path(campaign_dir)
        self.repo_root = Path(repo_root)
        self.topology_sha256 = topology_sha256
        self._instance = instance
        self._images = images
        self._credentials = credentials
        self._observed_topology = observed_topology
        self._bootstrap_clean = bootstrap_clean
        self.clock = clock

    def observe(self) -> rb.RebuildObservation | None:
        try:
            return rb.RebuildObservation(
                cluster_instance=self._instance(),
                bootstrap_clean=self._bootstrap_clean(),
                topology_sha256=self._observed_topology(),
                images=self._images(),
                cluster_credentials=self._credentials(),
            )
        except Exception:
            return None

    def verify_rebuild(self, state: CampaignState) -> tuple[tuple[str, ...], str | None]:
        """(problem codes, the new instance) for the cluster as it is now (B3b-1's checks)."""
        observation = self.observe()
        if observation is None:
            return ("observation_unavailable",), None
        problems = rb.verify_rebuild(
            observation,
            state=state,
            campaign_dir=self.campaign_dir,
            repo_root=self.repo_root,
            topology_sha256=self.topology_sha256,
            now=self.clock(),
        )
        return problems, None if problems else observation.cluster_instance

    def verify_bootstrap(self, freeze_sha256: str) -> tuple[str, ...]:
        observation = self.observe()
        if observation is None:
            return ("observation_unavailable",)
        return rb.verify_bootstrap(
            observation,
            freeze_sha256=freeze_sha256,
            campaign_dir=self.campaign_dir,
            repo_root=self.repo_root,
            topology_sha256=self.topology_sha256,
            now=self.clock(),
        )


class QuarantineAttempt:
    """One Phase-A attempt's quarantine seam (see the module docstring). `physical` is the
    established rebuild of the environment it is attached to (`_default_rebuild`)."""

    def __init__(
        self,
        verifier: Verifier,
        *,
        reservation_id: str,
        state: CampaignState,
        physical: Callable[[EnvironmentManager], None] | None = None,
        rebuild_id: Callable[[], str] = lambda: str(uuid.uuid4()),
    ) -> None:
        self.verifier = verifier
        self.reservation_id = reservation_id
        self.state = state  # the campaign state at the attempt's start (its instance, its anchor)
        self._physical = physical or (lambda env: env._default_rebuild())
        self._rebuild_id = rebuild_id  # never the campaign's run-id seam (PA-N1)
        self.env: EnvironmentManager | None = None
        self.invoked = False
        self.problems: tuple[str, ...] | None = None
        self.instance: str | None = None

    def environment(self, bound) -> EnvironmentManager:
        """The attempt's environment: the process's bound topology and cluster configuration,
        exactly as wire_runner builds it, with the rebuild seam set to this attempt's."""
        self.env = EnvironmentManager(
            topology=bound.condition.topology, cluster=bound.cluster, rebuild=self.rebuild
        )
        return self.env

    def bound_to(self, environment: object) -> bool:
        """ENV-N1 (Repair 1): whether this seam's own EnvironmentManager, the one its physical
        rebuild runs on, is exactly `environment` (object identity, never callable equality)."""
        return self.env is not None and self.env is environment

    def _binding(self, marker_digest: str) -> dict:
        r = self.state.reservations.get(self.reservation_id)
        if r is None:
            raise QuarantineFailed("the campaign quarantine seam names no reserved attempt")
        fault_id, fault_seed, trial_index = r.unit
        return {
            "format": STARTED_FORMAT,
            "format_version": FORMAT_VERSION,
            "source": SOURCE,
            "rebuild_id": self._rebuild_id(),
            "state": MUTATION_AUTHORIZED,
            "reservation_id": self.reservation_id,
            "run_id": r.run_id,
            "position": r.position,
            "fault_id": fault_id,
            "fault_seed": fault_seed,
            "trial_index": trial_index,
            "attempt_number": r.attempt_number,
            "freeze_sha256": self.state.freeze_sha256,
            "prior_instance": self.state.cluster_instance,
            "environment_marker_sha256": marker_digest,
            "at": _at(self.verifier.clock()),
        }

    def rebuild(self) -> None:
        """The EnvironmentManager rebuild seam for this attempt (runs inside its quarantine).
        The binding is durable and reads back before the physical rebuild is invoked; any failure
        to make it so raises before anything physical happens. It binds the environment's own
        quarantine marker, which quarantine_and_rebuild wrote just before calling this seam
        (Repair 2): no readable marker, no binding, nothing physical."""
        if self.env is None:
            raise QuarantineFailed("the campaign quarantine seam has no environment")
        try:
            marker = marker_bytes(self.env)
        except WorkerQuarantineError as exc:
            raise QuarantineFailed(str(exc)) from None
        if marker is None:
            raise QuarantineFailed("no environment quarantine marker: the seam runs inside one")
        path = started_path(self.verifier.campaign_dir, self.reservation_id)
        data = canonical(self._binding(marker_sha256(marker)))
        durable_directory(path.parent, exist_ok=True)
        try:
            write_once(path, data)
        except FileExistsError:
            raise QuarantineFailed("this attempt's quarantine was already invoked") from None
        if read_regular(path) != data:
            raise QuarantineFailed("the quarantine binding does not read back as written")
        self.invoked = True
        self._physical(self.env)  # the established physical rebuild; raises on failure
        self.problems, self.instance = self.verifier.verify_rebuild(self.state)
        if self.problems:
            raise QuarantineFailed(
                "campaign rebuild verification failed: " + ", ".join(self.problems)
            )


class RefreshRefused(Exception):
    """The pre-qualification refresh can't run now. Nothing physical happened."""


class PreQualificationRefresh:
    """The credential refresh before the qualification (A8), verified by B3b-1's
    `verify_bootstrap` against the freeze actually present (0022 §3 check 1, §16)."""

    def __init__(self, *, campaign_dir: Path, backend, verifier: Verifier) -> None:
        self.campaign_dir = Path(campaign_dir)
        self.backend = backend  # B3b-1's RebuildBackend: rebuild() performs the lifecycle
        self.verifier = verifier

    @campaign_operation  # under the exclusive campaign operation lock (N-8)
    def run(self) -> tuple[str, ...]:
        """Refresh, then verify. Returns the verification problem codes; () when the refreshed
        cluster is the frozen campaign surface."""
        manifest = self.campaign_dir / MANIFEST_NAME
        if manifest.exists() or manifest.is_symlink():
            raise RefreshRefused(
                "the campaign is open: a rebuild now is a campaign rebuild (A19.6), never a"
                " pre-qualification refresh"
            )
        try:
            freeze_sha256 = read_freeze(self.campaign_dir).sha256
        except FreezeError:
            raise RefreshRefused("the freeze is unreadable") from None
        try:
            self.backend.rebuild()
        except Exception:
            return ("physical_rebuild_failed",)
        return self.verifier.verify_bootstrap(freeze_sha256)
