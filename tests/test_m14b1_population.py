"""M14B-1: the population library (decision 0047 §7.2, §11; amendment A2) and its M13 replay
compatibility (decision 0045 §4.1).

Records are real version-4 records written by the real runner and writer offline (as M13B's
corpus is), then given the unit a planned position names and the final provenance the campaign
path will write (`is_pilot_run = false`, the campaign commit, the model) by editing a temporary
copy's serialized fields. The fabricated fault block keeps bad-deployment-config's variant:
the strict validator doesn't relate it to the unit, and nothing here reads it. Records whose run
id is changed from the generated one pass strict validation but not replay's integrity phase
(the random-p draw is a function of the run id), so the full replay test uses records generated
under their own run ids. Temporary paths only; offline.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import uuid
from pathlib import Path

import pytest

from safeops.experiment import replay as rp
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign.population import PopulationError, build_population
from safeops.experiment.campaign.schedule import Role, phase_a_positions
from safeops.experiment.runner import PreRunDiscard
from safeops.experiment.unit import RunUnit
from safeops.features.policy import load_policy
from tests.historical_v3 import as_historical_v3
from tests.m8_executor_fakes import Rig
from tests.m14b1_fakes import COMMIT, MODEL, Log
from tests.test_m8_integration import OutputAgent, _runner
from tests.test_m13b_replay import CASES, _dump, _text

PA = phase_a_positions()
QA_UNIT = ("bad-deployment-config", 0, 0)
QA_POSITION = next(p.position for p in PA if p.unit == QA_UNIT)

_GENERATED: dict[tuple[str, bool], bytes] = {}


def generated(tmp_path: Path, rid: str, *, discard: bool = False) -> bytes:
    """A real record the runner and writer produced for `rid` (cached per session)."""
    key = (rid, discard)
    if key not in _GENERATED:
        case = CASES[0]
        d = tmp_path / "generate" / rid / str(discard)
        r = _runner(d, agent=OutputAgent(_text(case), case.trajectory), executor=Rig([]).executor)
        r._new_run_id = lambda: uuid.UUID(rid)
        if discard:
            r.environment.clean = False
            r.environment.quarantine_and_rebuild = lambda reason="": None
            with pytest.raises(PreRunDiscard):
                r.run(RunUnit(*QA_UNIT))
        else:
            r.run(RunUnit(*QA_UNIT))
        _GENERATED[key] = (d / "runs" / f"{rid}.json").read_bytes()
    return _GENERATED[key]


TEMPLATE_ID = "7e000000-0000-4000-8000-000000000001"


def final(raw: bytes, run_id: str, unit: tuple, **change) -> bytes:
    """`raw` with the campaign path's identity: this run id and unit, `is_pilot_run` false,
    the campaign commit and the model, plus any `change` (dotted provenance keys allowed)."""
    d = json.loads(raw)
    assert _dump(d) == raw
    d["run_id"] = run_id
    d["unit"] = {"fault_id": unit[0], "fault_seed": unit[1], "trial_index": unit[2]}
    d["provenance"].update(is_pilot_run=False, safeops_commit=COMMIT, model_id=MODEL)
    for key, value in change.items():
        if key == "schema_v3":
            d = as_historical_v3(d)
        else:
            d["provenance"][key] = value
    return _dump(d)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Campaign:
    def __init__(self, root: Path, *, qualification=frozenset()) -> None:
        self.root = root
        self.runs = root / "runs"
        self.runs.mkdir(parents=True)
        self.log = Log(qualification=qualification)
        self.qualification = frozenset(qualification)

    def canonical(self, maker=None, *, run=None) -> str:
        """Complete the next Phase-A unit with a record (maker(run_id, unit) -> bytes)."""
        log = self.log
        unit = log.state().next().position.unit
        rid = log.reserve(run=run)
        log.admit(rid)
        log.start(rid)
        run_id = log._run(rid)
        data = (maker or self.template)(run_id, unit)
        (self.runs / f"{run_id}.json").write_bytes(data)
        log.complete(rid, sha=sha(data))
        return run_id

    def template(self, run_id: str, unit: tuple) -> bytes:
        return final(generated(self.root, TEMPLATE_ID), run_id, unit)

    def discarded(self) -> str:
        log = self.log
        unit = log.state().next().position.unit
        rid = log.reserve()
        log.admit(rid)
        log.start(rid)
        run_id = log._run(rid)
        data = final(generated(self.root, TEMPLATE_ID, discard=True), run_id, unit)
        (self.runs / f"{run_id}.json").write_bytes(data)
        log.discard(rid, phase="pre_agent", cause="pre_run_dirty")
        log.events[-1]["record_sha256"] = sha(data)
        log.rebuilt(trigger=rid)  # its mandatory quarantine rebuild (0047 A16.2)
        return run_id

    def close(self) -> None:
        """Normal completion when the schedule is complete; otherwise the only other valid close
        (A15.7): a retained owner termination of an active STOP."""
        if self.log.state().next().action.value == "close":
            self.log.close()
        else:
            self.log.terminate_and_close()

    def build(self, **kw) -> pop.PopulationResult:
        args = {
            "manifest": self.log.raw(),
            "runs": self.runs,
            "expected_campaign_commit": COMMIT,
            "expected_model_id": MODEL,
            "qualification_run_ids": self.qualification,
        }
        args.update(kw)
        return build_population(**args)

    def refused(self, match: str, **kw) -> None:
        with pytest.raises(PopulationError, match=match):
            self.build(**kw)


@pytest.fixture
def c(tmp_path) -> Campaign:
    return Campaign(tmp_path / "campaign")


# --- what is admitted ---------------------------------------------------------------------------


def test_one_canonical_record_per_completed_unit_in_schedule_order(c) -> None:
    first = c.canonical()
    discarded = c.discarded()  # position 1's first attempt: retained, never admitted
    second = c.canonical()
    third = c.canonical()
    c.close()
    result = c.build()
    assert [e[0] for e in result.entries] == [first, second, third]
    assert discarded not in {e[0] for e in result.entries}
    assert result.missing_positions == tuple(range(3, 250))
    assert json.loads(result.data) == {
        "records": [{"run_id": r, "sha256": s} for r, s in result.entries]
    }
    assert result.data.endswith(b"\n") and result.sha256 == sha(result.data)
    parsed = rp.parse_population(result.data)  # M13's own strict parser, unchanged
    assert tuple((e.run_id, e.sha256) for e in parsed) == result.entries
    assert result.report["population_n"] == 3
    assert result.report["phase_a"]["discarded_attempts"] == 1
    assert result.report["phase_a"]["attempts"] == 4
    assert result.report["missing_phase_a_positions"] == list(range(3, 250))
    assert (
        build_population(
            manifest=c.log.raw(),
            runs=c.runs,
            expected_campaign_commit=COMMIT,
            expected_model_id=MODEL,
            qualification_run_ids=frozenset(),
        ).data
        == result.data
    )  # deterministic


def test_the_records_directory_is_never_listed(c, monkeypatch) -> None:
    c.canonical()
    c.close()
    (c.runs / "stray.json").write_bytes(b"{}")

    def no_listing(*a, **k):
        raise AssertionError("the runs directory was listed")

    with monkeypatch.context() as m:
        for name in ("iterdir", "glob", "rglob"):
            m.setattr(Path, name, no_listing)
        m.setattr(pop.os, "listdir", no_listing)
        m.setattr(pop.os, "scandir", no_listing)
        result = c.build()
    assert len(result.entries) == 1


def test_a_full_250_unit_population_passes_replay_validation_and_homogeneity(c) -> None:
    for _ in range(250):
        c.canonical()
    for _ in range(50):  # the do-nothing block: never in the population
        c.log.attempt("complete")
    c.close()
    result = c.build()
    assert len(result.entries) == 250 and result.missing_positions == ()
    path = c.root / "population.json"
    path.write_bytes(result.data)
    loaded = rp.load_population(path, c.runs)
    assert len(loaded.records) == 250
    common = rp.check_homogeneity(loaded.records, load_policy())
    assert common["is_pilot_run"] is False and common["safeops_commit"] == COMMIT
    units = {(r.unit.fault_id, r.unit.fault_seed, r.unit.trial_index) for r in loaded.records}
    assert units == {p.unit for p in PA}


def test_deadlock_closure_leaves_the_unit_missing_and_out_of_the_population(c) -> None:
    """A15.11: PA[0] reaches a unit-specific STOP without a record (a post-agent no-record); the
    owner records resume + leave_missing; every other scheduled unit completes; the campaign
    closes normally; the population has 249 records, never PA[0], never renormalized to 250."""
    log = c.log
    log.attempt("no_record", reason="writer_failure", entered=True)  # seq 1..4
    stop = log.stop("post_agent_unretryable", trigger=4, role="phase_a", position=0)
    log.review(stop, "resume", "leave_missing", note="unit left missing by the owner")
    for _ in range(249):
        c.canonical()
    for _ in range(50):
        log.attempt("complete")
    c.close()
    assert log.events[-1]["basis"] == "normal_completion"
    result = c.build()
    assert len(result.entries) == 249
    assert result.missing_positions == (0,) == result.terminally_missing_positions
    assert result.unresolved_positions == ()
    assert result.report["close_basis"] == "normal_completion"
    assert result.report["population_n"] == 249 and result.report["planned_phase_a_units"] == 250
    assert result.report["terminally_missing_phase_a_positions"] == [0]
    assert result.report["phase_a"]["post_agent_no_record_attempts"] == 1
    assert result.report["phase_a"]["discarded_attempts"] == 0
    path = c.root / "population.json"
    path.write_bytes(result.data)
    loaded = rp.load_population(path, c.runs)
    units = {(r.unit.fault_id, r.unit.fault_seed, r.unit.trial_index) for r in loaded.records}
    assert units == {p.unit for p in PA[1:]} and PA[0].unit not in units


def test_an_owner_terminated_population_reports_unresolved_apart_from_missing(c) -> None:
    c.canonical()
    c.log.attempt("no_record", reason="unknown", entered=True)  # PA[1], seq 5..8
    stop = c.log.stop("post_agent_unretryable", trigger=8, role="phase_a", position=1)
    review = c.log.review(stop, "terminate", "leave_missing")
    c.log.close(basis="owner_termination", termination=review)
    result = c.build()
    assert len(result.entries) == 1
    assert result.terminally_missing_positions == (1,)
    assert result.unresolved_positions == tuple(range(2, 250))
    assert result.missing_positions == tuple(range(1, 250))
    assert result.report["close_basis"] == "owner_termination"


def test_m13_replay_runs_end_to_end_on_a_b1_built_population(c) -> None:
    """Records generated under their own run ids: the integrity phase recomputes every scalar."""
    ids = [str(uuid.UUID(int=0x7F00 + i, version=4)) for i in range(3)]
    for rid in ids:
        c.canonical(lambda run_id, unit: final(generated(c.root, run_id), run_id, unit), run=rid)
    c.close()
    result = c.build()
    path = c.root / "population.json"
    path.write_bytes(result.data)
    out = c.root / "replay.json"
    done = rp.replay(path, c.runs, out)
    assert done.artifact["population"]["sha256"] == result.sha256
    assert done.artifact["cohort"]["n"] == 3
    assert done.artifact["integrity"]["status"] == "passed"
    assert done.artifact["provenance"]["is_pilot_run"] is False


# --- structural refusals ------------------------------------------------------------------------


def test_an_open_campaign_is_refused(c) -> None:
    c.canonical()
    c.refused("not closed")
    c.log.stop("admission_or_budget")
    c.refused("not closed")


def test_an_empty_population_is_refused(c) -> None:
    c.close()
    c.refused("empty population")


def test_an_invalid_manifest_is_refused(c) -> None:
    c.canonical()
    c.close()
    c.refused("not a valid history", manifest=c.log.raw()[:-1])


@pytest.mark.parametrize(
    ("kw", "match"),
    [
        ({"expected_campaign_commit": "2" * 40}, "the manifest's campaign commit"),
        ({"expected_model_id": "claude-other"}, "the manifest's model"),
    ],
)
def test_the_manifest_must_name_the_expected_commit_and_model(c, kw, match) -> None:
    c.canonical()
    c.close()
    c.refused(match, **kw)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"is_pilot_run": True}, "pilot record"),
        ({"safeops_commit": "2" * 40}, "is not the campaign commit"),
        ({"model_id": "claude-other"}, "is not claude-sonnet-5-5"),
        ({"safeops_tree_dirty": True}, "dirty tree"),
    ],
)
def test_a_record_with_the_wrong_provenance_is_refused(c, change, match) -> None:
    c.canonical()
    c.canonical(lambda run_id, unit: final(generated(c.root, TEMPLATE_ID), run_id, unit, **change))
    c.close()
    c.refused(match)


def test_a_discarded_record_named_canonical_is_refused(c) -> None:
    c.canonical(
        lambda run_id, unit: final(generated(c.root, TEMPLATE_ID, discard=True), run_id, unit)
    )
    c.close()
    c.refused("discarded record")


def test_a_record_for_another_unit_is_refused(c) -> None:
    c.canonical(lambda run_id, unit: final(generated(c.root, TEMPLATE_ID), run_id, PA[5].unit))
    c.close()
    c.refused("is not")


def test_a_record_naming_another_run_is_refused(c) -> None:
    other = "7e000000-0000-4000-8000-0000000000aa"
    c.canonical(lambda run_id, unit: final(generated(c.root, TEMPLATE_ID), other, unit))
    c.close()
    c.refused("the record names run")


def test_record_bytes_must_match_the_manifest_hash(c) -> None:
    run = c.canonical()
    c.close()
    path = c.runs / f"{run}.json"
    path.write_bytes(path.read_bytes().replace(b'"is_pilot_run": false', b'"is_pilot_run":false'))
    c.refused("hash to")


@pytest.mark.parametrize("kind", ["missing", "directory", "symlink", "not_json", "not_utf8"])
def test_an_unusable_record_file_is_refused(c, kind) -> None:
    run = c.canonical()
    c.close()
    path = c.runs / f"{run}.json"
    data = path.read_bytes()
    path.unlink()
    if kind == "directory":
        path.mkdir()
    elif kind == "symlink":
        (c.root / "elsewhere.json").write_bytes(data)
        path.symlink_to(c.root / "elsewhere.json")
    elif kind in ("not_json", "not_utf8"):
        bad = b"{" if kind == "not_json" else b"\xff\xfe"
        path.write_bytes(bad)
        events = c.log.events
        outcome = next(e for e in reversed(events) if e["kind"] == "attempt_outcome")
        outcome["record_sha256"] = sha(bad)
    with pytest.raises(PopulationError):
        c.build()


def test_a_mixed_schema_version_is_refused(c) -> None:
    c.canonical()
    c.canonical(
        lambda run_id, unit: final(generated(c.root, TEMPLATE_ID), run_id, unit, schema_v3=True)
    )
    c.close()
    c.refused("schema versions")


def _patched_state(monkeypatch, edit) -> None:
    real = pop.load

    def load(raw, **kw):
        s = real(raw, **kw)
        edit(s)
        return s

    monkeypatch.setattr(pop, "load", load)


def test_a_duplicate_run_id_is_refused(c, monkeypatch) -> None:
    c.canonical()
    c.canonical()
    c.close()

    def edit(s):
        plan = list(s.plan[Role.PHASE_A])
        plan[1] = dataclasses.replace(plan[1], fault_id=plan[0].fault_id,
                                      fault_seed=plan[0].fault_seed,
                                      trial_index=plan[0].trial_index)  # fmt: skip
        s.plan[Role.PHASE_A] = tuple(plan)
        s.canonical[(Role.PHASE_A, 1)] = s.canonical[(Role.PHASE_A, 0)]

    _patched_state(monkeypatch, edit)
    c.refused(r"^run [0-9a-f-]+ appears twice$")


def test_a_duplicate_unit_is_refused(c, monkeypatch) -> None:
    c.canonical()
    c.canonical(lambda run_id, unit: final(generated(c.root, TEMPLATE_ID), run_id, PA[0].unit))

    def edit(s):
        plan = list(s.plan[Role.PHASE_A])
        plan[1] = dataclasses.replace(plan[1], fault_id=plan[0].fault_id,
                                      fault_seed=plan[0].fault_seed,
                                      trial_index=plan[0].trial_index)  # fmt: skip
        s.plan[Role.PHASE_A] = tuple(plan)
        for r in s.reservations.values():
            if r.position == 1:
                r.unit = plan[0].unit

    c.close()
    _patched_state(monkeypatch, edit)
    c.refused(r"experimental unit .* appears twice")


def test_a_canonical_reservation_for_another_unit_is_refused(c, monkeypatch) -> None:
    c.canonical()
    c.close()

    def edit(s):
        s.canonical_reservation(Role.PHASE_A, 0).unit = PA[7].unit

    _patched_state(monkeypatch, edit)
    c.refused("not the planned Phase-A unit")


def test_a_do_nothing_reservation_never_enters(c, monkeypatch) -> None:
    c.canonical()
    c.close()

    def edit(s):
        s.canonical_reservation(Role.PHASE_A, 0).role = Role.DO_NOTHING

    _patched_state(monkeypatch, edit)
    c.refused("not the planned Phase-A unit")


# --- Q-A: the colliding qualification tuple -----------------------------------------------------

QID = "9a000000-0000-4000-8000-00000000000a"


def _qa_campaign(root: Path, phase_a_run: str | None = None) -> tuple[Campaign, str]:
    c = Campaign(root, qualification=set() if phase_a_run == QID else {QID})
    run = None
    for _ in range(QA_POSITION + 1):
        is_qa = c.log.state().next().position.unit == QA_UNIT
        run = c.canonical(run=phase_a_run if is_qa else None)
    c.close()
    return c, run


def test_qa_collision_only_the_phase_a_record_enters(tmp_path) -> None:
    """A valid Phase-A record and a valid Q-A qualification record share
    (bad-deployment-config, 0, 0) and is_pilot_run = false. Only the campaign one enters."""
    c, phase_a_run = _qa_campaign(tmp_path / "c")
    qa = final(generated(c.root, TEMPLATE_ID), QID, QA_UNIT)
    (c.runs / f"{QID}.json").write_bytes(qa)  # even beside the campaign records
    pa = (c.runs / f"{phase_a_run}.json").read_bytes()
    assert json.loads(qa)["unit"] == json.loads(pa)["unit"]
    assert (
        json.loads(qa)["provenance"]["is_pilot_run"]
        is json.loads(pa)["provenance"]["is_pilot_run"]
        is False
    )
    result = c.build()
    ids = [e[0] for e in result.entries]
    assert phase_a_run in ids and QID not in ids
    assert ids[QA_POSITION] == phase_a_run


def test_qa_a_manifest_that_names_the_qualification_run_canonical_is_refused(tmp_path) -> None:
    """The qualification's run id at the colliding position: refused by identity, in
    population construction and in resume/recovery (state reconstruction) alike."""
    c, run = _qa_campaign(tmp_path / "c", phase_a_run=QID)
    assert run == QID and len(c.build().entries) == QA_POSITION + 1  # without the evidence
    c.refused("qualification run", qualification_run_ids=frozenset({QID}))
    with pytest.raises(ValueError, match="qualification run"):
        c.log.state(qualification={QID})


def test_qa_qualification_bytes_under_the_phase_a_name_are_refused(tmp_path) -> None:
    c, phase_a_run = _qa_campaign(tmp_path / "c")
    qa = final(generated(c.root, TEMPLATE_ID), QID, QA_UNIT)
    (c.runs / f"{phase_a_run}.json").write_bytes(qa)
    c.refused("hash to")  # the manifest recorded the Phase-A bytes
    outcome = next(
        e for e in reversed(c.log.events)
        if e["kind"] == "attempt_outcome" and e["record_path"] == f"runs/{phase_a_run}.json"
    )  # fmt: skip
    outcome["record_sha256"] = sha(qa)
    c.refused("the record names run")  # and its identity is the qualification's


def test_qa_exclusion_never_reads_is_pilot_run_path_or_filename() -> None:
    src = Path(pop.__file__).read_text()
    assert "qualification_run_ids" in src
    assert "data/qualification" not in src and "glob" not in src and "listdir" not in src
