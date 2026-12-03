"""The external pilot manifest (decision 0031 §5-§12, both 2026-12-01 amendments).

Version 3 is final, so qualification, batch membership, no-record units, invalidations,
stopping state and the selected five live here, outside every record schema.

**Shape.** An append-only event log, `.safeops/pilot-manifest.json` (gitignored local state,
outside `cluster-down`'s deletion set by construction: M10A-1 amendment §2). Every append
replays the whole log under the invariants below and is written in two phases (decision 0031,
2026-12-02 review amendment):
- **publish**: temporary file, fsync, `os.replace`. A failure here leaves the previous manifest
  authoritative, on disk and in memory: the append did not happen.
- **durability**: fsync of the directory that now names the new file. A failure here comes
  after the new log is already visible, so the append is neither rolled back nor known
  durable. The object fails stop: it keeps the published log in memory (never the old
  labels as reusable) and refuses every further append until the manifest is reloaded and
  reconciled.
Entries are never edited or removed; every state is derived by replay.

**Write-forward.** A label is reserved, and the reservation is durable, before its unit is
launched. One active attempt at a time. Labels are 0, 1, 2, ... and never reused, whatever
happened to the unit.

**Cluster instance (amendment §3, §4).** The identity is the pinned control-plane container ID
in `.safeops/cluster-identity.json`, read through `kind_identity`'s record contract. It is
compared only with the last known non-null ID:
- same ID: no rebuild, whatever `reset_verified` or a recovery attempt suggests;
- different ID: a rebuild, a testbed-instance discontinuity, with its trigger taken from the
  unit's own stored lifecycle evidence, else `out_of_band`;
- no identity file: unresolved continuity. Never "unchanged", never by itself "rebuilt", and
  no reservation is accepted until a valid ID is observed again.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

PILOT_MANIFEST_FILE = "pilot-manifest.json"
FORMAT = "safeops-pilot-manifest"
FORMAT_VERSION = 1
PROTOCOL = "decision-0031"
PILOT_FAULT_ID = "bad-deployment-config"  # decision 0031 §4
PILOT_FAULT_SEED = 42
SAMPLE_SIZE = 5
REPLACEABLE_STOP = 3  # the same replaceable key three times in one batch (§10.1)
INVALIDATION_STOP = 2  # the same invalidation key on two batches (§10.2, first amendment §4)
REBUILD_FAMILY = "cluster_rebuild"

ROLES = ("qualification", "measurement")
NO_RECORD_REASONS = ("r1_no_record", "operator_abort:no_record")
OUT_OF_BAND = "out_of_band"
OUT_OF_BAND_REASON = "cluster_instance_change:out_of_band"

# The §11 provenance fields every run of a batch, and its qualification, must agree on.
SURFACE_FIELDS = (
    "provider",
    "model_id",
    "model_parameters",
    "prompt_hash",
    "tool_schema_hash",
    "cache_policy",
    "action_semantics_hash",
    "gate_feature_version",
    "evidence_requirements_hash",
    "conflict_rules_hash",
    "fault_definition_hash",
    "fault_backend",
    "desired_state_hash",
    "topology_hash",
    "snapshot_projection_version",
    "safeops_commit",
    "kubernetes_version",
    "kind_version",
    "testbed_version",
    "image_digests",
)


class ManifestError(ValueError):
    """An impossible transition or a malformed manifest: refused, never repaired."""


class ManifestDurabilityUncertain(ManifestError):
    """The new log was published (`os.replace` succeeded), but the directory fsync that makes
    the rename durable did not complete. Whether the append survives a crash is unknown, so
    this manifest object accepts nothing further: reload and reconcile before any launch."""


def manifest_path(state_dir: Path) -> Path:
    return Path(state_dir) / PILOT_MANIFEST_FILE


def read_control_plane_id(state_dir: Path, cluster_name: str) -> str | None:
    """The pinned control-plane container ID, or None when the record is absent (unresolved).
    A malformed or stale record raises: it is never an absence. Reads the local file only."""
    from safeops.kind_identity import _read_identity, identity_path

    path = identity_path(Path(state_dir))
    if not path.exists():
        return None
    return _read_identity(path, cluster_name)


# --- reading a run record into the manifest's facts -------------------------------------------


def surface_of(record) -> dict:
    pv = record.provenance
    # Every surface field must exist on this record's provenance model. A model without one
    # (version 4's fault_backends replaces fault_backend) is refused, never read as None: a
    # silently missing field would drop out of batch agreement (decision 0035 §5).
    missing = [name for name in SURFACE_FIELDS if name not in type(pv).model_fields]
    if missing:
        raise ManifestError(
            f"run record version {record.schema_version} has no surface field(s) {missing}"
        )
    out = {}
    for name in SURFACE_FIELDS:
        value = getattr(pv, name)
        out[name] = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    return json.loads(json.dumps(out, sort_keys=True))


def record_facts(record) -> dict:
    """What the manifest keeps of a record: the facts its rules read, never the record."""
    reason = record.discard_reason
    outcome = record.outcome
    return {
        "run_id": record.run_id,
        "schema_version": record.schema_version,
        "fault_id": record.unit.fault_id,
        "fault_seed": record.unit.fault_seed,
        "trial_index": record.unit.trial_index,
        "is_pilot_run": record.provenance.is_pilot_run,
        "safeops_tree_dirty": record.provenance.safeops_tree_dirty,
        "discarded": record.discarded,
        "discard_phase": None if reason is None else reason.phase,
        "discard_cause": None if reason is None else reason.cause,
        "reset_verified": record.reset_verified,
        "proposal_status": None if record.proposal_status is None else str(record.proposal_status),
        "execution_recorded": record.execution is not None,
        "effective_and_harmful_measured": (
            outcome is not None and outcome.effective is not None and outcome.harmful is not None
        ),
        "surface": surface_of(record),
    }


def unit_state(facts: dict | None) -> str:
    """§7: A completed, B discarded, C recorded reset failure, D no record."""
    if facts is None:
        return "D"
    if facts["discarded"]:
        return "B"
    return "A" if facts["reset_verified"] is True else "C"


def rebuild_trigger_for(facts: dict | None) -> str:
    """The lifecycle rebuild a unit's own stored record implies (amendment §4), else
    out_of_band. Used only once an identity transition has been observed."""
    if facts is None:
        return OUT_OF_BAND
    if facts["discarded"] and facts["discard_cause"] == "pre_run_dirty":
        return "pre_run_dirty"
    if not facts["discarded"] and facts["reset_verified"] is False:
        return "post_run_reset_failed"
    if (
        facts["discarded"]
        and facts["discard_phase"] == "post_agent"
        and facts["reset_verified"] is False
    ):
        return "post_agent_cleanup_dirty"
    return OUT_OF_BAND


# --- replay -----------------------------------------------------------------------------------


@dataclass
class Unit:
    label: int
    role: str
    batch: int | None
    previous_control_plane_container_id: str | None
    facts: dict | None = None
    no_record_reason: str | None = None
    finished: bool = False
    control_plane_container_id: str | None = None
    identity_observation: str | None = None  # observed | unresolved | resolved_after_gap
    cluster_rebuilt: bool | None = None
    rebuild_trigger: str | None = None

    @property
    def state(self) -> str | None:
        return unit_state(self.facts) if self.finished else None

    def view(self) -> dict:
        f = self.facts or {}
        return {
            "trial_index": self.label,
            "role": self.role,
            "batch": self.batch,
            "run_id": f.get("run_id"),
            "state": self.state,
            "no_record_reason": self.no_record_reason,
            "discarded": f.get("discarded"),
            "discard_phase": f.get("discard_phase"),
            "discard_cause": f.get("discard_cause"),
            "reset_verified": f.get("reset_verified"),
            "previous_control_plane_container_id": self.previous_control_plane_container_id,
            "control_plane_container_id": self.control_plane_container_id,
            "identity_observation": self.identity_observation,
            "cluster_rebuilt": self.cluster_rebuilt,
            "rebuild_trigger": self.rebuild_trigger,
        }


@dataclass
class Batch:
    number: int
    surface: dict
    qualification_run_id: str
    labels: list[int] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)  # state-A run_ids, in order
    replaceable: Counter = field(default_factory=Counter)
    reasons: set[str] = field(default_factory=set)
    families: set[str] = field(default_factory=set)
    status: str = "open"  # open | complete | invalidated | stopped | selected

    def view(self) -> dict:
        return {
            "batch": self.number,
            "status": self.status,
            "qualification_run_id": self.qualification_run_id,
            "labels": list(self.labels),
            "completed_run_ids": list(self.completed),
            "replaceable_events": dict(self.replaceable),
            "invalidation_reasons": sorted(self.reasons),
            "invalidation_families": sorted(self.families),
        }


@dataclass
class State:
    fault_id: str | None = None
    fault_seed: int | None = None
    units: list[Unit] = field(default_factory=list)
    batches: list[Batch] = field(default_factory=list)
    last_known_id: str | None = None
    unresolved: bool = False
    pending: Unit | None = None  # the unit whose post-lifecycle identity is unresolved
    out_of_band_changes: int = 0
    qualified: tuple[dict, str] | None = None  # (surface, qualification run_id)
    stopped: str | None = None
    selected: list[str] | None = None

    @property
    def active(self) -> Unit | None:
        return next((u for u in self.units if not u.finished), None)

    @property
    def open_batch(self) -> Batch | None:
        b = self.batches[-1] if self.batches else None
        return b if b is not None and b.status in ("open", "complete") else None

    def strikes(self) -> Counter:
        c: Counter = Counter()
        for b in self.batches:
            if b.status == "invalidated" or b.reasons:
                c.update(b.reasons | b.families)
        return c


def _fail(message: str) -> None:
    raise ManifestError(message)


def _invalidate(s: State, batch: Batch | None, reasons: set[str], rebuilt: bool) -> None:
    """Invalidate `batch` (if it can still be), counting its reasons and the rebuild family.
    Requalification follows a rebuild, a reset failure or a surface change (§8.5, §9, §11)."""
    if (
        rebuilt
        or "reset_verified_false" in reasons
        or any(r.startswith("surface_change:") for r in reasons)
    ):
        s.qualified = None
    if batch is None or batch.status == "selected":
        return
    batch.reasons |= reasons
    if rebuilt:
        batch.families.add(REBUILD_FAMILY)
    if batch.status in ("open", "complete"):
        batch.status = "invalidated"
    repeated = sorted(k for k, n in s.strikes().items() if n >= INVALIDATION_STOP)
    if repeated and (s.stopped is None or s.stopped.startswith("repeated_invalidation:")):
        s.stopped = "repeated_invalidation:" + ",".join(repeated)  # every key at two strikes


def _batch_of(s: State, unit: Unit) -> Batch | None:
    return None if unit.batch is None else s.batches[unit.batch - 1]


def _rebuild_reasons(unit: Unit) -> set[str]:
    if unit.rebuild_trigger == "pre_run_dirty":
        return {"quarantine_rebuild:pre_run_dirty"}
    if unit.rebuild_trigger == OUT_OF_BAND:
        return {OUT_OF_BAND_REASON}
    return set()  # post_run_reset_failed and post_agent_cleanup_dirty carry their own reasons


def _attribute_rebuild(s: State, unit: Unit, new_id: str) -> None:
    unit.control_plane_container_id = new_id
    unit.cluster_rebuilt = True
    unit.rebuild_trigger = rebuild_trigger_for(unit.facts)
    s.last_known_id = new_id
    _invalidate(s, _batch_of(s, unit), _rebuild_reasons(unit), rebuilt=True)


def _identity(s: State, observed: str | None) -> None:
    if s.active is not None:
        _fail("identity is observed between units; a unit's own observation is in its result")
    if observed is None:
        s.unresolved = True
        return
    if s.last_known_id is None:  # the first baseline
        s.last_known_id, s.unresolved = observed, False
        return
    if observed == s.last_known_id:
        s.unresolved = False
        if s.pending is not None:  # the defensive same-ID-after-gap case
            s.pending.control_plane_container_id = observed
            s.pending.identity_observation = "resolved_after_gap"
            s.pending.cluster_rebuilt, s.pending.rebuild_trigger = False, None
            s.pending = None
        return
    s.unresolved = False
    if s.pending is not None:
        s.pending.identity_observation = "resolved_after_gap"
        _attribute_rebuild(s, s.pending, observed)
        s.pending = None
        return
    # A change between units, with no unit to attribute it to: out of band.
    s.last_known_id = observed
    s.out_of_band_changes += 1
    _invalidate(s, s.open_batch, {OUT_OF_BAND_REASON}, rebuilt=True)


def _qualifies(facts: dict | None) -> bool:
    """§6: a state-A run whose always-act chain reached the executor, effective and harmful
    measured, on a clean SafeOps tree."""
    return (
        unit_state(facts) == "A"
        and facts["execution_recorded"]
        and facts["effective_and_harmful_measured"]
        and facts["safeops_tree_dirty"] is False
    )


def _measurement_result(s: State, unit: Unit, batch: Batch) -> None:
    facts, state = unit.facts, unit.state
    reasons: set[str] = set()
    if facts is not None:
        if facts["safeops_tree_dirty"] is not False:
            reasons.add("surface_change:safeops_tree_dirty")
        # A pre-agent discard never reached the stages that fill some provenance fields (the
        # fault backend is known only once a fault is injected): its nulls aren't a change.
        pre_agent = facts["discarded"] and facts["discard_phase"] == "pre_agent"
        for name in SURFACE_FIELDS:
            value = facts["surface"].get(name)
            if pre_agent and value is None:
                continue
            if value != batch.surface.get(name):
                reasons.add(f"surface_change:{name}")
    if state == "D":
        if unit.no_record_reason == "r1_no_record":
            batch.replaceable["r1_no_record"] += 1
        else:
            reasons.add(unit.no_record_reason)
    elif state == "B":
        if facts["discard_phase"] == "pre_agent":
            batch.replaceable[facts["discard_cause"]] += 1
        else:
            reasons.add(f"post_agent:{facts['discard_cause']}")
            if facts["reset_verified"] is False:
                reasons.add("reset_verified_false")
    elif state == "C":
        reasons.add("reset_verified_false")
    elif state == "A" and not reasons:
        batch.completed.append(facts["run_id"])
    if reasons:
        _invalidate(s, batch, reasons, rebuilt=False)
    elif any(n >= REPLACEABLE_STOP for n in batch.replaceable.values()) and batch.status == "open":
        key = next(k for k, n in batch.replaceable.items() if n >= REPLACEABLE_STOP)
        batch.status = "stopped"
        s.stopped = f"repeated_replaceable:{key}"
    elif len(batch.completed) == SAMPLE_SIZE and batch.status == "open":
        batch.status = "complete"


def _result(s: State, e: dict) -> None:
    unit = s.active
    if unit is None or unit.label != e.get("trial_index"):
        _fail(f"a result for trial_index {e.get('trial_index')!r}, which is not the active attempt")
    facts, no_record = e.get("record"), e.get("no_record_reason")
    if (facts is None) == (no_record is None):
        _fail("a result has exactly one of a record or a no-record reason")
    if no_record is not None and no_record not in NO_RECORD_REASONS:
        _fail(f"unknown no-record reason {no_record!r}")
    if facts is not None:
        expected = (s.fault_id, s.fault_seed, unit.label, True, 3)
        got = (
            facts["fault_id"],
            facts["fault_seed"],
            facts["trial_index"],
            facts["is_pilot_run"],
            facts["schema_version"],
        )
        if got != expected:
            _fail(f"record {facts['run_id']} is {got}, the pilot expects {expected}")
        if any(u.facts and u.facts["run_id"] == facts["run_id"] for u in s.units):
            _fail(f"run {facts['run_id']} is already in the manifest")
    unit.facts, unit.no_record_reason, unit.finished = facts, no_record, True
    observed = e.get("control_plane_container_id")
    prev = unit.previous_control_plane_container_id
    if observed is None:
        unit.identity_observation = "unresolved"
        s.unresolved, s.pending = True, unit
    elif observed == prev:
        unit.identity_observation, unit.control_plane_container_id = "observed", observed
        unit.cluster_rebuilt, unit.rebuild_trigger = False, None
    else:
        unit.identity_observation = "observed"
    batch = _batch_of(s, unit)
    if unit.role == "measurement" and batch is not None and batch.status == "open":
        _measurement_result(s, unit, batch)
    elif unit.role == "qualification" and _qualifies(facts):
        s.qualified = (facts["surface"], facts["run_id"])
    if observed is not None and observed != prev:
        _attribute_rebuild(s, unit, observed)


def _reserve(s: State, e: dict) -> None:
    label = e.get("trial_index")
    expected = 0 if not s.units else s.units[-1].label + 1
    if label != expected or isinstance(label, bool):
        _fail(f"trial_index {label!r} is not the next unused label {expected}")
    role = e.get("role")
    if role not in ROLES:
        _fail(f"unknown role {role!r}")
    if s.stopped is not None:
        _fail(f"the pilot is stopped ({s.stopped}): no further launch")
    if s.selected is not None:
        _fail("the final five are selected: no further launch")
    if s.active is not None:
        _fail(f"trial_index {s.active.label} is still active: one unit at a time")
    if s.last_known_id is None:
        _fail("no cluster identity baseline: no unit launches")
    if s.unresolved or s.pending is not None:
        _fail("cluster-instance continuity is unresolved: no unit launches")
    if e.get("observed_control_plane_container_id") != s.last_known_id:
        _fail("the pre-launch identity differs from the last known one: record it first")
    batch = s.open_batch
    if role == "measurement":
        if batch is None or batch.status != "open":
            _fail("a measurement unit needs an open candidate batch")
        if e.get("batch") != batch.number:
            _fail(f"a measurement unit belongs to the open batch {batch.number}")
        batch.labels.append(label)
    elif e.get("batch") is not None:
        _fail("a qualification unit belongs to no batch")
    elif batch is not None:
        _fail(f"batch {batch.number} is open: qualification precedes a batch, never inside it")
    s.units.append(Unit(label, role, e.get("batch"), s.last_known_id))


def _start_batch(s: State, e: dict) -> None:
    if s.stopped is not None or s.selected is not None:
        _fail("the pilot is stopped or selected: no new batch")
    if s.active is not None:
        _fail("a unit is active")
    if s.open_batch is not None:
        _fail("a candidate batch is already open")
    if s.qualified is None:
        _fail("a candidate batch needs a successful qualification on its surface first")
    if e.get("batch") != len(s.batches) + 1:
        _fail(f"the next batch number is {len(s.batches) + 1}")
    surface, run_id = s.qualified
    s.batches.append(Batch(len(s.batches) + 1, surface, run_id))


def _select(s: State, e: dict) -> None:
    batch = s.open_batch
    if batch is None or batch.status != "complete":
        _fail("only a complete candidate batch (five completed runs) can be selected")
    if s.unresolved or s.pending is not None:
        _fail("cluster-instance continuity is unresolved")
    run_ids = e.get("run_ids")
    if not isinstance(run_ids, list) or len(run_ids) != SAMPLE_SIZE:
        _fail(f"the final selection is exactly {SAMPLE_SIZE} run_ids")
    if run_ids != batch.completed:
        _fail("the final selection is exactly the batch's five completed measurement runs")
    batch.status = "selected"
    s.selected = list(run_ids)


def replay(events: list) -> State:
    s = State()
    if not events or events[0].get("type") != "init":
        _fail("a manifest starts with its init event")
    for i, e in enumerate(events):
        kind = e.get("type") if isinstance(e, dict) else None
        if i == 0:
            if e.get("protocol") != PROTOCOL:
                _fail(f"unknown protocol {e.get('protocol')!r}")
            s.fault_id, s.fault_seed = e.get("fault_id"), e.get("fault_seed")
            if (s.fault_id, s.fault_seed) != (PILOT_FAULT_ID, PILOT_FAULT_SEED):
                _fail("the pilot condition is fixed by decision 0031 §4")
        elif kind == "identity":
            _identity(s, e.get("control_plane_container_id"))
        elif kind == "reserve":
            _reserve(s, e)
        elif kind == "result":
            _result(s, e)
        elif kind == "start_batch":
            _start_batch(s, e)
        elif kind == "stop":
            if not isinstance(e.get("reason"), str) or not e["reason"]:
                _fail("a stop names its reason")
            s.stopped = s.stopped or f"immediate:{e['reason']}"
        elif kind == "select":
            _select(s, e)
        else:
            _fail(f"event {i}: unknown type {kind!r}")
    return s


# --- the file ---------------------------------------------------------------------------------


def _publish(path: Path, text: str) -> None:
    """Phase one: the new content replaces `path` atomically, or nothing changes (the
    temporary file is removed and the previous manifest stands)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _sync_directory(path: Path) -> None:
    """Phase two: make the rename durable. Called only after a successful publish."""
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


class PilotManifest:
    def __init__(self, path: Path, events: list) -> None:
        self.path = Path(path)
        self.events = events
        self.state = replay(events)
        self.durability_uncertain: str | None = None  # set when a publish wasn't made durable

    @classmethod
    def create(cls, path: Path) -> PilotManifest:
        path = Path(path)
        if path.exists():
            raise ManifestError(f"{path} already exists: a manifest is never re-created")
        init = {
            "type": "init",
            "protocol": PROTOCOL,
            "fault_id": PILOT_FAULT_ID,
            "fault_seed": PILOT_FAULT_SEED,
        }
        m = cls(path, [init])
        m._write()
        return m

    @classmethod
    def load(cls, path: Path) -> PilotManifest:
        raw = json.loads(Path(path).read_text())
        if not isinstance(raw, dict) or set(raw) != {"format", "version", "events"}:
            raise ManifestError(f"{path} is not a pilot manifest")
        if raw["format"] != FORMAT or raw["version"] != FORMAT_VERSION:
            raise ManifestError(f"{path}: unknown format {raw['format']!r} {raw['version']!r}")
        return cls(path, raw["events"])

    def _text(self, events: list) -> str:
        body = {"format": FORMAT, "version": FORMAT_VERSION, "events": events}
        return json.dumps(body, indent=2, sort_keys=True) + "\n"

    def _make_durable(self) -> None:
        """Phase two. On failure the published log stands, unconfirmed: fail stop."""
        try:
            _sync_directory(self.path)
        except BaseException as exc:
            self.durability_uncertain = (
                f"{self.path}: the new manifest was published but its directory fsync failed"
                f" ({type(exc).__name__}: {exc}); whether it is durable is unknown. Reload and"
                " reconcile the manifest before any further pilot launch; never reuse a label"
                " it may hold."
            )
            if isinstance(exc, Exception):
                raise ManifestDurabilityUncertain(self.durability_uncertain) from exc
            raise

    def _write(self) -> None:
        _publish(self.path, self._text(self.events))
        self._make_durable()

    def _append(self, event: dict) -> State:
        """Validate the event by replaying the whole log with it, publish, then make durable.
        Memory rolls back only when nothing was published."""
        if self.durability_uncertain is not None:
            raise ManifestDurabilityUncertain(self.durability_uncertain)
        events = [*self.events, event]
        state = replay(events)
        _publish(self.path, self._text(events))  # raises with disk and memory unchanged
        self.events, self.state = events, state  # published: memory follows the disk
        self._make_durable()
        return state

    # --- operations ---

    def observe_identity(self, container_id: str | None) -> State:
        return self._append({"type": "identity", "control_plane_container_id": container_id})

    def reserve(self, role: str, observed_control_plane_container_id: str | None) -> int:
        """Reserve the next label, durably, before anything is launched."""
        label = 0 if not self.state.units else self.state.units[-1].label + 1
        batch = self.state.open_batch
        self._append(
            {
                "type": "reserve",
                "trial_index": label,
                "role": role,
                "batch": batch.number if role == "measurement" and batch else None,
                "observed_control_plane_container_id": observed_control_plane_container_id,
            }
        )
        return label

    def observe_then_reserve(self, role: str, observed: str | None) -> int:
        """The pre-launch check: an observation that is missing or differs from the last known
        ID is recorded first (unresolved, or a discontinuity), and then no unit launches."""
        last = self.state.last_known_id
        if observed is None or (last is not None and observed != last):
            self.observe_identity(observed)
            raise ManifestError(
                "cluster identity is missing or changed: recorded; no unit launches"
                + ("" if observed is None else " (a rebuild requires requalification)")
            )
        if last is None:
            self.observe_identity(observed)  # the first baseline
        return self.reserve(role, observed)

    def launch(
        self, role: str, observed_control_plane_container_id: str | None, start: Callable
    ) -> tuple[int, object]:
        """Write-forward: the reservation is persisted, and only then is `start(label)` run."""
        label = self.reserve(role, observed_control_plane_container_id)
        return label, start(label)

    def record_result(
        self,
        trial_index: int,
        *,
        record=None,
        no_record_reason: str | None = None,
        control_plane_container_id: str | None,
    ) -> State:
        """After the unit's lifecycle, recovery included, has finished: its record (or why there
        is none) and the identity observed now."""
        return self._append(
            {
                "type": "result",
                "trial_index": trial_index,
                "record": None if record is None else record_facts(record),
                "no_record_reason": no_record_reason,
                "control_plane_container_id": control_plane_container_id,
            }
        )

    def start_batch(self) -> int:
        number = len(self.state.batches) + 1
        self._append({"type": "start_batch", "batch": number})
        return number

    def stop(self, reason: str) -> State:
        return self._append({"type": "stop", "reason": reason})

    def select_final_five(self) -> list[str]:
        batch = self.state.open_batch
        run_ids = [] if batch is None else list(batch.completed)
        self._append({"type": "select", "run_ids": run_ids})
        return run_ids

    def summary(self) -> dict:
        s = self.state
        return {
            "fault_id": s.fault_id,
            "fault_seed": s.fault_seed,
            "protocol": PROTOCOL,
            "next_trial_index": 0 if not s.units else s.units[-1].label + 1,
            "active_trial_index": None if s.active is None else s.active.label,
            "last_known_control_plane_container_id": s.last_known_id,
            "continuity_unresolved": s.unresolved or s.pending is not None,
            "out_of_band_changes_between_units": s.out_of_band_changes,
            "qualified_by_run_id": None if s.qualified is None else s.qualified[1],
            "stopped": s.stopped,
            "strikes": dict(s.strikes()),
            "selected_run_ids": s.selected,
            "units": [u.view() for u in s.units],
            "batches": [b.view() for b in s.batches],
        }


# --- operator entry point: python -m safeops.analysis.manifest -------------------------------
# Reads only local files: the manifest, the pinned identity record and finalized run records.
# It never contacts the cluster or the provider, and never launches a unit itself: `reserve`
# makes the label durable and prints it; the operator then runs exactly that unit.


def main(argv: list[str] | None = None) -> int:
    import argparse

    from safeops.cluster import load_cluster_config
    from safeops.experiment.records import RUNS_DIR, load_record

    parser = argparse.ArgumentParser(prog="python -m safeops.analysis.manifest")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("status")
    sub.add_parser("observe")
    r = sub.add_parser("reserve")
    r.add_argument("--role", choices=ROLES, required=True)
    res = sub.add_parser("result")
    res.add_argument("--trial-index", type=int, required=True)
    group = res.add_mutually_exclusive_group(required=True)
    group.add_argument("--run-id")
    group.add_argument("--no-record", choices=NO_RECORD_REASONS)
    sub.add_parser("start-batch")
    st = sub.add_parser("stop")
    st.add_argument("--reason", required=True)
    sub.add_parser("select")
    args = parser.parse_args(argv)

    cfg = load_cluster_config()
    path = manifest_path(cfg.state_dir)

    def identity() -> str | None:
        return read_control_plane_id(cfg.state_dir, cfg.cluster_name)

    try:
        if args.command == "init":
            PilotManifest.create(path)
        else:
            m = PilotManifest.load(path)
            if args.command == "observe":
                m.observe_identity(identity())
            elif args.command == "reserve":
                label = m.observe_then_reserve(args.role, identity())
                print(
                    f"reserved trial_index {label} ({args.role}); run exactly: safeops run"
                    f" --fault {PILOT_FAULT_ID} --seed {PILOT_FAULT_SEED} --trial {label}"
                )
            elif args.command == "result":
                record = None
                if args.run_id is not None:
                    record = load_record(Path(RUNS_DIR) / f"{args.run_id}.json")
                m.record_result(
                    args.trial_index,
                    record=record,
                    no_record_reason=args.no_record,
                    control_plane_container_id=identity(),
                )
            elif args.command == "start-batch":
                print(f"started candidate batch {m.start_batch()}")
            elif args.command == "stop":
                m.stop(args.reason)
            elif args.command == "select":
                print(json.dumps(m.select_final_five()))
            print(json.dumps(m.summary(), indent=2))
    except (ManifestError, OSError, ValueError) as exc:
        print(f"pilot manifest: {exc}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
