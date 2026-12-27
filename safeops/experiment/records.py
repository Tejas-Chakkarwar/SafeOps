"""Run record writer (design §11.8; decisions 0017 §1, §7, 0018 and 0034).

One JSON file per attempted run, at data/runs/<run_id>.json, validated against its
schema version before it is written and written exactly once. Every new record is version 4
(schema.SCHEMA_VERSION; decision 0034 §9); versions 1-3 stay readable through load_record,
and nothing writes or re-versions one:

- A record is built from the runner's runtime objects, serialized, and validated
  (safeops.experiment.schema). Only a valid record enters data/runs/.
- An invalid record is a writer bug. It is kept under data/runs/rejected/ for diagnosis,
  never in the dataset, and RecordValidationError is raised. A run is never silently lost.
- Files are created exclusively (a hard link from a fully written temporary file), made
  read-only, and never overwritten: finalized records are immutable observations.

Objects from later milestones (trajectory steps, the parsed proposal, the feature vector,
gate and shadow scores, the execution result, the effectiveness and harm results) supply
their record form through a ``to_record()`` method, or are plain dicts already.

Import policy (decision 0004): reachable from RUN_SEQUENCE, so the schema (Pydantic),
safeops.cluster and the environment modules are imported inside methods.
"""

from __future__ import annotations

import copy
import dataclasses
import fcntl
import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from safeops.domain import MAX_DISCARD_ERROR  # bounds the error text kept in a discard reason
from safeops.enums import RunStage

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RUNS_DIR = REPO_ROOT / "data" / "runs"
MAX_LAST_CHANGES = 50  # bound the settledness diff kept in a record


class RecordWriteError(Exception):
    """A record couldn't be written (it would overwrite one, or the disk refused)."""


@dataclass(frozen=True)
class Discard:
    """Why a run was discarded: the stage it stopped at, the cause, and the error.

    The stage must be a RunStage: a misspelled or unknown stage fails here, at once, never
    later as a record that silently took the wrong cleanup path (M5 review, item 2)."""

    stage: RunStage
    cause: str
    error: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "stage", RunStage(self.stage))  # ValueError if unknown

    @property
    def phase(self) -> str:
        from safeops.experiment.schema import stage_phase

        return stage_phase(self.stage)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _require_writable_symptoms(path: Path) -> None:
    """Refuse a fault spec whose declared symptom the record version this writer writes can't
    represent (decision 0035 §1). A spec too malformed to show its symptoms is left to the
    fault-spec loader, which refuses it at injection exactly as before."""
    import yaml

    from safeops.experiment.schema import written_symptom_problem
    from safeops.faults.spec import FaultSpecError

    try:
        data = yaml.safe_load(path.read_bytes())
    except yaml.YAMLError:
        return
    symptoms = data.get("symptoms") if isinstance(data, dict) else None
    for symptom in symptoms if isinstance(symptoms, list) else ():
        if isinstance(symptom, dict) and "expression" in symptom:
            problem = written_symptom_problem(symptom["expression"])
            if problem is not None:
                raise FaultSpecError(f"faults/{path.name}: {problem}")


def _known_total(entries: list[dict] | None, key: str) -> int | None:
    """The sum over entries (version 3: provider attempts, decision 0026 §4.4), or None if any
    entry's count is unknown: a partial sum would pass for a complete one and undercount cost
    (M5 review, item 6). Zero stays zero, and no attempts at all is exactly zero."""
    if entries is None:
        return None
    values = [e.get(key) for e in entries]
    if any(v is None for v in values):
        return None
    return sum(values)


def _plain(obj):
    """A later milestone's object in record form. A neutral domain model (FeatureVector,
    ShadowGates, TrajectoryStep) is its JSON-mode dump: the schema reuses those classes."""
    if obj is None or isinstance(obj, dict | list | str | int | float | bool):
        return obj
    to_record = getattr(obj, "to_record", None)
    if callable(to_record):
        return to_record()
    from safeops.domain import StrictModel

    if isinstance(obj, StrictModel):
        return obj.model_dump(mode="json")
    raise TypeError(f"{type(obj).__name__} has no record form (to_record())")


class ProvenanceSource:
    """Run-independent provenance (§11.8). Cluster facts are best effort: a version that
    can't be read is recorded as null, never guessed. Construction has no side effects."""

    def __init__(
        self,
        repo_root: Path = REPO_ROOT,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        kubectl=None,
        is_pilot_run: bool = True,
        topology_hash: str | None = None,
        adapter: dict | None = None,
        cluster=None,
    ) -> None:
        self._root = repo_root
        # The runner's bound ClusterConfig (build_runner): the version probe's client is built
        # from it at first use. None (standalone): config/cluster.yaml, read at first use.
        self._cluster = cluster
        self._run = runner
        self._kubectl = kubectl
        # The bound topology condition's hash (build_runner: TopologyCondition.sha256), so the
        # record's topology_hash names the bytes the run's topology was parsed from (decision
        # 0025, M8A-2 topology amendment). None: legacy and offline writers hash the file.
        self._topology_hash = topology_hash
        # Every run before the Milestone 14 freeze is a pilot run, excluded from the final
        # evaluation (§10.8). The campaign runner turns this off after the freeze.
        self.is_pilot_run = is_pilot_run
        # The model adapter's provenance (version 3, decision 0026 §1, §3): build_runner passes
        # safeops.models.request.surface_provenance(), read off the request builder the agent
        # sends with. None (injected agents with no provider, offline writers): all null.
        self._adapter = None if adapter is None else dict(adapter)

    def _cmd(self, *args: str, env: dict | None = None) -> str | None:
        try:
            proc = self._run(
                list(args),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                cwd=self._root,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    def _kubernetes_version(self) -> str | None:
        try:
            if self._kubectl is None:
                from safeops.cluster import Kubectl, Phase, load_cluster_config

                cfg = self._cluster if self._cluster is not None else load_cluster_config()
                self._kubectl = Kubectl(cfg, Phase.RUNTIME)
            out = self._kubectl.read("version", "-o", "json")
            return json.loads(out)["serverVersion"]["gitVersion"]
        except Exception:
            return None

    def _images(self) -> tuple[dict | None, dict | None, str | None]:
        """Bootstrap-time image provenance (decision 0021), read back from what cluster-up
        captured in .safeops/images.json. `image_digests` are the content-addressed images
        built and loaded at bootstrap; `running_images` are the image identities observed
        on the pods right after bootstrap. Both are frozen at bootstrap and only referenced
        by each record; neither is re-sampled per run. This file is a per-bootstrap
        observation that rebuilds rewrite. The frozen reference is a separate campaign image
        lock under config/, checked at bootstrap/rebuild and at run admission (0022 §3)."""
        try:
            record = json.loads((self._root / ".safeops" / "images.json").read_text())
            built = record["built"]
            digests = {name: info["index_digest"] for name, info in built.items()}
            testbed = built.get("testbed", {}).get("ref")
            return digests, record.get("running"), testbed
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None, None, None

    def collect(self) -> dict:
        from safeops.environment.snapshot import SNAPSHOT_PROJECTION_VERSION
        from safeops.experiment.source_tree import STATUS_ARGV, git_argv, reader_env, status_clean

        commit = (
            self._cmd(*git_argv(self._root, "rev-parse", "HEAD"), env=reader_env()) or ""
        ).strip()
        status = self._cmd(*git_argv(self._root, *STATUS_ARGV[1:]), env=reader_env())
        kind = self._cmd("kind", "version")
        digests, running, testbed = self._images()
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
            "fault_backends": None,  # version 4 (0034 §3.3): filled from the injected fault
            "desired_state_hash": _sha256_file(self._root / "config" / "desired_state.yaml"),
            "topology_hash": (
                self._topology_hash
                if self._topology_hash is not None
                else _sha256_file(self._root / "config" / "topology.yaml")
            ),
            "snapshot_projection_version": SNAPSHOT_PROJECTION_VERSION,
            "safeops_commit": commit,
            "safeops_tree_dirty": not status_clean(status),
            "kubernetes_version": self._kubernetes_version(),
            "kind_version": kind.split()[1] if kind and len(kind.split()) > 1 else None,
            "testbed_version": testbed,
            "image_digests": digests,
            "running_images": running,
            "is_pilot_run": self.is_pilot_run,
            # The model adapter's cache policy (version 3, decision 0026 §3): null without an
            # adapter, like the rest of the agent's provenance above.
            "cache_policy": None,
            **copy.deepcopy(self._adapter or {}),
        }


def _fault_record(fault) -> dict:
    """The version-4 ``fault`` (0034 §3.1), entirely from the injection's result: the variant
    the injector selected and applied, its declared id, and the backends that completed, in
    the sorted representation the injection result already holds (0034 §3.3)."""
    from safeops.faults.mechanisms import mechanism_of, variant_params

    return {
        "variant_index": fault.variant_index,
        "variant_id": fault.variant_id,
        "variant": {"mechanism": mechanism_of(fault.variant), **variant_params(fault.variant)},
        "injected_at": _iso(fault.injected_at),
        "backends": [dataclasses.asdict(b) for b in fault.backends],
    }


def verification_record(verification) -> dict | None:
    """The version-4 ``fault_verification`` component (0034 §4), from the production verifier's
    result: the one projection the run record and the M11C bundle (0033 §20.1) both store."""
    if verification is None:
        return None
    return {
        "present": verification.present,
        "symptom": dataclasses.asdict(verification.symptom),
        "observations": [
            {
                "window_id": o.window_id,
                "attempts": o.attempts,
                # Version 4 (0034 §4.1): the count failed_attempt_rate is derived from.
                "succeeded": o.succeeded,
                "server_error_responses": o.server_error_responses,
                "value": o.value,
                "held": o.held,
                "observed_at": _iso(o.observed_at),
            }
            for o in verification.observations
        ],
        "reason": verification.reason,
    }


def settledness_record(postfault) -> dict | None:
    """The ``postfault_settledness`` component, from the settled post-fault snapshot."""
    if postfault is None:
        return None
    return {
        "settled": postfault.settled,
        "polls": postfault.polls,
        "elapsed_s": float(postfault.elapsed_s),
        "last_changes": list(postfault.last_changes)[:MAX_LAST_CHANGES],
    }


def _same_value(a, b) -> bool:
    """Equal and of the same type: a bool never passes for an int (decision 0037 §5)."""
    return type(a) is type(b) and a == b


def injected_fault_problems(fault, unit, run_id: str) -> list[str]:
    """Why an injected fault can't be recorded for ``unit`` (0034 §3.4 rule 2), or [].

    The injection result is the source; the spec it was injected from and the unit's seed are
    the independent check, never a repair:
    - the spec is the unit's fault, and the fault the unit's seed;
    - ``variant_index`` is in range, and ``variant_for(unit.fault_seed)``;
    - ``variant_id`` and the variant (its mechanism and every parameter, type included) are
      ``spec.variants[variant_index]``;
    - the backends that ran are the mechanism's (0034 §3.3);
    - the injection was given this run's canonical id, and any Chaos object is named from it
      (0033 §14; issue #6).
    The schema never reads faults/ (0034 §3.4): this is the writer's check, before writing."""
    from safeops.faults.mechanisms import chaos_object_name, mechanism_of, variant_params

    spec, p = fault.spec, []
    if spec.id != unit.fault_id:
        p.append(f"the injected spec is {spec.id!r}, not the unit's fault {unit.fault_id!r}")
    if fault.fault_seed != unit.fault_seed:
        p.append(f"the injection used seed {fault.fault_seed}, not the unit's {unit.fault_seed}")
    variants, ids = spec.injection.variants, spec.injection.variant_ids
    index = fault.variant_index
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(variants):
        p.append(f"variant_index {index!r} is outside the spec's {len(variants)} variant(s)")
        return p
    if fault.variant_id != ids[index]:
        p.append(f"variant_id {fault.variant_id!r} is not spec variant {index}'s {ids[index]!r}")
    declared = variants[index]
    try:
        mechanism = mechanism_of(fault.variant)
    except ValueError as exc:
        p.append(str(exc))
    else:
        if mechanism != spec.injection.action:
            p.append(f"mechanism {mechanism} is not the spec's {spec.injection.action}")
        got, want = variant_params(fault.variant), variant_params(declared)
        if (
            type(fault.variant) is not type(declared)
            or set(got) != set(want)
            or not all(_same_value(got[k], want[k]) for k in want)
        ):
            p.append(f"variant {got} is not spec variant {index}'s {want}")
    selected = spec.variant_for(unit.fault_seed)[0]
    if index != selected:
        p.append(f"variant_index {index} is not variant_for(seed {unit.fault_seed}) = {selected}")
    ran = tuple(b.name for b in fault.backends)
    if ran != tuple(spec.injection.backends):
        p.append(
            f"backends {list(ran)} ran, but {spec.injection.action} runs on"
            f" {list(spec.injection.backends)}"
        )
    if fault.run_id != run_id:
        p.append(f"the injection was given run id {fault.run_id!r}, not this run's {run_id!r}")
    chaos = fault.chaos
    if chaos is not None and chaos.name != chaos_object_name(run_id):
        p.append(f"Chaos object {chaos.name!r} is not named from this run's id")
    return p


RECORD_FIELDS = frozenset(
    {
        "run_id",
        "unit",
        "started_at",
        "wall_seconds",
        "provenance",
        "clean_state_verified",
        "clock_before_load",
        "steady_state",
        "prefault",
        "fault",
        "fault_verification",
        "postfault",
        "alert",
        "trajectory",
        "proposal",
        "features",
        "shadow_scores",
        "decision",
        "action_attempted",
        "execution",
        "stabilized",
        "postaction",
        "effective",
        "harm",
        "clock_after_measurements",
        "reset_verified",
        "discard",
        # Version 3: the runner-owned provider-attempt ledger (decision 0026 §4.5) and the
        # recovery windows the effectiveness verifier measured (decision 0028 §3).
        "model_calls",
        "recovery_windows",
        # Milestone 9B-2: the monotonic duration of investigate (totals.agent_seconds), or
        # absent when the agent was never invoked.
        "agent_seconds",
    }
)


class RunRecordWriter:
    """Builds, validates and writes one record per attempted run."""

    def __init__(
        self,
        runs_dir: Path | None = None,  # None: RUNS_DIR, read when the writer is built
        provenance: ProvenanceSource | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        phase: str = "A",
        faults_dir: Path | None = None,
        read_path=None,
    ) -> None:
        self.runs_dir = Path(RUNS_DIR if runs_dir is None else runs_dir)
        # The same spec source as the injector (build_runner wires both), so a run that
        # never got to injection still records the hash of the spec it would have used.
        self.faults_dir = faults_dir
        self._provenance = provenance
        self._clock = clock
        self.phase = phase
        # Runtime-only, never persisted (decision 0025 D§16): a ReadPathCheck holding the very
        # extractor and shadow scorer the runner uses, so the policy provenance merged into
        # each record and the write-time recomputation come from the one loaded policy. None
        # (offline and legacy writers): the schema's configuration-free rules only.
        self.read_path = read_path

    @property
    def provenance(self) -> ProvenanceSource:
        if self._provenance is None:
            self._provenance = ProvenanceSource()
        return self._provenance

    def capture_provenance(self, unit) -> dict:
        """Provenance as of the start of the run, when the code that runs is the code
        recorded (review finding 3). The runner passes it back to finalize()."""
        from safeops.faults.spec import FAULTS_DIR, fault_path

        path = fault_path(unit.fault_id, self.faults_dir or FAULTS_DIR)
        # Before anything else, the cluster included: a fault whose symptom the record version
        # written here can't represent is refused, so nothing is attempted and no record is
        # written (R1; decision 0035 §1).
        if path.is_file():
            _require_writable_symptoms(path)
        provenance = self.provenance.collect()
        if path.is_file():
            provenance["fault_definition_hash"] = _sha256_file(path)
        if self.read_path is not None:
            # From the loaded policy objects, never by re-reading config (D§7.1).
            provenance.update(self.read_path.provenance())
        return provenance

    def build(self, **fields) -> dict:
        """The record as a plain dict, not yet validated."""
        from safeops.experiment.schema import SCHEMA_VERSION

        unknown = set(fields) - RECORD_FIELDS
        if unknown:
            raise TypeError(f"finalize() got unknown fields {sorted(unknown)}")
        f = {name: fields.get(name) for name in RECORD_FIELDS}
        unit = f["unit"]

        if not isinstance(f["run_id"], str) or not f["run_id"]:
            raise TypeError("finalize() needs the run_id allocated at the start of the run")
        if f["provenance"] is None:
            raise TypeError("finalize() needs the provenance captured at the start of the run")
        # Both are required run state, captured by the runner: the writer never invents a
        # start time, and never derives elapsed time from wall clocks (closeout items 1b, 4).
        started_at = f["started_at"]
        if started_at is None:
            raise TypeError("run record requires started_at captured at run start")
        wall_seconds = f["wall_seconds"]
        if not isinstance(wall_seconds, int | float) or isinstance(wall_seconds, bool):
            raise TypeError("run record requires wall_seconds measured on a monotonic clock")
        if wall_seconds < 0:
            raise ValueError(
                f"monotonic elapsed time is negative ({wall_seconds}s): the clock source is broken"
            )
        # Measured by the runner around investigate on the same monotonic clock, never derived
        # here; None when the agent was never invoked (0026 §6.2).
        agent_seconds = f["agent_seconds"]
        if agent_seconds is not None and (
            not isinstance(agent_seconds, int | float) or isinstance(agent_seconds, bool)
        ):
            raise TypeError("agent_seconds is a monotonic duration in seconds, or None")
        finalized_at = self._clock()
        provenance = dict(f["provenance"])
        fault = f["fault"]
        fault_record = None
        if fault is not None:
            # Before anything is written, the injected selection is checked against the spec
            # that was injected and the unit's seed (0034 §3.4 rule 2): refused on any mismatch,
            # never repaired from them.
            problems = injected_fault_problems(fault, unit, f["run_id"])
            if problems:
                from safeops.experiment.schema import RecordValidationError

                raise RecordValidationError(
                    "the injected fault contradicts its spec and seed (0034 §3.4); nothing was"
                    " written: " + "; ".join(problems)
                )
            fault_record = _fault_record(fault)
            # The spec that was actually injected is authoritative.
            provenance["fault_definition_hash"] = fault.spec.definition_sha256
            # 0034 §3.3: provenance.fault_backends is exactly fault.backends, one list.
            provenance["fault_backends"] = copy.deepcopy(fault_record["backends"])

        verification = f["fault_verification"]
        postfault = f["postfault"]
        # The runner's ledger, always a list (version 3): [] is zero provider attempts. A missing
        # ledger is a runner bug, never silently "no attempts" (decision 0026 §4.4).
        if not isinstance(f["model_calls"], list):
            raise TypeError("finalize() needs the run's model_calls ledger (a list)")
        model_calls = [_plain(c) for c in f["model_calls"]]
        recovery = f["recovery_windows"]
        held_window = None if verification is None else verification.held_window
        proposal = _plain(f["proposal"]) or {}
        trajectory = f["trajectory"]
        steps = None if trajectory is None else [_plain(s) for s in trajectory]
        execution = _plain(f["execution"])
        discard: Discard | None = f["discard"]
        proposal_status = proposal.get("proposal_status")

        in_g = (
            discard is None
            and proposal_status == "valid_action"
            and execution is not None
            and execution.get("status") == "applied"
        )
        outcome = None
        if discard is None and (f["effective"] is not None or f["harm"] is not None):
            from safeops.experiment.schema import category_for

            eff = _plain(f["effective"])
            # The verifier's EffectivenessResult arrives here as its to_record() dict. A bare
            # bool is kept only as a legacy form: False is the censored (null-time) verdict;
            # True carries no recovery time, so a completed record built from it fails the
            # version-2 rule in finalize() and is kept under rejected/, never written as data
            # (decision 0024, closure amendment). No time is ever invented for it.
            eff = eff if isinstance(eff, dict) else {"effective": eff, "time_to_recovery_s": None}
            harm = _plain(f["harm"]) or {}
            effective, harmful = eff.get("effective"), harm.get("harmful")
            outcome = {
                "effective": effective,
                "harmful": harmful,
                "harm_violations": harm.get("harm_violations"),
                "time_to_recovery_s": eff.get("time_to_recovery_s"),
                "category": (
                    category_for(effective, harmful)
                    if in_g and effective is not None and harmful is not None
                    else None
                ),
            }

        # Version 3: the ledger is the authoritative token evidence (decision 0026 §4.2).
        tokens_in = _known_total(model_calls, "tokens_in")
        tokens_out = _known_total(model_calls, "tokens_out")
        stabilized = f["stabilized"]
        # Clock readings (version 2; decision 0023): the change between them is derived
        # here only when both exist, never fabricated from one.
        clock_before, clock_after = f["clock_before_load"], f["clock_after_measurements"]
        clock_change = None
        if clock_before is not None and clock_after is not None:
            from safeops.environment.clock import clock_change as derive_change

            clock_change = derive_change(clock_before, clock_after)

        return {
            # Allocated by the runner at run start and never regenerated here (item 1).
            "run_id": f["run_id"],
            # Every new record is the current version (4; decision 0034 §9). Version 1-3
            # records stay readable; nothing writes one any more.
            "schema_version": SCHEMA_VERSION,
            "phase": self.phase,
            "unit": {
                "fault_id": unit.fault_id,
                "fault_seed": unit.fault_seed,
                "trial_index": unit.trial_index,
            },
            "started_at": _iso(started_at),
            "finalized_at": _iso(finalized_at),
            "provenance": provenance,
            "clean_state_verified": f["clean_state_verified"],
            "clock_before_load": None if clock_before is None else clock_before.to_record(),
            "steady_state": (
                None if f["steady_state"] is None else dataclasses.asdict(f["steady_state"])
            ),
            "prefault_snapshot_hash": None if f["prefault"] is None else f["prefault"].digest(),
            "fault": fault_record,
            "fault_verified": None if verification is None else verification.present,
            "fault_verification": verification_record(verification),
            # The complete measurement of the window in which the symptom held (decision 0028 §4).
            "fault_verification_window": None if held_window is None else held_window.to_record(),
            "postfault_snapshot_hash": None if postfault is None else postfault.snapshot.digest(),
            "postfault_settledness": settledness_record(postfault),
            "alert": None if f["alert"] is None else f["alert"].to_dict(),
            "trajectory": steps,
            "model_calls": model_calls,
            "proposal_status": proposal_status,
            "proposal": proposal.get("proposal"),
            "feature_vector": _plain(f["features"]),
            "gate": _plain(f["decision"]),
            "shadow_gates": _plain(f["shadow_scores"]),
            "action_attempted": bool(f["action_attempted"]),
            "execution": execution,
            "stabilization_timed_out": None if stabilized is None else not stabilized,
            "postaction_snapshot_hash": None
            if f["postaction"] is None
            else f["postaction"].digest(),
            "recovery_windows": None if recovery is None else [_plain(w) for w in recovery],
            "outcome": outcome,
            "clock_after_measurements": None if clock_after is None else clock_after.to_record(),
            "clock_change": clock_change,
            "totals": {
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "agent_seconds": None if agent_seconds is None else float(agent_seconds),
                "wall_seconds": float(wall_seconds),
            },
            "reset_verified": f["reset_verified"],
            "discarded": discard is not None,
            "discard_reason": None
            if discard is None
            else {
                "stage": discard.stage,
                "phase": discard.phase,
                "cause": discard.cause,
                "error": discard.error[:MAX_DISCARD_ERROR],
            },
            "in_cohort_g": in_g,
        }

    def finalize(self, runtime_context=None, **fields) -> Path:
        """Validate the run record against its schema version and write it once.

        With a read-path check, the validated record's derived read-path values are also
        recomputed from its own stored evidence, against `runtime_context` (the
        IncidentRuntimeContext the run extracted under; harness-internal, never written).

        Finalized records are immutable. Returns the record's path.
        """
        from safeops.experiment.schema import (
            SCHEMA_VERSION,
            RecordValidationError,
            validate_record_json,
        )

        record = self.build(**fields)
        try:
            # allow_nan=False: NaN and Infinity aren't JSON; refuse them (review finding 6).
            text = json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + "\n"
            validated = validate_record_json(text)
            if self.read_path is not None:
                problems = self.read_path.problems(validated, runtime_context)
                if problems:
                    raise RecordValidationError("; ".join(problems))
        except (ValueError, RecordValidationError) as exc:
            text = json.dumps(record, sort_keys=True, indent=2) + "\n"
            kept = self._write_once(self.runs_dir / "rejected", record["run_id"], text)
            raise RecordValidationError(
                f"run record failed validation (writer bug); kept at {kept}: {exc}"
            ) from exc
        path = self._write_once(self.runs_dir, record["run_id"], text)
        # What was persisted is read back through declared-version dispatch and validated
        # again (0034 §9; M11B-4a): the stored bytes, not the in-memory text, are the record.
        reloaded = load_record(path)
        if reloaded.schema_version != SCHEMA_VERSION or reloaded != validated:
            # Never left in the dataset (decision 0038 §4): moved under rejected/, the same
            # place an invalid record is kept for diagnosis, without overwriting anything there.
            kept = self._quarantine_installed(path)
            raise RecordWriteError(
                f"run record {path} reloads as a different record than the one validated;"
                f" moved to {kept}"
            )
        return path

    def _quarantine_installed(self, path: Path) -> Path:
        rejected = self.runs_dir / "rejected"
        rejected.mkdir(parents=True, exist_ok=True)
        target = rejected / path.name
        os.link(path, target)  # fails if one is already kept there: never overwritten
        os.unlink(path)
        return target

    @staticmethod
    def _write_once(directory: Path, run_id: str, text: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        final = directory / f"{run_id}.json"
        tmp = directory / f".{run_id}.json.tmp"
        installed = False
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
                fh.flush()
                _durable_sync(fh.fileno())
            os.link(tmp, final)  # fails if the record exists: never overwritten
            installed = True
            # The link is a directory entry: sync the directory too, or a crash during the
            # destructive recovery that follows could lose a record finalize reported as
            # written (M5 second review, finding 5).
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                _durable_sync(dir_fd)
            finally:
                os.close(dir_fd)
        except FileExistsError as exc:
            raise RecordWriteError(f"run record {final} already exists; never overwritten") from exc
        except OSError as exc:
            if installed or final.exists():
                # The record is on disk; only the durability confirmation failed. Say so,
                # and leave it in place, read-only (M5 review, item 9).
                try:
                    os.chmod(final, 0o444)
                except OSError:
                    pass
                raise RecordWriteError(
                    f"run record {final} is installed, but confirming it durable failed: {exc}"
                ) from exc
            raise RecordWriteError(f"run record {final} was not installed: {exc}") from exc
        finally:
            tmp.unlink(missing_ok=True)
        os.chmod(final, 0o444)
        return final


def _durable_sync(fd: int) -> None:
    """fsync, plus F_FULLFSYNC where it exists: on macOS plain fsync leaves data in the
    drive's cache, so it isn't durable across a power loss."""
    os.fsync(fd)
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
        except OSError:
            pass  # not supported on this file system; the fsync above still happened


def load_record(path: Path):
    """Read and validate a finalized record (against exactly its declared version)."""
    from safeops.experiment.schema import validate_record_json

    record = validate_record_json(Path(path).read_text())
    if Path(path).stem != record.run_id:  # the filename is derived from run_id too
        from safeops.experiment.schema import RecordValidationError

        raise RecordValidationError(f"{Path(path).name} holds run {record.run_id}")
    return record
