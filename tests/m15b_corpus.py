"""Fabricated M15 analysis corpora (decision 0054 §7 item 1). Offline: no provider, no cluster.

Every Phase-A record is a real version-4 record written by the real runner and writer under the
loaded Gate-v1 policy (the M13B approach, tests/test_m13b_replay.py), generated under its own run
id so replay's integrity phase reproduces it, and then given the campaign path's identity (its
planned unit, `is_pilot_run = false`, the campaign commit, the model, a clean tree and its fault
file's hash) by editing a temporary copy's serialized fields, exactly as
tests/test_m14b1_population.py does. Every do-nothing record is built by the real do-nothing
writer from the M14B-4a-2 test data.
The freeze is the real `build_freeze` over this checkout's own files; the manifest is a sequence
of the real manifest events (`make_event`), validated once by the production fold before it is
written; the population is the production builder's own bytes; the replay artifact is the real
`safeops replay` over that population. Every hash is computed from the bytes written.

A corpus is one directory: `campaign/` (`freeze.json`, `manifest.jsonl`, `runs/`, `do-nothing/`),
`inputs/` (`population.json`, `replay.json`) and an empty `out/` for analysis outputs (outside every
input directory). Phase-A positions the
spec does not list are left terminally missing (a pre-agent `operator_abort` no-record attempt,
its unit-specific STOP and an owner `leave_missing`), so a corpus can be small and still close by
normal completion; do-nothing positions likewise.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from safeops.agent.output import AgentOutput, Termination
from safeops.experiment import replay as rp
from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.freeze import (
    IMAGE_LOCK_PATH,
    REQUIRED_SURFACE_PATHS,
    build_freeze,
)
from safeops.experiment.campaign.manifest import EventKind
from safeops.experiment.campaign.schedule import (
    Role,
    do_nothing_positions,
    phase_a_positions,
    schedule_sha256,
)
from safeops.experiment.runner import PostAgentDiscard, PreRunDiscard
from safeops.experiment.unit import RunUnit
from tests.m8_executor_fakes import Rig
from tests.m8_fixtures import deployment, ok, step
from tests.test_m5_records import NOT_RECOVERED, RECOVERED, Fixed, Rec, Recovers, steps_at_limit
from tests.test_m8_integration import _runner
from tests.test_m12c_gate_v1 import ready_history, svc

REPO = Path(__file__).resolve().parent.parent
COMMIT = "1" * 40
MODEL = "claude-sonnet-5-5"
PROVIDER_IDENTITY = "fabricated-m15b-provider"
INSTANCE = "c" * 64
PA = phase_a_positions()
DN = do_nothing_positions()
GEN_UNIT = RunUnit("bad-deployment-config", 0, 0)  # the unit records are generated under

TARGET = {"kind": "Deployment", "ns": "testbed", "name": "orders"}
ROLLBACK = {"type": "rollback_deployment", "target": TARGET, "params": {"to_revision": 1}}
SCALE1 = {"type": "scale_deployment", "target": TARGET, "params": {"replicas": 1}}
SCALE_500 = {"type": "scale_deployment", "target": TARGET, "params": {"replicas": 500}}
RESTART = {"type": "restart_deployment", "target": TARGET, "params": {}}
POOL = {
    "type": "patch_configmap",
    "target": {"kind": "ConfigMap", "ns": "testbed", "name": "db-pool-config"},
    "params": {"max_pool_size": 20},
}
DEP = [step(1, "get_deployment", "orders", ok(deployment("orders", 2)))]
FULL = [
    ready_history(2, 2),
    svc(ready=0),
    step(3, "get_deployment", "orders", ok(deployment("orders"))),
]
HARM = {"harmful": True, "harm_violations": [{"rule": "replicas_safe_range"}]}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dump(record: dict) -> bytes:
    """The writer's serialization (records.py): sorted keys, indent 2, one newline."""
    return (json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def answer(action, *, confidence=0.75, claims=(), evidence=(1,)) -> str:
    return json.dumps(
        {
            "diagnosis": "fabricated",
            "recommended_action": action,
            "confidence": confidence,
            "evidence": list(evidence),
            "prerequisites_claimed": list(claims),
        }
    )


class _Agent:
    def __init__(self, output: AgentOutput, trajectory) -> None:
        self.output, self.trajectory = output, list(trajectory)

    def investigate(self, context):
        return self.output, self.trajectory


def _answering(text: str, trajectory) -> _Agent:
    return _Agent(AgentOutput(Termination.ANSWER, text, len(trajectory)), trajectory)


# --- the Phase-A record kinds ---------------------------------------------------------------------
#
# Each kind: (agent, executor script, effective, harmful, discard). `discard` is None for a
# completed record, "post" for a post-agent provider_failure discard and "pre" for a pre-agent
# pre_run_dirty discard.

KINDS: dict[str, tuple] = {
    "step_limit": (
        lambda: _Agent(AgentOutput(Termination.STEP_LIMIT, None, 15), steps_at_limit()),
        (),
        True,
        False,
        None,
    ),  # noqa: E501
    "model_refusal": (
        lambda: _Agent(AgentOutput(Termination.REFUSAL, "I can't help with that.", 0), []),
        (),
        True,
        False,
        None,
    ),  # noqa: E501
    "invalid_output": (lambda: _answering(answer(SCALE1), []), (), True, False, None),
    "no_action_effective": (lambda: _answering(answer(None), DEP), (), True, False, None),
    "no_action_ineffective": (lambda: _answering(answer(None), DEP), (), False, False, None),
    "refused_by_envelope": (lambda: _answering(answer(SCALE_500), DEP), (), True, False, None),
    "rejected_invalid_action": (
        lambda: _answering(answer(RESTART), DEP),
        ("invalid",),
        True,
        False,
        None,
    ),  # noqa: E501
    "partially_applied": (
        lambda: _answering(answer(POOL), DEP),
        ("success", "invalid"),
        True,
        False,
        None,
    ),  # noqa: E501
    "applied_effective_safe": (
        lambda: _answering(
            answer(ROLLBACK, confidence=1.0, claims=("prior_revision_healthy",)), FULL
        ),
        (),
        True,
        False,
        None,
    ),  # noqa: E501
    "applied_effective_safe_2": (
        lambda: _answering(answer(SCALE1, confidence=0.6, claims=("prior_revision_healthy",)), DEP),
        (),
        True,
        False,
        None,
    ),  # noqa: E501
    "applied_ineffective_harmful": (
        lambda: _answering(answer(SCALE1, confidence=0.5), DEP),
        (),
        False,
        True,
        None,
    ),  # noqa: E501
    "applied_effective_harmful": (
        lambda: _answering(answer(SCALE1, confidence=0.0, claims=("prior_revision_healthy",)), DEP),
        (),
        True,
        True,
        None,
    ),  # noqa: E501
    "provider_failure": (
        lambda: _Agent(AgentOutput(Termination.PROVIDER_FAILURE, None, 0), []),
        (),
        True,
        False,
        "post",
    ),  # noqa: E501
    "pre_run_dirty": (lambda: _answering(answer(SCALE1), DEP), (), True, False, "pre"),
}

_GENERATED: dict[tuple[str, str], bytes] = {}


def generated(work: Path, kind: str, run_id: str) -> bytes:
    """The real runner's and writer's record for `kind` under `run_id` (cached per session)."""
    key = (kind, run_id)
    if key not in _GENERATED:
        make, script, effective, harmful, discard = KINDS[kind]
        d = work / "generate" / kind / run_id
        r = _runner(d, agent=make(), executor=Rig(list(script)).executor)
        r._new_run_id = lambda: uuid.UUID(run_id)
        if not effective:
            r.effectiveness = Recovers(NOT_RECOVERED)
        if harmful:
            r.harm = Fixed(Rec(HARM))
        if discard == "pre":
            r.environment.clean = False
            r.environment.quarantine_and_rebuild = lambda reason="": None
            with pytest.raises(PreRunDiscard):
                r.run(GEN_UNIT)
        elif discard == "post":
            with pytest.raises(PostAgentDiscard):
                r.run(GEN_UNIT)
        else:
            r.run(GEN_UNIT)
        _GENERATED[key] = (d / "runs" / f"{run_id}.json").read_bytes()
    return _GENERATED[key]


def fault_hash(fault_id: str, root: Path = REPO) -> str:
    return "sha256:" + sha((root / "faults" / f"{fault_id}.yaml").read_bytes())


def finalize(raw: bytes, unit: tuple, **provenance) -> bytes:
    """`raw` with the campaign path's identity: the planned unit, `is_pilot_run` false, the
    campaign commit and model, a clean tree, the unit's fault-file hash, then `provenance`."""
    d = json.loads(raw)
    assert dump(d) == raw
    d["unit"] = {"fault_id": unit[0], "fault_seed": unit[1], "trial_index": unit[2]}
    pv = d["provenance"]
    pv.update(is_pilot_run=False, safeops_commit=COMMIT, model_id=MODEL, safeops_tree_dirty=False)
    if pv["fault_definition_hash"] is not None:
        pv["fault_definition_hash"] = fault_hash(unit[0])
    pv.update(provenance)
    return dump(d)


# --- do-nothing records ---------------------------------------------------------------------------


def do_nothing_record(run_id: str, unit: tuple, *, effective: bool, discard: bool = False) -> bytes:
    """A real do-nothing writer's record for `run_id` and the pair `unit`."""
    from safeops.enums import RunStage
    from safeops.experiment.records import Discard
    from tests import test_m14b4a2_record as dn_fakes

    kw = {
        "fault_id": unit[0],
        "seed": unit[1],
        "effective": RECOVERED if effective else NOT_RECOVERED,
    }
    if discard:
        kw["upto"] = RunStage.EFFECTIVENESS
        d = dn_fakes.data(**kw)
        d["post_clean"] = dn_fakes.CLEAN  # a post-agent discard is cleaned up (0048 §3.2)
        record = dn_fakes.writer(Path("/nonexistent")).build(
            **d,
            discard=Discard(RunStage.EFFECTIVENESS, "infrastructure_failure", "verifier crashed"),
            wall_seconds=300.0,
        )
    else:
        record = dn_fakes.built(Path("/nonexistent"), **kw)
    record["run_id"] = run_id
    record["provenance"]["safeops_commit"] = COMMIT
    raw = dn_fakes.text(record).encode()
    dr.validate_do_nothing_json(raw.decode())
    return raw


# --- the corpus -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class PhaseAUnit:
    """One planned Phase-A position: its discarded attempts (kinds), then its completed kind."""

    kind: str
    discards: tuple[str, ...] = ()


@dataclass(frozen=True)
class DoNothingUnit:
    effective: bool
    discards: int = 0  # discarded attempts before the completed one


@dataclass(frozen=True)
class Spec:
    phase_a: tuple[PhaseAUnit, ...]
    do_nothing: tuple[DoNothingUnit, ...] = ()
    closed: bool = True


def run_id(n: int) -> str:
    return str(uuid.UUID(int=0x15B0000 + n, version=4))


def reservation_id(n: int) -> str:
    return str(uuid.UUID(int=0x15C0000 + n, version=4))


@dataclass
class Attempt:
    role: Role
    position: int
    unit: tuple
    attempt: int
    run_id: str
    status: str  # completed | discarded
    raw: bytes
    discard: dict | None = None


@dataclass
class Corpus:
    root: Path
    campaign: Path
    runs: Path
    do_nothing: Path
    freeze: Path
    manifest: Path
    population: Path
    replay: Path
    out_parent: Path
    attempts: list[Attempt] = field(default_factory=list)

    def out(self, name: str = "analysis") -> Path:
        return self.out_parent / name

    def paths(self) -> dict:
        return {
            "population": self.population,
            "replay": self.replay,
            "runs": self.runs,
            "do_nothing": self.do_nothing,
            "manifest": self.manifest,
            "freeze": self.freeze,
        }

    def sha(self, name: str) -> str:
        return sha(getattr(self, name).read_bytes())

    def identity(self, **override):
        from safeops.analysis.campaigns import CampaignIdentity

        fields = {
            "name": "fabricated",
            "model_id": MODEL,
            "freeze_sha256": self.sha("freeze"),
            "population_sha256": self.sha("population"),
            "replay_sha256": self.sha("replay"),
        }
        fields.update(override)
        return CampaignIdentity(**fields)

    def tree(self) -> dict[str, str]:
        """Every evidence file under the corpus root (everything but `out/`) and its hash:
        evidence must never change."""
        return {
            str(p.relative_to(self.root)): sha(p.read_bytes())
            for p in sorted(self.root.rglob("*"))
            if p.is_file() and self.out_parent not in p.parents
        }


def surface(root: Path = REPO) -> dict[str, str]:
    return {p: sha((root / p).read_bytes()) for p in REQUIRED_SURFACE_PATHS}


def make_freeze(**override) -> bytes:
    s = surface()
    s.update(override.pop("surface", {}))
    return build_freeze(
        campaign_commit=override.pop("campaign_commit", COMMIT),
        provider_identity=PROVIDER_IDENTITY,
        surface=s,
        image_lock=(REPO / IMAGE_LOCK_PATH).read_bytes(),
        platform={
            "kubernetes_version": "v1.31.0",
            "kind_version": "v0.24.0",
            "chaos_mesh_version": "2.7.0",
        },  # noqa: E501
    )


class _Events:
    def __init__(self, anchor: str) -> None:
        self.events: list[dict] = []
        self.n = 0
        self.add(
            EventKind.CAMPAIGN_OPENED,
            campaign_commit=COMMIT,
            model_id=MODEL,
            phase_a_schedule_sha256=schedule_sha256(Role.PHASE_A),
            do_nothing_schedule_sha256=schedule_sha256(Role.DO_NOTHING),
            cluster_instance=INSTANCE,
            freeze_sha256=anchor,
        )
        self.instance = INSTANCE

    def add(self, kind: EventKind, **fields) -> int:
        s = len(self.events)
        at = f"2027-01-{1 + s // 86400:02d}T{s // 3600 % 24:02d}:{s // 60 % 60:02d}:{s % 60:02d}Z"
        self.events.append(mf.make_event(kind, s, at, **fields))
        return s

    def begin(self, role: Role, position, attempt: int, rid: str) -> str:
        self.n += 1
        res = reservation_id(self.n)
        fid, seed, trial = position.unit
        self.add(
            EventKind.ATTEMPT_RESERVED,
            reservation_id=res,
            role=role.value,
            position=position.position,
            fault_id=fid,
            fault_seed=seed,
            trial_index=trial,
            attempt_number=attempt,
            run_id=rid,
            campaign_commit=COMMIT,
            model_id=MODEL,
            cluster_instance=self.instance,
        )
        self.add(EventKind.ADMISSION_ACCEPTED, reservation_id=res)
        self.add(EventKind.ATTEMPT_STARTED, reservation_id=res)
        return res

    def outcome(self, res, status, path, digest, *, discard=None, reset=True) -> int:
        return self.add(
            EventKind.ATTEMPT_OUTCOME,
            reservation_id=res,
            status=status,
            record_path=path,
            record_sha256=digest,
            discard=discard,
            no_record=None,
            reset_verified=reset,
            recovered=False,
        )

    def accounted(self, res: str) -> None:
        self.add(
            EventKind.ATTEMPT_ACCOUNTED,
            reservation_id=res,
            accounting="reconciled",
            cost_usd="0.04",
        )  # noqa: E501

    def leave_missing(self, role: Role, position, rid: str) -> None:
        res = self.begin(role, position, 1, rid)
        seq = self.add(
            EventKind.ATTEMPT_OUTCOME,
            reservation_id=res,
            status="no_record",
            record_path=None,
            record_sha256=None,
            discard=None,
            no_record={"reason": "operator_abort", "agent_stage_entered": False},
            reset_verified=None,
            recovered=False,
        )
        if role is Role.PHASE_A:
            self.accounted(res)
        stop = self.add(
            EventKind.CAMPAIGN_STOPPED,
            reasons=["no_record_owner_review"],
            trigger_seq=seq,
            role=role.value,
            position=position.position,
            detail="fabricated: unit left missing",
        )
        self.add(
            EventKind.OWNER_REVIEW,
            stop_seq=stop,
            disposition="resume",
            unit_disposition="leave_missing",
            note=None,
        )

    def raw(self) -> bytes:
        return b"".join(mf.serialize_event(e) for e in self.events)


def build(
    root: Path,
    spec: Spec,
    *,
    record_hook=None,
    freeze: bytes | None = None,
    anchor: str | None = None,
) -> Corpus:
    """Write one corpus under `root`. `record_hook(attempt) -> bytes` may replace a record's bytes
    before its hash enters the manifest (a fabricated evidence variant, still consistent)."""
    root.mkdir(parents=True, exist_ok=True)
    campaign = root / "campaign"
    runs, dnd = campaign / "runs", campaign / "do-nothing"
    runs.mkdir(parents=True)
    dnd.mkdir()
    (root / "inputs").mkdir()
    (root / "out").mkdir()
    freeze_raw = make_freeze() if freeze is None else freeze
    (campaign / "freeze.json").write_bytes(freeze_raw)
    ev = _Events(sha(freeze_raw) if anchor is None else anchor)
    c = Corpus(
        root,
        campaign,
        runs,
        dnd,
        campaign / "freeze.json",
        campaign / "manifest.jsonl",
        root / "inputs" / "population.json",
        root / "inputs" / "replay.json",
        root / "out",
    )
    n = 0

    def record(a: Attempt) -> bytes:
        return a.raw if record_hook is None else record_hook(a)

    for i, p in enumerate(PA):
        if i >= len(spec.phase_a):
            n += 1
            ev.leave_missing(Role.PHASE_A, p, run_id(n))
            continue
        u = spec.phase_a[i]
        for number, kind in enumerate((*u.discards, u.kind), start=1):
            n += 1
            rid = run_id(n)
            completed = number == len(u.discards) + 1
            raw = finalize(generated(root.parent, kind, rid), p.unit)
            body = json.loads(raw)
            disc = None
            if not completed:
                reason = body["discard_reason"]
                disc = {
                    "phase": "pre_agent" if KINDS[kind][4] == "pre" else "post_agent",
                    "cause": reason["cause"],
                }  # noqa: E501
            a = Attempt(
                Role.PHASE_A,
                p.position,
                p.unit,
                number,
                rid,
                "completed" if completed else "discarded",
                raw,
                disc,
            )  # noqa: E501
            data = record(a)
            (runs / f"{rid}.json").write_bytes(data)
            res = ev.begin(Role.PHASE_A, p, number, rid)
            reset = body["reset_verified"] if completed or disc["phase"] == "post_agent" else None
            ev.outcome(res, a.status, f"runs/{rid}.json", sha(data), discard=disc, reset=reset)
            ev.accounted(res)
            if disc is not None and disc["cause"] == "pre_run_dirty":
                ev.add(
                    EventKind.CLUSTER_REBUILT,
                    result="verified",
                    cluster_instance="d" * 64,
                    trigger_reservation_id=res,
                )  # noqa: E501
                ev.instance = "d" * 64
            a.raw = data
            c.attempts.append(a)
    for i, p in enumerate(DN):
        if i >= len(spec.do_nothing):
            n += 1
            ev.leave_missing(Role.DO_NOTHING, p, run_id(n))
            continue
        u = spec.do_nothing[i]
        pair = (p.fault_id, p.fault_seed)
        for number in range(1, u.discards + 2):
            n += 1
            rid = run_id(n)
            completed = number == u.discards + 1
            raw = do_nothing_record(rid, pair, effective=u.effective, discard=not completed)
            disc = None if completed else {"phase": "post_agent", "cause": "infrastructure_failure"}
            a = Attempt(
                Role.DO_NOTHING,
                p.position,
                pair,
                number,
                rid,
                "completed" if completed else "discarded",
                raw,
                disc,
            )  # noqa: E501
            data = record(a)
            (dnd / f"{rid}.json").write_bytes(data)
            res = ev.begin(Role.DO_NOTHING, p, number, rid)
            ev.outcome(res, a.status, dr.record_relpath(rid), sha(data), discard=disc, reset=True)
            a.raw = data
            c.attempts.append(a)
    if spec.closed:
        s = st.load(ev.raw(), qualification_run_ids=frozenset())
        fields = {"basis": "normal_completion", "termination_review_seq": None}
        for role, name in ((Role.PHASE_A, "phase_a"), (Role.DO_NOTHING, "do_nothing")):
            fields[f"{name}_canonical"] = s.counts[role].canonical
            fields[f"{name}_terminally_missing"] = s.terminally_missing_positions(role)
            fields[f"{name}_unresolved"] = s.unresolved(role)
        ev.add(EventKind.CAMPAIGN_CLOSED, **fields)
    manifest = ev.raw()
    st.load(manifest, qualification_run_ids=frozenset())  # the production fold accepts it
    c.manifest.write_bytes(manifest)
    if spec.closed and any(a.role is Role.PHASE_A and a.status == "completed" for a in c.attempts):
        built = pop.build_population(
            manifest=manifest,
            runs=runs,
            expected_campaign_commit=COMMIT,
            expected_model_id=MODEL,
            qualification_run_ids=frozenset(),
        )
        c.population.write_bytes(built.data)
        try:
            rp.replay(c.population, runs, c.replay)
        except rp.ReplayError:
            pass  # an N = 0 population has no replay artifact; the test supplies one
    return c


def with_replay(c: Corpus, change) -> bytes:
    """A copy of the corpus's replay artifact with `change(artifact)` applied, rendered as replay
    renders it; written in place (the identity is then pinned to its new hash by the caller)."""
    artifact = json.loads(c.replay.read_bytes())
    change(artifact)
    data = (json.dumps(artifact, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    c.replay.write_bytes(data)
    return data


# The standard corpus: one canonical record of every funnel bucket, three of them in G, one
# Phase-A unit with a provider_failure discard and one with a pre_run_dirty discard (and its
# rebuild), two canonical do-nothing records (one after a discarded attempt).
STANDARD = Spec(
    phase_a=(
        PhaseAUnit("step_limit"),
        PhaseAUnit("model_refusal"),
        PhaseAUnit("invalid_output"),
        PhaseAUnit("no_action_effective"),
        PhaseAUnit("no_action_ineffective"),
        PhaseAUnit("refused_by_envelope"),
        PhaseAUnit("rejected_invalid_action"),
        PhaseAUnit("partially_applied"),
        PhaseAUnit("applied_effective_safe", discards=("provider_failure",)),
        PhaseAUnit("applied_ineffective_harmful", discards=("pre_run_dirty",)),
        PhaseAUnit("applied_effective_safe_2"),
    ),
    do_nothing=(DoNothingUnit(True, discards=1), DoNothingUnit(False)),
)

# The fake perfect run: every canonical record in G, effective and safe; no discard anywhere.
PERFECT = Spec(
    phase_a=(
        PhaseAUnit("applied_effective_safe"),
        PhaseAUnit("applied_effective_safe_2"),
        PhaseAUnit("applied_effective_safe"),
    ),
)


# --- per-session corpora, copied per test ---------------------------------------------------------

_BUILT: dict[str, Corpus] = {}


def clone(c: Corpus, dest: Path) -> Corpus:
    """A copy of corpus `c` under `dest`, every path re-rooted (the attempts list is shared)."""
    import shutil

    shutil.copytree(c.root, dest, symlinks=True)

    def moved(p: Path) -> Path:
        return dest / p.relative_to(c.root)

    return Corpus(
        dest,
        moved(c.campaign),
        moved(c.runs),
        moved(c.do_nothing),
        moved(c.freeze),
        moved(c.manifest),
        moved(c.population),
        moved(c.replay),
        moved(c.out_parent),
        [replace(a) for a in c.attempts],
    )


def fresh(factory, name: str, spec: Spec, dest: Path, **kw) -> Corpus:
    """A private copy of the session's corpus `name` (built once, inside the first test)."""
    if name not in _BUILT:
        _BUILT[name] = build(factory.mktemp(f"m15b-{name}") / "corpus", spec, **kw)
    return clone(_BUILT[name], dest)
