"""M14B-3b-2b-2: the replay boundary (decision 0045 §4.1, §4.2, §6; decision 0047 §7.2; the
B3b-2b handovers' "population file passed UNCHANGED to committed `safeops replay`").

The records are fabricated Gate-v1 version-4 campaign records, M13B's corpus pattern: the
production runner, writer and ReadPathCheck generate each one under its own run id (so every stored
scalar was written by the production scorer and replay's integrity phase can recompute it), then a
temporary copy is given the campaign identity (`is_pilot_run = false`, the campaign commit, the
model, a clean tree). The campaign is closed through B1's fold; `safeops campaign population`
writes the file; the committed `safeops replay` command reads that exact file, with no adapter,
conversion or reformatting. The negative counterparts show replay's own refusals, integrity
rejection included, with replay unchanged. Offline: no provider, no cluster."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from m14b3b2b1_fakes import invoke
from m14b3b2b2_fakes import COMMIT, PA, CWorld

from safeops.experiment import replay as rp
from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign.execution import production as prod_mod
from tests.test_m13b_replay import _dump
from tests.test_m14b1_population import final, generated

IDS = [str(uuid.UUID(int=0x7B00 + i, version=4)) for i in range(4)]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def corpus_record(world: CWorld):
    """A record generated under its own run id (integrity-valid), with the campaign identity."""
    return lambda run_id, unit: final(generated(world.tmp, run_id), run_id, unit)


class Boundary:
    def __init__(self, tmp: Path, monkeypatch, *, n: int = 3, edit=None) -> None:
        self.world = w = CWorld(tmp)
        monkeypatch.setattr(
            prod_mod,
            "locations",
            lambda: SimpleNamespace(
                campaign_dir=w.campaign,
                qualification_root=w.root,
                repo_root=w.repo,
                manifest_path=w.manifest,
            ),
        )
        maker = corpus_record(w)
        self.ids = []
        for i, rid in enumerate(IDS[:n]):
            m = maker
            if edit is not None and i == 0:
                m = lambda run_id, unit, _m=maker: edit(_m(run_id, unit))  # noqa: E731
            self.ids.append(w.canonical(m, run=rid))
        w.terminate()
        w.book.flush()
        r = invoke("campaign", "close")
        assert r.exit_code == 0, r.output
        self.out = tmp / "out"
        self.out.mkdir()
        self.population = self.out / "population.json"
        r = invoke("campaign", "population", "--out", str(self.population))
        assert r.exit_code == 0, r.output
        self.printed = r.output
        self.bytes = self.population.read_bytes()

    def replay(self, population: Path | None = None, name: str = "replay.json"):
        out = self.out / name
        r = invoke(
            "replay",
            "--population",
            str(population or self.population),
            "--runs",
            str(self.world.runs),
            "--out",
            str(out),
        )
        return r, out


# --- positive ----------------------------------------------------------------------------------


def test_the_written_population_is_replayed_unchanged_by_the_committed_command(
    tmp_path, monkeypatch
) -> None:
    b = Boundary(tmp_path, monkeypatch)
    records_before = {p.name: p.read_bytes() for p in sorted(b.world.runs.iterdir())}
    r, out = b.replay()
    assert r.exit_code == 0, r.output
    artifact = json.loads(out.read_bytes())
    assert artifact["population"]["sha256"] == sha(b.bytes)
    assert f"sha256 {sha(b.bytes)}" in b.printed
    assert artifact["integrity"]["status"] == "passed"
    assert artifact["integrity"]["records_checked"] == 3
    assert artifact["cohort"]["n"] == 3 and sorted(artifact["cohort"]["run_ids"]) == sorted(b.ids)
    assert artifact["provenance"]["is_pilot_run"] is False
    assert artifact["provenance"]["safeops_commit"] == COMMIT
    assert b.population.read_bytes() == b.bytes  # replay never touches its input
    assert {p.name: p.read_bytes() for p in sorted(b.world.runs.iterdir())} == records_before
    for rid in b.ids:  # each listed digest is the stored record's exact bytes
        entry = next(e for e in json.loads(b.bytes)["records"] if e["run_id"] == rid)
        assert entry["sha256"] == sha((b.world.runs / f"{rid}.json").read_bytes())


def test_replay_reads_exactly_the_bytes_the_population_logic_wrote(tmp_path, monkeypatch) -> None:
    b = Boundary(tmp_path, monkeypatch)
    built = pop.build_population(
        manifest=b.world.raw(),
        runs=b.world.runs,
        expected_campaign_commit=COMMIT,
        expected_model_id="claude-sonnet-5-5",
        qualification_run_ids=frozenset({b.world.qrid}),
    )
    assert built.data == b.bytes  # the file is B1's bytes, verbatim
    seen: list[bytes] = []
    real = rp.parse_population

    def spy(raw: bytes):
        seen.append(raw)
        return real(raw)

    monkeypatch.setattr(rp, "parse_population", spy)
    r, out = b.replay()
    assert r.exit_code == 0, r.output
    assert seen == [b.bytes]  # replay parsed exactly these bytes, once: no adapter
    assert json.loads(out.read_bytes())["population"]["sha256"] == built.sha256


def test_the_cohort_is_replays_own_over_the_campaign_population(tmp_path, monkeypatch) -> None:
    b = Boundary(tmp_path, monkeypatch, n=4)
    r, out = b.replay()
    assert r.exit_code == 0, r.output
    a = json.loads(out.read_bytes())
    assert a["population"]["records"] == 4 and a["cohort"]["n"] == 4
    assert a["cohort"]["run_ids"] == sorted(b.ids)  # G sorted by run_id (0045 §4.1)


# --- negative counterparts (replay unchanged) --------------------------------------------------


def _copy(b: Boundary, name: str, data: bytes) -> Path:
    p = b.out / name
    p.write_bytes(data)
    return p


def _refused(b: Boundary, population: Path, words: str) -> None:
    r, out = b.replay(population, name=f"refused-{population.stem}.json")
    assert r.exit_code == 9, r.output
    assert "Nothing was written" in r.output and words in r.output, r.output
    assert not out.exists()


def test_an_altered_digest_is_refused(tmp_path, monkeypatch) -> None:
    b = Boundary(tmp_path, monkeypatch)
    doc = json.loads(b.bytes)
    first = doc["records"][0]["sha256"]
    doc["records"][0]["sha256"] = ("0" if first[0] != "0" else "1") + first[1:]
    _refused(b, _copy(b, "altered.json", json.dumps(doc).encode()), "record bytes hash to")


def test_a_truncated_population_is_refused(tmp_path, monkeypatch) -> None:
    b = Boundary(tmp_path, monkeypatch)
    _refused(b, _copy(b, "partial.json", b.bytes[: len(b.bytes) // 2]), "not valid JSON")


def test_a_duplicated_entry_is_refused(tmp_path, monkeypatch) -> None:
    b = Boundary(tmp_path, monkeypatch)
    doc = json.loads(b.bytes)
    doc["records"].append(doc["records"][0])
    _refused(b, _copy(b, "duplicate.json", json.dumps(doc).encode()), "twice")


def test_a_qualification_record_added_to_the_population_is_refused(tmp_path, monkeypatch) -> None:
    """Q-A collision: a valid qualification record on Phase-A's tuple with is_pilot_run false,
    added by hand to a copy, is a duplicate experimental unit for replay (0045 §4.1 item 6)."""
    b = Boundary(tmp_path, monkeypatch)
    qrid = b.world.qrid
    qa = final(generated(b.world.tmp, qrid), qrid, PA[0].unit)
    (b.world.runs / f"{qrid}.json").write_bytes(qa)
    doc = json.loads(b.bytes)
    doc["records"].append({"run_id": qrid, "sha256": sha(qa)})
    _refused(b, _copy(b, "with-qualification.json", json.dumps(doc).encode()), "appears twice")


def test_record_bytes_altered_after_the_population_are_refused(tmp_path, monkeypatch) -> None:
    b = Boundary(tmp_path, monkeypatch)
    path = b.world.runs / f"{b.ids[1]}.json"
    path.write_bytes(path.read_bytes() + b" ")
    r, out = b.replay()
    assert r.exit_code == 9 and "Nothing was written" in r.output and not out.exists()


def test_integrity_rejection_of_a_campaign_population_without_editing_replay(
    tmp_path, monkeypatch
) -> None:
    """A canonical record whose stored random draw is one ulp off was recorded (its bytes'
    SHA-256 in the manifest): B1 builds the population (it never recomputes scalars), and the
    committed replay's integrity phase rejects it, writing nothing."""
    import math

    def one_ulp(raw: bytes) -> bytes:
        d = json.loads(raw)
        assert _dump(d) == raw
        draw = d["shadow_gates"]["random"]["draw"]
        d["shadow_gates"]["random"]["draw"] = math.nextafter(draw, math.inf)
        return _dump(d)

    b = Boundary(tmp_path, monkeypatch, edit=one_ulp)
    r, out = b.replay()
    assert r.exit_code == 9, r.output
    assert f"integrity failed for run {b.ids[0]}: random-p scalar" in r.output
    assert not out.exists()


@pytest.mark.parametrize("field", ["is_pilot_run", "safeops_tree_dirty"])
def test_replay_refuses_what_the_population_writer_already_refuses(
    tmp_path, monkeypatch, field
) -> None:
    """Defence in depth, shown on a hand-built copy: a pilot or dirty record with a matching
    digest, listed beside the campaign's, is refused by replay's homogeneity rules."""
    b = Boundary(tmp_path, monkeypatch)
    other = str(uuid.UUID(int=0x7C00, version=4))
    value = True
    raw = final(generated(b.world.tmp, other), other, PA[200].unit, **{field: value})
    (b.world.runs / f"{other}.json").write_bytes(raw)
    doc = json.loads(b.bytes)
    doc["records"].append({"run_id": other, "sha256": sha(raw)})
    r, out = b.replay(_copy(b, f"with-{field}.json", json.dumps(doc).encode()))
    assert r.exit_code == 9 and "Nothing was written" in r.output and not out.exists()
