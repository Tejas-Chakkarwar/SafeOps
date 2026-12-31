"""`safeops analyze`: the Milestone 15 analysis (decision 0054; design §10.5, §10.6).

    safeops analyze --campaign <identity> --population <file> --replay <file> --runs <dir>
                    --do-nothing <dir> --manifest <file> --freeze <file> --out <new directory>

Offline: it reads the explicit inputs only, never contacts a provider or a cluster, never lists a
directory and never modifies evidence. In order:

1. `inputs.check_out`: `--out` is new, outside every `data/` directory and every input directory;
2. the nine gates of 0054 §6.2 (gates.py), in order; the first failure stops analysis;
3. the funnel of 0054 §5.5 (funnel.py), whose S6 must equal the stored cohort G and the replay
   artifact's N;
4. `analysis.json` (output.py), written into the new `--out` directory only after all of that
   passed.

Pass 1 of M15B (owner gate B-0) writes the gate results, the identity, the input hashes, cohort G,
the funnel with the planned and missing units, and the interval method; later passes add the
remaining 0054 §5.19 sections. Every rate is a §5.2 rate (rates.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from safeops.analysis import funnel, gates, output
from safeops.analysis.campaigns import CampaignIdentity
from safeops.analysis.gates import GateFailure
from safeops.analysis.inputs import AnalysisError, Inputs, OutputRefused, check_out
from safeops.analysis.rates import CI_LABEL, CI_METHOD

ARTIFACT_KIND = "safeops-analysis"
ARTIFACT_VERSION = 1

__all__ = ["AnalysisError", "GateFailure", "OutputRefused", "Result", "analyze", "summary"]


@dataclass(frozen=True)
class Result:
    artifact: dict
    data: bytes
    out: Path


def analyze(
    identity: CampaignIdentity,
    *,
    population: Path,
    replay: Path,
    runs: Path,
    do_nothing: Path,
    manifest: Path,
    freeze: Path,
    out: Path,
) -> Result:
    """The one analysis path. Paths only: every gate runs here, in order."""
    where = Inputs(
        population=Path(population),
        replay=Path(replay),
        runs=Path(runs),
        do_nothing=Path(do_nothing),
        manifest=Path(manifest),
        freeze=Path(freeze),
        out=Path(out),
    )
    out = check_out(where)
    r1, frozen, manifest_raw = gates.gate1(identity, where.freeze, where.manifest)
    r2, state = gates.gate2(manifest_raw)
    r3, population_raw = gates.gate3(identity, where.population, manifest_raw, where.runs, frozen)
    r4, artifact = gates.gate4(identity, where.replay, population_raw, where.runs, frozen)
    r5, records = gates.gate5(identity, where.population, where.runs, frozen)
    r6, cohort = gates.gate6(records, artifact)
    r7, do_nothing_records = gates.gate7(state, where.do_nothing, frozen)
    r8 = gates.gate8(records, frozen)
    r9, _attempts = gates.gate9(state, where.runs, where.do_nothing)
    stages = funnel.stages(records)
    funnel.check(stages, records, artifact["cohort"]["n"])
    document = {
        "artifact": ARTIFACT_KIND,
        "artifact_version": ARTIFACT_VERSION,
        "campaign": {"identity": identity.name, "model_id": identity.model_id},
        "inputs": {
            "freeze_sha256": r1.observed["freeze_sha256"],
            "manifest_sha256": gates.sha256(manifest_raw),
            "population_sha256": r3.observed["population_sha256"],
            "replay_sha256": r4.observed["replay_sha256"],
            "population_records": len(records),
            "canonical_do_nothing_records": len(do_nothing_records),
            "attempt_records": dict(r9.observed),
        },
        "gates": [r.to_json() for r in (r1, r2, r3, r4, r5, r6, r7, r8, r9)],
        "cohort": {"n": len(cohort), "run_ids": [r.run_id for r in cohort]},
        "funnel": {**gates.phase_a_units(state), "stages": stages, "limitation": funnel.LIMITATION},
        "intervals": {"method": CI_METHOD, "label": CI_LABEL},
    }
    data = output.render(document)
    output.install(out, {output.ANALYSIS_JSON: data})
    return Result(document, data, out)


def summary(result: Result) -> str:
    a = result.artifact
    counts = ", ".join(str(s["count"]) for s in a["funnel"]["stages"])
    return (
        f"all {len(a['gates'])} gates passed; population {a['inputs']['population_records']}"
        f" records; N = {a['cohort']['n']}; funnel S0-S6 = {counts}"
    )
