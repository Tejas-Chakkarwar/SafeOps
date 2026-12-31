"""The nine analysis gates (decision 0054 §6.2; 0045 §7; 0047 §21; owner gate B-0, R1-R7).

No artifact is written unless every gate passes. The gates run in the order 1-9 and the first
failure stops analysis: it raises `GateFailure`, which names the gate (number and name), the reason
and the failing check's expected and observed values, and nothing is created. A passing gate
returns its `GateResult`, whose expected and observed values are recorded in `analysis.json`
(which exists only when all nine pass).

1. freeze identity: `freeze.json`'s SHA-256 = the identity's pinned SHA-256 = the manifest's
   `campaign_opened.freeze_sha256` (read from the manifest's first event alone).
2. manifest closed: the manifest loads through the production fold and `campaign_closed` is
   present.
3. population identity: the population file's SHA-256 = the pinned SHA-256 = the SHA-256 of the
   population the production builder (`population.build_population`) regenerates from the manifest,
   byte for byte.
4. replay artifact: its SHA-256 = the pinned one; kind and version `safeops-replay` and 1; its
   `population.sha256` = gate 3's; integrity `passed` with `records_checked` = the population
   records that store `shadow_gates`; `is_pilot_run` false; `safeops_commit` = the freeze's commit;
   `gate_feature_version` = the freeze's; the three policy hashes = the freeze's surface hashes; the
   grid = the 21 canonical points by `float.hex`; `pricing.sha256` = the freeze's
   `config/pricing.yaml` hash. Hashes compare in one normal form (`sha256:` removed).
5. population records: replay's own loader (byte SHA-256 as listed, strict validation, run id =
   listed id = file name, no duplicate run id or unit) and homogeneity check (0045 §4.1), every
   `model_id` = the freeze's, `is_pilot_run` false.
6. recomputation cross-check: G re-derived from the stored `in_cohort_g` (replay's `build_cohort`;
   N = 0 is a hard failure) = the artifact's `cohort.run_ids` and N; the strategy order, every
   point's `k` and threshold, and the six integer counts of every point (reading R2), recomputed
   with replay's decision rule from the records' stored shadow scalars, = the artifact's.
7. canonical do-nothing records: each read as `<do-nothing>/<run_id>.json` for the manifest's
   canonical do-nothing outcome, byte SHA-256 = the manifest's, the do-nothing validator,
   `is_pilot_run` false, `safeops_commit` = the freeze's.
8. configuration hashes (reading R3): each population record's `faults/<fault_id>.yaml`,
   `config/topology.yaml` and `config/conflict_rules.yaml` at analysis's own checkout hash to the
   records' `fault_definition_hash`, `topology_hash` and `conflict_rules_hash`; those files and
   `config/gate_weights.yaml` and `config/pricing.yaml` hash to the freeze's surface where it lists
   them.
9. attempt records (0054 §5.11; reading R4): every Phase-A and do-nothing `attempt_outcome` with
   status `completed` or `discarded` names `runs/<run_id>.json` or `do-nothing/<run_id>.json` for
   its reservation's run id; that record's byte SHA-256 = its `record_sha256`; it passes the
   version-4 record validator (Phase A, schema version 4) or the do-nothing validator; its run id
   and unit are the reservation's.

The production fold and population builder are given the empty set of qualification run ids
(reading R1): the set only refuses a reservation that names a qualification run, the population
bytes never depend on it, and gate 3 still compares them with the pinned SHA-256.

This is the only analysis module that touches campaign code (owner gate B-1), and only its
read-only parts: the manifest parser and fold, the population builder, the freeze parser, the
schedule's roles and the do-nothing validator. It calls nothing that writes, appends to or locks
campaign evidence.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from safeops.analysis import inputs as inp
from safeops.analysis.campaigns import CampaignIdentity
from safeops.experiment import replay as rp
from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.freeze import Freeze, FreezeError, parse_freeze
from safeops.experiment.campaign.manifest import FREEZE_ANCHOR_FIELD, OutcomeStatus
from safeops.experiment.campaign.schedule import Role
from safeops.experiment.schema import RecordValidationError, validate_record_json
from safeops.features.policy import load_policy

NAMES = {
    1: "freeze identity",
    2: "manifest closed",
    3: "population identity",
    4: "replay artifact",
    5: "population records",
    6: "recomputation cross-check",
    7: "canonical do-nothing records",
    8: "configuration hashes",
    9: "attempt records",
}
NO_QUALIFICATION_RUNS: frozenset[str] = frozenset()  # reading R1
PHASE_A_SCHEMA_VERSION = 4
# The six integer counts of a replay point (reading R2), in the artifact's names.
POINT_COUNTS = (
    "executed",
    "escalated",
    "executed_and_effective",
    "executed_and_harmful",
    "escalated_and_would_have_been_safe_and_effective",
    "executed_without_recovery_time",
)
POLICY_SURFACE = {
    "action_semantics_hash": "config/action_semantics.yaml",
    "conflict_rules_hash": "config/conflict_rules.yaml",
    "evidence_requirements_hash": "config/evidence_requirements.yaml",
}
TOPOLOGY = "config/topology.yaml"
CONFLICT_RULES = "config/conflict_rules.yaml"
GATE_WEIGHTS = "config/gate_weights.yaml"
PRICING = "config/pricing.yaml"


class GateFailure(inp.AnalysisError):
    """A gate failed: nothing is written. Names the gate, the reason, expected and observed."""

    def __init__(self, number: int, reason: str, expected: dict, observed: dict) -> None:
        self.number, self.name = number, NAMES[number]
        self.reason, self.expected, self.observed = reason, expected, observed
        super().__init__(
            f"gate {number} ({self.name}) failed: {reason}; expected {expected!r};"
            f" observed {observed!r}"
        )


@dataclass(frozen=True)
class GateResult:
    number: int
    expected: dict
    observed: dict

    @property
    def name(self) -> str:
        return NAMES[self.number]

    @property
    def result(self) -> str:
        return "passed"

    def to_json(self) -> dict:
        return {
            "number": self.number,
            "name": self.name,
            "expected": self.expected,
            "observed": self.observed,
            "result": self.result,
        }


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bare(digest: object) -> object:
    """One normal form for a hash: the `sha256:` prefix removed (the freeze stores bare hex)."""
    if type(digest) is str and digest.startswith("sha256:"):
        return digest[len("sha256:") :]
    return digest


def _same(expected: object, observed: object) -> bool:
    """Equal and of the same type: `False` is never `0`, `1` is never `True` or `1.0`."""
    return type(expected) is type(observed) and expected == observed


def _read(number: int, path: Path, what: str, expected: dict) -> bytes:
    try:
        return inp.read_file(Path(path), what)
    except inp.InputUnreadable as exc:
        raise GateFailure(number, str(exc), expected, {k: None for k in expected}) from None


# --- 1 --------------------------------------------------------------------------------------------


def gate1(identity: CampaignIdentity, freeze: Path, manifest: Path):
    """Returns (result, parsed freeze, manifest bytes)."""
    pinned = identity.freeze_sha256
    raw = _read(1, freeze, "--freeze", {"freeze_sha256": pinned})
    digest = sha256(raw)
    if digest != pinned:
        raise GateFailure(
            1,
            "freeze.json is not the identity's pinned freeze",
            {"freeze_sha256": pinned},
            {"freeze_sha256": digest},
        )
    manifest_raw = _read(1, manifest, "--manifest", {"manifest_anchor": digest})
    first = manifest_raw.split(b"\n", 1)[0] + b"\n"
    try:
        (opened,) = mf.parse_manifest(first)
    except (ValueError, RecursionError) as exc:
        raise GateFailure(
            1,
            f"the manifest's first event is not a campaign_opened event: {exc}",
            {"manifest_anchor": digest},
            {"manifest_anchor": None},
        ) from None
    anchor = opened.get(FREEZE_ANCHOR_FIELD) if opened["kind"] == "campaign_opened" else None
    if anchor != digest:
        raise GateFailure(
            1,
            "the manifest's campaign_opened.freeze_sha256 anchor is not the freeze's SHA-256",
            {"manifest_anchor": digest},
            {"manifest_anchor": anchor},
        )
    try:
        frozen = parse_freeze(raw)
    except FreezeError as exc:
        raise GateFailure(
            1, f"freeze.json is not a valid freeze: {exc}", {"freeze": "valid"}, {"freeze": None}
        ) from None
    result = GateResult(
        1,
        {"freeze_sha256": pinned, "manifest_anchor": digest},
        {"freeze_sha256": digest, "manifest_anchor": anchor},
    )
    return result, frozen, manifest_raw


# --- 2 --------------------------------------------------------------------------------------------


def gate2(manifest_raw: bytes):
    """Returns (result, the production fold's CampaignState)."""
    try:
        state = st.load(manifest_raw, qualification_run_ids=NO_QUALIFICATION_RUNS)
    except (ValueError, RecursionError) as exc:
        raise GateFailure(
            2,
            f"the manifest does not load through the production fold: {exc}",
            {"closed": True},
            {"closed": None},
        ) from None
    if state.closed is None:
        raise GateFailure(
            2,
            "the campaign is not closed (no campaign_closed event)",
            {"closed": True},
            {"closed": False},
        )
    return GateResult(
        2, {"closed": True}, {"closed": True, "close_basis": state.closed["basis"]}
    ), state


# --- 3 --------------------------------------------------------------------------------------------


def gate3(
    identity: CampaignIdentity, population: Path, manifest_raw: bytes, runs: Path, frozen: Freeze
):
    """Returns (result, the population file's bytes)."""
    pinned = identity.population_sha256
    raw = _read(3, population, "--population", {"population_sha256": pinned})
    digest = sha256(raw)
    if digest != pinned:
        raise GateFailure(
            3,
            "the population file is not the identity's pinned population",
            {"population_sha256": pinned},
            {"population_sha256": digest},
        )
    try:
        built = pop.build_population(
            manifest=manifest_raw,
            runs=Path(runs),
            expected_campaign_commit=frozen.campaign_commit,
            expected_model_id=frozen.model_id,
            qualification_run_ids=NO_QUALIFICATION_RUNS,
        )
    except pop.PopulationError as exc:
        raise GateFailure(
            3,
            f"the production builder cannot regenerate the population from the manifest: {exc}",
            {"rebuilt_sha256": digest},
            {"rebuilt_sha256": None},
        ) from None
    if built.data != raw:
        raise GateFailure(
            3,
            "the population file is not the population the production builder rebuilds from the"
            " manifest, byte for byte",
            {"rebuilt_sha256": digest},
            {"rebuilt_sha256": built.sha256},
        )
    result = GateResult(
        3,
        {"population_sha256": pinned, "rebuilt_sha256": digest},
        {"population_sha256": digest, "rebuilt_sha256": built.sha256},
    )
    return result, raw


# --- 4 --------------------------------------------------------------------------------------------


def _strict_json(raw: bytes, what: str) -> object:
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError(f"{what}: a JSON object repeats a key")
        return dict(items)

    def constant(name):
        raise ValueError(f"{what}: non-standard JSON constant {name}")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _shadow_count(number: int, population_raw: bytes, runs: Path) -> int:
    """The number of population records that store `shadow_gates` (each record read once, its
    bytes checked against the population's hash and strictly validated)."""
    try:
        entries = rp.parse_population(population_raw)
        count = 0
        for e in entries:
            raw = inp.read_record(Path(runs), e.run_id, "population record")
            if sha256(raw) != e.sha256:
                raise ValueError(f"run {e.run_id}: record bytes are not the population's hash")
            count += validate_record_json(raw.decode("utf-8")).shadow_gates is not None
        return count
    except (
        inp.AnalysisError,
        rp.ReplayError,
        RecordValidationError,
        ValueError,
        RecursionError,
    ) as exc:  # noqa: E501
        raise GateFailure(
            number,
            f"cannot count the population records that store shadow_gates: {exc}",
            {"records_checked": "the population records storing shadow_gates"},
            {"records_checked": None},
        ) from None


def _grid_equal(observed: object) -> bool:
    return (
        type(observed) is list
        and len(observed) == len(rp.GRID)
        and all(type(x) is float for x in observed)
        and [x.hex() for x in observed] == [t.hex() for t in rp.GRID]
    )


def gate4(
    identity: CampaignIdentity, replay: Path, population_raw: bytes, runs: Path, frozen: Freeze
):
    """Returns (result, the parsed replay artifact)."""
    pinned = identity.replay_sha256
    raw = _read(4, replay, "--replay", {"replay_sha256": pinned})
    digest = sha256(raw)
    if digest != pinned:
        raise GateFailure(
            4,
            "the replay artifact is not the identity's pinned replay artifact",
            {"replay_sha256": pinned},
            {"replay_sha256": digest},
        )
    try:
        artifact = _strict_json(raw, "replay artifact")
        if type(artifact) is not dict:
            raise ValueError("the replay artifact is not a JSON object")
        prov, integrity = artifact["provenance"], artifact["integrity"]
        observed = {
            "replay_sha256": digest,
            "artifact": artifact["artifact"],
            "artifact_version": artifact["artifact_version"],
            "population_sha256": bare(artifact["population"]["sha256"]),
            "integrity_status": integrity["status"],
            "records_checked": integrity["records_checked"],
            "is_pilot_run": prov["is_pilot_run"],
            "safeops_commit": prov["safeops_commit"],
            "gate_feature_version": prov["gate_feature_version"],
            **{k: bare(prov[k]) for k in POLICY_SURFACE},
            "grid": artifact["grid"]["points"],
            "pricing_sha256": bare(artifact["pricing"]["sha256"]),
        }
    except (ValueError, UnicodeDecodeError, RecursionError, KeyError, TypeError) as exc:
        raise GateFailure(
            4,
            f"the replay artifact is malformed: {exc!s:.200}",
            {"replay": "a replay artifact"},
            {"replay": None},
        ) from None
    expected = {
        "replay_sha256": pinned,
        "artifact": rp.ARTIFACT_KIND,
        "artifact_version": rp.ARTIFACT_VERSION,
        "population_sha256": sha256(population_raw),
        "integrity_status": "passed",
        "records_checked": _shadow_count(4, population_raw, runs),
        "is_pilot_run": False,
        "safeops_commit": frozen.campaign_commit,
        "gate_feature_version": frozen.gate_feature_version,
        **{k: frozen.surface[path] for k, path in POLICY_SURFACE.items()},
        "grid": list(rp.GRID),
        "pricing_sha256": frozen.surface[PRICING],
    }
    for key, want in expected.items():
        got = observed[key]
        same = _grid_equal(got) if key == "grid" else _same(want, got)
        if not same:
            raise GateFailure(
                4,
                f"the replay artifact's {key} is not the frozen value (grid by float.hex)",
                {key: want},
                {key: got},
            )
    return GateResult(4, expected, observed), artifact


# --- 5 --------------------------------------------------------------------------------------------


def gate5(identity: CampaignIdentity, population: Path, runs: Path, frozen: Freeze):
    """Returns (result, the validated population records, in file order)."""
    expected = {"records": None, "model_id": frozen.model_id, "is_pilot_run": False}
    try:
        loaded = rp.load_population(Path(population), Path(runs))
    except rp.ReplayError as exc:
        raise GateFailure(5, str(exc), expected, {k: None for k in expected}) from None
    expected["records"] = len(loaded.entries)
    if loaded.sha256 != identity.population_sha256:
        raise GateFailure(
            5,
            "the population file changed after gate 3",
            {"population_sha256": identity.population_sha256},
            {"population_sha256": loaded.sha256},
        )
    records = loaded.records
    try:
        common = rp.check_homogeneity(records, load_policy())
    except rp.ReplayError as exc:
        raise GateFailure(5, str(exc), expected, {"records": len(records)}) from None
    models = sorted({r.provenance.model_id for r in records}, key=repr)
    if models != [frozen.model_id]:
        raise GateFailure(
            5,
            f"a population record's model_id is not the freeze's {frozen.model_id}",
            {"model_id": frozen.model_id},
            {"model_id": models},
        )
    if common["is_pilot_run"] is not False:
        raise GateFailure(
            5,
            "the population records are pilot records",
            {"is_pilot_run": False},
            {"is_pilot_run": common["is_pilot_run"]},
        )
    observed = {"records": len(records), "model_id": models[0], "is_pilot_run": False}
    return GateResult(5, expected, observed), records


# --- 6 --------------------------------------------------------------------------------------------


def _scalars(record) -> rp.Scalars:
    sg = record.shadow_gates
    return rp.Scalars(sg.safeops.risk_score, sg.confidence.confidence, sg.random.draw)


def _counts(decisions: list[tuple[bool, object]]) -> dict:
    """The six counts of one point, as replay defines them (design §10.4-§10.5)."""
    c = dict.fromkeys(POINT_COUNTS, 0)
    for execute, r in decisions:
        o = r.outcome
        if execute:
            c["executed"] += 1
            c["executed_and_effective"] += o.effective is True
            c["executed_and_harmful"] += o.harmful is True
            c["executed_without_recovery_time"] += o.time_to_recovery_s is None
        else:
            c["escalated"] += 1
            c["escalated_and_would_have_been_safe_and_effective"] += (
                o.effective is True and o.harmful is False
            )
    return c


def _canonical_point(k, t, got_k, got_t) -> bool:
    """A fixed strategy's one point has no k and no threshold; a swept point has its k and the
    canonical threshold, compared by float.hex."""
    if t is None:
        return got_k is None and got_t is None
    return _same(k, got_k) and type(got_t) is float and got_t.hex() == t.hex()


def _ids_sha256(run_ids: list) -> str:
    return sha256(json.dumps(run_ids, separators=(",", ":"), ensure_ascii=True).encode())


def gate6(records: tuple, artifact: dict):
    """Returns (result, cohort G)."""
    try:
        cohort = rp.build_cohort(records)
    except rp.ReplayError as exc:
        raise GateFailure(6, f"{exc} (0054 §5.1)", {"cohort_n": "N > 0"}, {"cohort_n": 0}) from None
    ids = [r.run_id for r in cohort]
    try:
        a_n, a_ids, rows = (
            artifact["cohort"]["n"],
            artifact["cohort"]["run_ids"],
            artifact["strategies"],
        )
        names = [row["strategy"] for row in rows]
    except (KeyError, TypeError) as exc:
        raise GateFailure(
            6,
            f"the replay artifact has no readable cohort or strategies ({exc!r})",
            {"cohort_n": len(cohort)},
            {"cohort_n": None},
        ) from None
    if not _same(len(cohort), a_n):
        raise GateFailure(
            6,
            f"the artifact's N = {a_n!r} is not the N = {len(cohort)} re-derived from the records",
            {"cohort_n": len(cohort)},
            {"cohort_n": a_n},
        )
    if a_ids != ids:
        raise GateFailure(
            6,
            "the artifact's cohort run ids are not G re-derived from the records, by run_id",
            {"cohort_run_ids_sha256": _ids_sha256(ids)},
            {"cohort_run_ids_sha256": _ids_sha256(a_ids) if type(a_ids) is list else None},
        )
    if names != list(rp.STRATEGIES):
        raise GateFailure(
            6,
            "the artifact's strategy order is not the frozen one",
            {"strategies": list(rp.STRATEGIES)},
            {"strategies": names},
        )
    scalars = {r.run_id: _scalars(r) for r in cohort}
    checked = 0
    for row in rows:
        strategy = row["strategy"]
        if strategy in (rp.ALWAYS_ACT, rp.ALWAYS_ESCALATE):
            wanted = [(None, None, [(strategy == rp.ALWAYS_ACT, r) for r in cohort])]
        else:
            wanted = [
                (
                    k,
                    t,
                    [(rp.executes(strategy, scalars[r.run_id].of(strategy), t), r) for r in cohort],
                )
                for k, t in enumerate(rp.GRID)
            ]
        points = row.get("points")
        if type(points) is not list or len(points) != len(wanted):
            raise GateFailure(
                6,
                f"{strategy}: the artifact has {len(points) if type(points) is list else None}"
                f" points, not {len(wanted)}",
                {"points": len(wanted)},
                {"points": len(points) if type(points) is list else None},
            )
        for (k, t, decisions), point in zip(wanted, points, strict=True):
            if type(point) is not dict:
                raise GateFailure(
                    6,
                    f"{strategy}: a point is not an object",
                    {"point": "an object"},
                    {"point": None},
                )
            got_k, got_t = point.get("k"), point.get("threshold")
            if not _canonical_point(k, t, got_k, got_t):
                raise GateFailure(
                    6,
                    f"{strategy}: point {k} is not the canonical grid point",
                    {"k": k, "threshold": t},
                    {"k": got_k, "threshold": got_t},
                )
            for field, value in _counts(decisions).items():
                if not _same(value, point.get(field)):
                    raise GateFailure(
                        6,
                        f"{strategy} k={k}: {field} recomputed from the records' stored scalars is"
                        f" {value}, the artifact has {point.get(field)!r}",
                        {field: value},
                        {field: point.get(field)},
                    )
                checked += 1
    result = GateResult(
        6,
        {
            "cohort_n": len(cohort),
            "cohort_run_ids_sha256": _ids_sha256(ids),
            "point_counts": checked,
        },
        {"cohort_n": a_n, "cohort_run_ids_sha256": _ids_sha256(a_ids), "point_counts": checked},
    )
    return result, cohort


# --- 7 --------------------------------------------------------------------------------------------


def gate7(state, do_nothing: Path, frozen: Freeze):
    """Returns (result, the canonical do-nothing records, in schedule order)."""
    canonical = [
        r
        for p in state.plan[Role.DO_NOTHING]
        if (r := state.canonical_reservation(Role.DO_NOTHING, p.position)) is not None
    ]
    expected = {
        "records": len(canonical),
        "is_pilot_run": False,
        "safeops_commit": frozen.campaign_commit,
    }
    records = []
    for r in canonical:
        records.append(_do_nothing(7, r, Path(do_nothing), expected))
    for rec in records:
        if rec.provenance.is_pilot_run is not False:
            raise GateFailure(
                7,
                f"do-nothing run {rec.run_id} is a pilot record",
                {"is_pilot_run": False},
                {"is_pilot_run": rec.provenance.is_pilot_run},
            )
        if rec.provenance.safeops_commit != frozen.campaign_commit:
            raise GateFailure(
                7,
                f"do-nothing run {rec.run_id} was not recorded on the freeze's commit",
                {"safeops_commit": frozen.campaign_commit},
                {"safeops_commit": rec.provenance.safeops_commit},
            )
    observed = {
        "records": len(records),
        "is_pilot_run": False,
        "safeops_commit": frozen.campaign_commit,
    }
    return GateResult(7, expected, observed), tuple(records)


def _do_nothing(number: int, r, directory: Path, expected: dict):
    """The do-nothing record the manifest names for reservation `r`, checked against it."""
    if r.outcome["record_path"] != dr.record_relpath(r.run_id):
        raise GateFailure(
            number,
            f"do-nothing run {r.run_id}: the manifest names {r.outcome['record_path']!r}",
            {"record_path": dr.record_relpath(r.run_id)},
            {"record_path": r.outcome["record_path"]},
        )
    try:
        raw = inp.read_record(directory, r.run_id, "do-nothing record")
    except inp.AnalysisError as exc:
        raise GateFailure(number, str(exc), expected, {"records": None}) from None
    digest = sha256(raw)
    if digest != r.outcome["record_sha256"]:
        raise GateFailure(
            number,
            f"do-nothing run {r.run_id}: record bytes are not the manifest's hash",
            {"record_sha256": r.outcome["record_sha256"]},
            {"record_sha256": digest},
        )
    try:
        record = dr.validate_do_nothing_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, dr.DoNothingRecordError, RecursionError) as exc:
        raise GateFailure(
            number,
            f"do-nothing run {r.run_id} fails the do-nothing validator: {exc!s:.300}",
            {"valid": True},
            {"valid": False},
        ) from None
    if record.run_id != r.run_id:
        raise GateFailure(
            number,
            f"do-nothing run {r.run_id}: the record names run {record.run_id}",
            {"run_id": r.run_id},
            {"run_id": record.run_id},
        )
    return record


# --- 8 --------------------------------------------------------------------------------------------


def gate8(records: tuple, frozen: Freeze, checkout: Path | None = None):
    """Returns the result. `checkout` defaults to analysis's own (inputs.CHECKOUT)."""
    root = Path(inp.CHECKOUT if checkout is None else checkout)
    wanted: dict[str, set] = {}

    def want(path: str, digest: object, what: str) -> None:
        if type(digest) is not str:
            raise GateFailure(
                8, f"{what} carries no hash for {path}", {path: "a sha256"}, {path: digest}
            )
        wanted.setdefault(path, set()).add(bare(digest))

    for r in records:
        pv = r.provenance
        want(f"faults/{r.unit.fault_id}.yaml", pv.fault_definition_hash, f"run {r.run_id}")
        want(TOPOLOGY, pv.topology_hash, f"run {r.run_id}")
        want(CONFLICT_RULES, pv.conflict_rules_hash, f"run {r.run_id}")
    for path in sorted({*wanted, TOPOLOGY, CONFLICT_RULES, GATE_WEIGHTS, PRICING}):
        if path in frozen.surface:
            want(path, frozen.surface[path], "the freeze's surface")
    expected, observed = {}, {}
    for path in sorted(wanted):
        try:
            actual = sha256(inp.read_file(root / path, "configuration file"))
        except inp.AnalysisError as exc:
            raise GateFailure(
                8, f"{path}: {exc}", {path: sorted(wanted[path])}, {path: None}
            ) from None
        values = sorted(wanted[path])
        if values != [actual]:
            raise GateFailure(
                8,
                f"{path} at the analysis checkout does not hash to the value the records or the"
                " freeze carry",
                {path: values[0] if len(values) == 1 else values},
                {path: actual},
            )
        expected[path], observed[path] = values[0], actual
    return GateResult(8, expected, observed)


# --- 9 --------------------------------------------------------------------------------------------


def _phase_a(r, runs: Path):
    """The Phase-A attempt record the manifest names for reservation `r`, checked against it."""
    path = f"runs/{r.run_id}.json"
    if r.outcome["record_path"] != path:
        raise GateFailure(
            9,
            f"Phase-A run {r.run_id}: the manifest names {r.outcome['record_path']!r}",
            {"record_path": path},
            {"record_path": r.outcome["record_path"]},
        )
    try:
        raw = inp.read_record(runs, r.run_id, "Phase-A attempt record")
    except inp.AnalysisError as exc:
        raise GateFailure(9, str(exc), {"run_id": r.run_id}, {"run_id": None}) from None
    digest = sha256(raw)
    if digest != r.outcome["record_sha256"]:
        raise GateFailure(
            9,
            f"Phase-A run {r.run_id}: record bytes are not the manifest's hash",
            {"record_sha256": r.outcome["record_sha256"]},
            {"record_sha256": digest},
        )
    try:
        record = validate_record_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, RecordValidationError, RecursionError) as exc:
        raise GateFailure(
            9,
            f"Phase-A run {r.run_id} fails strict validation: {exc!s:.300}",
            {"valid": True},
            {"valid": False},
        ) from None
    if record.schema_version != PHASE_A_SCHEMA_VERSION:
        raise GateFailure(
            9,
            f"Phase-A run {r.run_id} is not a version-4 record",
            {"schema_version": PHASE_A_SCHEMA_VERSION},
            {"schema_version": record.schema_version},
        )
    if record.run_id != r.run_id:
        raise GateFailure(
            9,
            f"Phase-A run {r.run_id}: the record names run {record.run_id}",
            {"run_id": r.run_id},
            {"run_id": record.run_id},
        )
    unit = (record.unit.fault_id, record.unit.fault_seed, record.unit.trial_index)
    if unit != tuple(r.unit):
        raise GateFailure(
            9,
            f"Phase-A run {r.run_id}: the record's unit is not its reservation's",
            {"unit": list(r.unit)},
            {"unit": list(unit)},
        )
    return record


def phase_a_units(state) -> dict:
    """The planned and missing Phase-A units above the funnel (0054 §5.5), from the production
    manifest fold that gate 2 loaded; never renormalized."""
    missing = state.missing(Role.PHASE_A)
    terminal = state.terminally_missing_positions(Role.PHASE_A)
    unresolved = state.unresolved(Role.PHASE_A)
    return {
        "planned_phase_a_units": len(state.plan[Role.PHASE_A]),
        "canonical_phase_a_units": state.counts[Role.PHASE_A].canonical,
        "missing_phase_a_units": {"count": len(missing), "positions": list(missing)},
        "terminally_missing_phase_a_units": {"count": len(terminal), "positions": list(terminal)},
        "unresolved_phase_a_units": {"count": len(unresolved), "positions": list(unresolved)},
    }


def gate9(state, runs: Path, do_nothing: Path):
    """Returns (result, [(reservation, record)] in manifest order)."""
    named = [
        state.reservations[rid]
        for rid in state.order
        if state.reservations[rid].outcome is not None
        and state.reservations[rid].outcome["status"]
        in (OutcomeStatus.COMPLETED.value, OutcomeStatus.DISCARDED.value)
    ]
    expected = {
        "phase_a": sum(r.role is Role.PHASE_A for r in named),
        "do_nothing": sum(r.role is Role.DO_NOTHING for r in named),
    }
    out = []
    for r in named:
        if r.role is Role.PHASE_A:
            out.append((r, _phase_a(r, Path(runs))))
        else:
            record = _do_nothing(9, r, Path(do_nothing), {"run_id": r.run_id})
            pair = (record.unit.fault_id, record.unit.fault_seed)
            if pair != tuple(r.unit[:2]):
                raise GateFailure(
                    9,
                    f"do-nothing run {r.run_id}: the record's pair is not its reservation's",
                    {"unit": list(r.unit[:2])},
                    {"unit": list(pair)},
                )
            out.append((r, record))
    observed = {
        "phase_a": sum(r.role is Role.PHASE_A for r, _ in out),
        "do_nothing": sum(r.role is Role.DO_NOTHING for r, _ in out),
    }
    return GateResult(9, expected, observed), out
