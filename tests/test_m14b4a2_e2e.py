"""M14B-4a-2: the end-to-end offline run and real-format population exclusion (prompt §5 steps
10-12;
decision 0047 §5, §7.2; decision 0045 §4.1, §6; docs/decisions/0048).

Phase A is completed with synthetic, offline fixtures: four units have real Gate-v1 V4 campaign
records (the production runner, writer and ReadPathCheck generate each under its own run id, then a
copy is given the campaign identity, M13B's corpus pattern), and the owner leaves every other unit
missing (A15.11) after its owner-review no-record attempt. Then, through the real Typer app: the
next `safeops campaign run` executes the do-nothing block with the real do-nothing runner, record
writer and strict validator; `safeops campaign close` closes through B1's fold; `safeops campaign
population` writes the committed format; the committed `safeops replay` consumes that file
unchanged. The do-nothing records are real records of the new format, never a fake in its place.
Offline: no provider, no cluster."""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from types import SimpleNamespace

import pytest
from m14b3a_fakes import offline_reader
from m14b3b2b1_fakes import invoke
from m14b4a2_fakes import PA, DFlow

from safeops.experiment import schema as sc
from safeops.experiment.campaign import do_nothing_record as dr
from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.manifest import EventKind
from safeops.experiment.campaign.schedule import Role
from safeops.experiment.campaign.state import load
from tests.conftest import GUARD_COUNTS
from tests.test_m14b1_population import final, generated
from tests.test_m14b4a2_dispatch import Graph

RECORDED = 4  # Phase-A units with real records; the rest are left missing by the owner


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fabricate_phase_a(flow: DFlow) -> list[str]:
    """Phase A complete through B1's committed events: RECORDED canonical units with real records
    (written under runs/, the manifest holding their bytes' SHA-256), then for every other unit an
    owner-review no-record attempt, its STOP and the owner's resume + leave_missing. Every attempt
    is reconciled. Validated once by B1's fold before it is written."""
    runs = flow.w.campaign / "runs"
    runs.mkdir()
    events = [dict(e) for e in mf.parse_manifest(flow.raw())]
    opened = events[0]
    at = "2027-01-10T00:00:01Z"

    def add(kind, **fields):
        events.append(mf.make_event(kind, len(events), at, **fields))
        return len(events) - 1

    ids = []
    for i, p in enumerate(PA):
        rid = str(uuid.UUID(int=6 * 10**6 + i, version=4))
        run = str(uuid.UUID(int=5 * 10**6 + i, version=4))
        add(
            EventKind.ATTEMPT_RESERVED, reservation_id=rid, role="phase_a", position=p.position,
            fault_id=p.fault_id, fault_seed=p.fault_seed, trial_index=p.trial_index,
            attempt_number=1, run_id=run, campaign_commit=opened["campaign_commit"],
            model_id=opened["model_id"], cluster_instance=opened["cluster_instance"],
        )  # fmt: skip
        add(EventKind.ADMISSION_ACCEPTED, reservation_id=rid)
        add(EventKind.ATTEMPT_STARTED, reservation_id=rid)
        if i < RECORDED:
            data = final(generated(flow.tmp, run), run, p.unit)
            (runs / f"{run}.json").write_bytes(data)
            add(
                EventKind.ATTEMPT_OUTCOME, reservation_id=rid, status="completed",
                record_path=f"runs/{run}.json", record_sha256=sha(data), discard=None,
                no_record=None, reset_verified=True, recovered=False,
            )  # fmt: skip
            add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled",
                cost_usd="0.04")  # fmt: skip
            ids.append(run)
        else:
            trigger = add(
                EventKind.ATTEMPT_OUTCOME, reservation_id=rid, status="no_record",
                record_path=None, record_sha256=None, discard=None,
                no_record={"reason": "unknown", "agent_stage_entered": False},
                reset_verified=None, recovered=False,
            )  # fmt: skip
            add(EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting="reconciled",
                cost_usd="0")  # fmt: skip
            stop = add(
                EventKind.CAMPAIGN_STOPPED, reasons=["no_record_owner_review"],
                trigger_seq=trigger, role="phase_a", position=p.position,
                detail="offline fixture: owner-review no-record",
            )  # fmt: skip
            add(
                EventKind.OWNER_REVIEW, stop_seq=stop, disposition="resume",
                unit_disposition="leave_missing", note="offline fixture: left missing",
            )  # fmt: skip
    new = b"".join(mf.serialize_event(e) for e in events)
    state = load(new, qualification_run_ids=frozenset({flow.qrid}))
    assert state.phase_a_complete() and state.counts[Role.PHASE_A].canonical == RECORDED
    flow.w.manifest.write_bytes(new)
    return ids


class E2E:
    def __init__(self, tmp_path, monkeypatch) -> None:
        offline_reader(monkeypatch)
        self.flow = flow = DFlow(tmp_path, phase_a=0)
        self.phase_a_ids = fabricate_phase_a(flow)
        self.graph = Graph(flow)
        monkeypatch.setattr(prod_mod, "production", lambda environ=None: self.graph)
        monkeypatch.setattr(
            prod_mod,
            "locations",
            lambda: SimpleNamespace(
                campaign_dir=flow.w.campaign,
                qualification_root=flow.qw.root,
                repo_root=flow.w.root,
                manifest_path=flow.w.manifest,
            ),
        )
        self.provider_before = dict(GUARD_COUNTS["provider"])
        flow.dn_plan(*(["recovers", "no_recovery"] * 25))
        self.run = invoke("campaign", "run")
        self.close = invoke("campaign", "close")
        self.out = tmp_path / "out"
        self.out.mkdir()
        self.population = self.out / "population.json"
        self.pop = invoke("campaign", "population", "--out", str(self.population))

    def replay(self, population=None, name="replay.json"):
        out = self.out / name
        r = invoke(
            "replay", "--population", str(population or self.population),
            "--runs", str(self.flow.w.campaign / "runs"), "--out", str(out),
        )  # fmt: skip
        return r, out


def test_end_to_end_run_close_population_replay_and_structural_exclusion(
    tmp_path, monkeypatch
) -> None:
    """One offline campaign end to end (one setup: the do-nothing block is 50 real attempts)."""
    e2e = E2E(tmp_path, monkeypatch)
    _run_close_population_replay(e2e)
    _population_excludes_real_do_nothing_records(e2e)
    _replay_never_accepts_a_do_nothing_record(e2e)


def _run_close_population_replay(e2e) -> None:
    flow = e2e.flow
    assert e2e.run.exit_code == 0, e2e.run.output
    assert "exit do_nothing_complete" in e2e.run.output
    assert e2e.close.exit_code == 0, e2e.close.output
    assert "basis normal_completion" in e2e.close.output
    assert e2e.pop.exit_code == 0, e2e.pop.output
    state = flow.state()
    assert state.closed is not None and state.counts[Role.DO_NOTHING].canonical == 50
    # the do-nothing records are real records of the new family, written by the new writer
    paths = sorted(flow.dn_dir().glob("*.json"))
    assert len(paths) == 50
    effective = []
    for o in flow.dn_outcomes():
        raw = (flow.w.campaign / o["record_path"]).read_bytes()
        assert sha(raw) == o["record_sha256"]
        record = dr.validate_do_nothing_json(raw.decode())
        assert record.provenance.is_pilot_run is False and record.model_calls == []
        effective.append(record.effective)
    assert effective.count(True) == 25 and effective.count(False) == 25
    r, out = e2e.replay()
    assert r.exit_code == 0, r.output
    artifact = json.loads(out.read_bytes())
    assert artifact["integrity"]["status"] == "passed"
    assert artifact["integrity"]["records_checked"] == RECORDED
    assert sorted(artifact["cohort"]["run_ids"]) == sorted(e2e.phase_a_ids)
    assert artifact["population"]["sha256"] == sha(e2e.population.read_bytes())
    assert GUARD_COUNTS["provider"] == e2e.provider_before  # zero provider requests
    assert not any(
        e["kind"] == "attempt_accounted"
        and e["reservation_id"] in {x["reservation_id"] for x in flow.dn_reservations()}
        for e in flow.events()
    )  # zero provider cost: no do-nothing accounting exists
    assert flow.hits == []


def _population_excludes_real_do_nothing_records(e2e) -> None:
    flow = e2e.flow
    listed = {e["run_id"] for e in json.loads(e2e.population.read_bytes())["records"]}
    dn_ids = {e["run_id"] for e in flow.dn_reservations()}
    assert listed == set(e2e.phase_a_ids) and not (listed & dn_ids)
    # even a do-nothing record copied under runs/ never enters: membership is the manifest's
    runs = flow.w.campaign / "runs"
    for run_id in sorted(dn_ids)[:3]:
        shutil.copyfile(flow.dn_dir() / f"{run_id}.json", runs / f"{run_id}.json")
    built = pop.build_population(
        manifest=flow.raw(),
        runs=runs,
        expected_campaign_commit=flow.events()[0]["campaign_commit"],
        expected_model_id=flow.events()[0]["model_id"],
        qualification_run_ids=frozenset({flow.qrid}),
    )
    assert built.data == e2e.population.read_bytes()
    assert built.report["do_nothing"]["canonical"] == 50  # reported apart, never pooled


def _replay_never_accepts_a_do_nothing_record(e2e) -> None:
    flow = e2e.flow
    run_id = flow.dn_reservations()[0]["run_id"]
    raw = (flow.dn_dir() / f"{run_id}.json").read_bytes()
    with pytest.raises(sc.RecordValidationError):
        sc.validate_record_json(raw.decode())  # not a V1-V4 record at all
    runs = flow.w.campaign / "runs"
    shutil.copyfile(flow.dn_dir() / f"{run_id}.json", runs / f"{run_id}.json")
    forged = e2e.out / "forged.json"
    doc = json.loads(e2e.population.read_bytes())
    doc["records"].append({"run_id": run_id, "sha256": sha(raw)})
    forged.write_text(json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n")
    r, out = e2e.replay(forged, name="forged-replay.json")
    assert r.exit_code != 0 and not out.exists(), r.output
