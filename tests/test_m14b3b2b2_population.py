"""M14B-3b-2b-2: `safeops campaign population --out` (decision 0045 §4.1, §6; decision 0047 §6.1,
§7.1, §7.2, §11, A15.6, A15.11, A19.4, A19.9).

The population is B1's `build_population` over the closed campaign manifest, written verbatim to
the operator's explicit `--out`: exactly `{"records": [{"run_id", "sha256"}, ...]}` in schedule
order, canonical JSON plus one newline; one canonical record (the first completed) per planned
Phase-A unit; the SHA-256 of each record's exact stored bytes, never reserialized. Qualification
(even with `is_pilot_run = false`), pilot, smoke, do-nothing, discarded, noncanonical and foreign
records never enter; discarded and other non-population attempts stay retained in the manifest
and are reported. Records and the manifest are never modified; an existing file is never
overwritten; nothing is ever written under a `data/runs/` directory or inside the campaign's or
the qualification's evidence directories. Records are real V4 records the production runner and
writer produced offline (M13B's corpus pattern), given the campaign identity in a temporary copy.
Offline: no provider, no cluster."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from m14b3b2b2_fakes import PA, CWorld, resolve_do_nothing

from safeops.experiment import replay as rp
from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign.execution import closing as K
from safeops.experiment.campaign.execution.commands import Code
from tests.test_m14b1_population import TEMPLATE_ID, final, generated


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def world(tmp_path) -> CWorld:
    return CWorld(tmp_path)


def template(world: CWorld):
    return lambda run_id, unit: final(generated(world.tmp, TEMPLATE_ID), run_id, unit)


def out_path(world: CWorld, name: str = "population.json") -> Path:
    d = world.tmp / "out"
    d.mkdir(exist_ok=True)
    return d / name


def run_population(world: CWorld, out: Path):
    return K.guarded(lambda: K.population(world.where, out))


def closed_with(world: CWorld, n: int = 3, *, maker=None) -> list[str]:
    ids = [world.canonical(maker or template(world)) for _ in range(n)]
    world.terminate()
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    return ids


def b1(world: CWorld) -> pop.PopulationResult:
    return pop.build_population(
        manifest=world.raw(),
        runs=world.runs,
        expected_campaign_commit=world.w.commit,
        expected_model_id="claude-sonnet-5-5",
        qualification_run_ids=frozenset({world.qrid}),
    )


def files(root: Path) -> dict:
    return {
        str(p.relative_to(root)): (p.read_bytes(), os.lstat(p).st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink()
    }


# --- the format and the canonical rule -------------------------------------------------------


def test_the_file_is_exactly_b1s_0045_population_bytes(world) -> None:
    ids = closed_with(world)
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.OK, o
    data = out.read_bytes()
    assert data == b1(world).data
    assert data.endswith(b"\n") and data.count(b"\n") == 1
    doc = json.loads(data)
    assert list(doc) == ["records"]
    assert [list(e) for e in doc["records"]] == [["run_id", "sha256"]] * 3
    assert [e["run_id"] for e in doc["records"]] == ids  # schedule order
    for e in doc["records"]:
        assert e["sha256"] == sha((world.runs / f"{e['run_id']}.json").read_bytes())
    assert data == (
        json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode() + b"\n"
    )
    parsed = rp.parse_population(data)  # M13's own strict parser, unchanged
    assert [(p.run_id, p.sha256) for p in parsed] == [
        (e["run_id"], e["sha256"]) for e in doc["records"]
    ]
    assert f"sha256 {sha(data)}" in " ".join(o.lines)
    assert "records 3" in " ".join(o.lines)


def test_the_first_completed_record_is_canonical_and_a_discard_never_enters(world) -> None:
    book = world.book
    unit = book.state().next().position.unit
    rid = book.reserve()
    book.admit(rid)
    book.start(rid)
    discarded_run = book._run(rid)
    raw = final(generated(world.tmp, TEMPLATE_ID, discard=True), discarded_run, unit)
    world.runs.mkdir(exist_ok=True)
    (world.runs / f"{discarded_run}.json").write_bytes(raw)
    book.discard(rid, phase="pre_agent", cause="pre_run_dirty")
    book.events[-1]["record_sha256"] = sha(raw)
    book.rebuilt(trigger=rid)
    first = world.canonical(template(world))  # the same unit's first completed attempt
    world.canonical(template(world))
    world.terminate()
    book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.OK, o
    ids = [e["run_id"] for e in json.loads(out.read_bytes())["records"]]
    assert ids[0] == first and discarded_run not in ids
    text = " ".join(o.lines)
    assert '"discarded_attempts": 1' in text and '"attempts": 3' in text


def test_retained_accounting_is_reported_never_dropped(world) -> None:
    world.canonical(template(world))
    book = world.book
    book.attempt("no_record", reason="writer_failure", entered=True)  # PA[1]: post-agent no-record
    stop = book.stop("post_agent_unretryable", trigger=book.last, role="phase_a", position=1)
    book.review(stop, "terminate", "leave_missing", note="offline")
    book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    o = run_population(world, out_path(world))
    assert o.code is Code.OK, o
    report = json.loads(o.lines[-1].removeprefix("accounting: "))
    assert report["close_basis"] == "owner_termination"
    assert report["population_n"] == 1 and report["planned_phase_a_units"] == 250
    assert report["terminally_missing_phase_a_positions"] == [1]
    assert report["unresolved_phase_a_positions"] == list(range(2, 250))
    assert report["phase_a"]["post_agent_no_record_attempts"] == 1
    assert report["do_nothing"]["planned"] == 50


def test_the_full_campaign_population_excludes_the_do_nothing_block(world) -> None:
    """A full normal close (250 canonical + the B1-only do-nothing fixture): 250 records, none
    of them a do-nothing run, even with a file named after a do-nothing run in runs/."""
    maker = template(world)
    world.complete_phase_a(maker)
    resolve_do_nothing(world.book)
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    state = world.state()
    dn_runs = {r.run_id for r in state.reservations.values() if r.role.value == "do_nothing"}
    assert len(dn_runs) == 50
    some = sorted(dn_runs)[0]
    (world.runs / f"{some}.json").write_bytes(maker(some, PA[0].unit))  # a decoy, never read
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.OK, o
    ids = [e["run_id"] for e in json.loads(out.read_bytes())["records"]]
    assert len(ids) == 250 and not (dn_runs & set(ids))
    assert (
        json.loads(o.lines[-1].removeprefix("accounting: "))["close_basis"] == "normal_completion"
    )


# --- structural exclusions ---------------------------------------------------------------------


def test_a_qualification_record_with_is_pilot_run_false_never_enters(world) -> None:
    """Q-A: the qualification's record carries Phase-A's colliding tuple and is_pilot_run false,
    even beside the campaign records: only the campaign's canonical record enters."""
    ids = closed_with(world, 1)
    unit = PA[0].unit
    qa = final(generated(world.tmp, TEMPLATE_ID), world.qrid, unit)
    assert json.loads(qa)["provenance"]["is_pilot_run"] is False
    (world.runs / f"{world.qrid}.json").write_bytes(qa)
    out = out_path(world)
    assert run_population(world, out).code is Code.OK
    listed = [e["run_id"] for e in json.loads(out.read_bytes())["records"]]
    assert listed == ids and world.qrid not in listed


def test_a_manifest_naming_the_qualification_run_canonical_is_refused(world) -> None:
    world.canonical(template(world), run=world.qrid)
    with pytest.raises(ValueError, match="qualification run"):
        world.book.flush()  # B1's fold refuses it by identity, before anything is written


def test_a_qualification_run_forced_into_the_manifest_is_an_integrity_failure(world) -> None:
    world.canonical(template(world), run=world.qrid)
    world.terminate()
    world.manifest.write_bytes(world.book.raw())  # forged around B1's write path
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists()
    assert "qualification run" in o.lines[0]


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"is_pilot_run": True}, "pilot record"),  # a pilot or smoke record (is_pilot_run true)
        ({"safeops_commit": "2" * 40}, "is not the campaign commit"),
        ({"model_id": "claude-other"}, "is not claude-sonnet-5-5"),
        ({"safeops_tree_dirty": True}, "dirty tree"),
    ],
)
def test_pilot_smoke_and_foreign_provenance_records_are_refused(world, change, match) -> None:
    world.canonical(template(world))
    world.canonical(lambda rid, u: final(generated(world.tmp, TEMPLATE_ID), rid, u, **change))
    world.terminate()
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists()
    assert match in o.lines[0]


def test_a_discarded_record_named_canonical_is_refused(world) -> None:
    world.canonical(lambda rid, u: final(generated(world.tmp, TEMPLATE_ID, discard=True), rid, u))
    world.terminate()
    world.book.flush()
    K.guarded(lambda: K.close(world.where))
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists() and "discarded record" in o.lines[0]


def test_a_duplicate_experimental_unit_is_refused(world, monkeypatch) -> None:
    import dataclasses

    from safeops.experiment.campaign.schedule import Role

    world.canonical(template(world))
    world.canonical(lambda rid, u: final(generated(world.tmp, TEMPLATE_ID), rid, PA[0].unit))
    world.terminate()
    world.book.flush()
    K.guarded(lambda: K.close(world.where))
    real = pop.load

    def load(raw, **kw):  # B1's own duplicate check, reached as in tests/test_m14b1_population.py
        s = real(raw, **kw)
        plan = list(s.plan[Role.PHASE_A])
        plan[1] = dataclasses.replace(
            plan[1],
            fault_id=plan[0].fault_id,
            fault_seed=plan[0].fault_seed,
            trial_index=plan[0].trial_index,
        )
        s.plan[Role.PHASE_A] = tuple(plan)
        for r in s.reservations.values():
            if r.position == 1:
                r.unit = plan[0].unit
        return s

    monkeypatch.setattr(pop, "load", load)
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists()
    assert "appears twice" in o.lines[0]


# --- stored bytes ------------------------------------------------------------------------------


def test_record_digests_are_of_the_exact_stored_bytes_never_reserialized(world) -> None:
    """A record stored in a valid but non-writer serialization (compact JSON): its listed digest
    is of those exact bytes, not of any reserialization, and the record is never rewritten."""

    def compact(rid, unit):
        d = json.loads(final(generated(world.tmp, TEMPLATE_ID), rid, unit))
        return json.dumps(d, separators=(",", ":"), sort_keys=False).encode()

    (run,) = closed_with(world, 1, maker=compact)
    stored = (world.runs / f"{run}.json").read_bytes()
    reserialized = (json.dumps(json.loads(stored), sort_keys=True, indent=2) + "\n").encode()
    assert sha(stored) != sha(reserialized)
    before = files(world.tmp)
    out = out_path(world)
    assert run_population(world, out).code is Code.OK
    (entry,) = json.loads(out.read_bytes())["records"]
    assert entry == {"run_id": run, "sha256": sha(stored)}
    after = files(world.tmp)
    added = set(after) - set(before)
    assert added == {str(out.relative_to(world.tmp))}
    assert {k: after[k] for k in before} == before  # nothing else changed, byte or mtime


def test_altered_record_bytes_are_refused_with_nothing_written(world) -> None:
    (run,) = closed_with(world, 1)
    path = world.runs / f"{run}.json"
    path.write_bytes(path.read_bytes().replace(b'"is_pilot_run": false', b'"is_pilot_run":false'))
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists() and "hash to" in o.lines[0]


# --- when and where ----------------------------------------------------------------------------


def test_population_before_close_is_refused_with_nothing_written(world) -> None:
    world.canonical(template(world))
    world.book.flush()
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.REFUSED and not out.exists() and "not closed" in o.lines[0]


def test_a_termination_close_with_no_canonical_record_has_no_population(world) -> None:
    world.terminate()
    world.book.flush()
    assert K.guarded(lambda: K.close(world.where)).code is Code.OK
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.REFUSED and not out.exists() and "empty population" in o.lines[0]


def test_a_termination_close_population_holds_only_canonical_records(world) -> None:
    ids = closed_with(world, 2)
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.OK
    assert [e["run_id"] for e in json.loads(out.read_bytes())["records"]] == ids
    report = json.loads(o.lines[-1].removeprefix("accounting: "))
    assert report["close_basis"] == "owner_termination"
    assert report["unresolved_phase_a_positions"] == list(range(2, 250))


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling", "directory"])
def test_an_existing_out_is_never_overwritten(world, kind) -> None:
    closed_with(world, 1)
    out = out_path(world)
    if kind == "file":
        out.write_bytes(b"keep")
    elif kind == "symlink":
        (world.tmp / "target.json").write_bytes(b"keep")
        out.symlink_to(world.tmp / "target.json")
    elif kind == "dangling":
        out.symlink_to(world.tmp / "nowhere.json")
    else:
        out.mkdir()
    o = run_population(world, out)
    assert o.code is Code.REFUSED and "never overwritten" in o.lines[0]
    if kind == "file":
        assert out.read_bytes() == b"keep"
    if kind == "symlink":
        assert (world.tmp / "target.json").read_bytes() == b"keep"
    assert not (world.tmp / "nowhere.json").exists()


def test_a_second_population_run_refuses_and_keeps_the_first(world) -> None:
    closed_with(world, 1)
    out = out_path(world)
    assert run_population(world, out).code is Code.OK
    first = out.read_bytes()
    o = run_population(world, out)
    assert o.code is Code.REFUSED and out.read_bytes() == first


def _forbidden(world: CWorld, which: str) -> Path:
    if which == "repo_data_runs":
        d = world.repo / "data" / "runs"
    elif which == "nested_data_runs":
        d = world.tmp / "elsewhere" / "data" / "runs" / "sub"
    elif which == "campaign_runs":
        d = world.runs
    elif which == "campaign_dir":
        d = world.campaign
    elif which == "campaign_subdir":
        d = world.campaign / "attempts"
    elif which == "qualification_root":
        d = world.root
    else:
        raise AssertionError(which)
    d.mkdir(parents=True, exist_ok=True)
    return d / "population.json"


@pytest.mark.parametrize(
    "which",
    [
        "repo_data_runs",
        "nested_data_runs",
        "campaign_runs",
        "campaign_dir",
        "campaign_subdir",
        "qualification_root",
    ],
)
def test_forbidden_locations_are_refused_with_nothing_written(world, which) -> None:
    closed_with(world, 1)
    out = _forbidden(world, which)
    before = files(world.tmp)
    o = run_population(world, out)
    assert o.code is Code.REFUSED, o
    assert not out.exists() and files(world.tmp) == before


def test_a_symlinked_or_aliased_route_into_a_forbidden_directory_is_refused(world) -> None:
    closed_with(world, 1)
    runs = world.repo / "data" / "runs"
    runs.mkdir(parents=True)
    link = world.tmp / "innocent"
    link.symlink_to(runs)
    o = run_population(world, link / "population.json")
    assert o.code is Code.REFUSED and not (runs / "population.json").exists()
    alias = world.repo / "Data" / "Runs"
    if alias.exists() and os.path.samefile(alias, runs):  # a case-insensitive filesystem
        o = run_population(world, alias / "population.json")
        assert o.code is Code.REFUSED and not (runs / "population.json").exists()


def test_a_missing_out_directory_is_refused(world) -> None:
    closed_with(world, 1)
    out = world.tmp / "no-such-dir" / "population.json"
    o = run_population(world, out)
    assert o.code is Code.REFUSED and not out.parent.exists()


def test_the_population_never_takes_the_campaign_lock(world) -> None:
    from m14b3b2a_fakes import other_process_holding

    closed_with(world, 1)
    out = out_path(world)
    with other_process_holding(world.campaign):
        o = run_population(world, out)
    assert o.code is Code.OK and out.is_file()


# --- authority ---------------------------------------------------------------------------------


def test_the_expected_commit_and_model_come_from_the_anchored_freeze_only(world) -> None:
    """build_population's expected commit and model are read from freeze.json, whose bytes must
    hash to the manifest's own freeze anchor (A18.2): a changed freeze is contradictory evidence."""
    closed_with(world, 1)
    freeze = world.campaign / fz.FREEZE_FILENAME
    raw = freeze.read_bytes()
    doc = json.loads(raw)
    doc["campaign_commit"] = "3" * 40
    freeze.write_bytes(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode() + b"\n")
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists()
    assert "freeze anchor" in o.lines[0]
    freeze.write_bytes(raw)
    assert run_population(world, out).code is Code.OK


def test_a_missing_freeze_is_refused(world) -> None:
    closed_with(world, 1)
    (world.campaign / fz.FREEZE_FILENAME).unlink()
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.REFUSED and not out.exists()


def test_a_reconciliation_problem_is_an_integrity_failure(world) -> None:
    closed_with(world, 1)
    rdir = world.campaign / "reconciliations"
    rdir.mkdir()
    (rdir / f"{uuid.uuid4()}.json").write_text("{}")
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.INTEGRITY and not out.exists()
    assert "reconciliation" in o.lines[0]


def test_without_qualification_authority_population_is_refused(world) -> None:
    import shutil

    closed_with(world, 1)
    shutil.rmtree(world.root)
    out = out_path(world)
    o = run_population(world, out)
    assert o.code is Code.REFUSED and not out.exists()


def test_without_a_campaign_population_is_refused_and_writes_nothing(tmp_path) -> None:
    where = SimpleNamespace(
        campaign_dir=tmp_path / "data" / "campaign" / "m14",
        qualification_root=tmp_path / "data" / "qualification" / "m14",
        repo_root=tmp_path,
    )
    out = tmp_path / "population.json"
    o = K.guarded(lambda: K.population(where, out))
    assert o.code is Code.REFUSED and list(tmp_path.iterdir()) == []


def test_the_cli_population_writes_once_and_refuses_after(world, monkeypatch) -> None:
    from m14b3b2b1_fakes import invoke

    from safeops.experiment.campaign.execution import production as prod_mod

    monkeypatch.setattr(
        prod_mod,
        "locations",
        lambda: SimpleNamespace(
            campaign_dir=world.campaign,
            qualification_root=world.root,
            repo_root=world.repo,
            manifest_path=world.manifest,
        ),
    )
    closed_with(world, 2)
    out = out_path(world)
    r = invoke("campaign", "population", "--out", str(out))
    assert r.exit_code == 0, r.output
    assert out.read_bytes() == b1(world).data
    r = invoke("campaign", "population", "--out", str(out))
    assert r.exit_code == 12 and "never overwritten" in r.output
