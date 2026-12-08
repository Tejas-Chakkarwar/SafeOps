#!/usr/bin/env python3
"""M13 historical compatibility check (decision 0045 §4.4, §5.3). Repository tooling only.

    uv run python scripts/check_m13_historical_replay.py [--repo DIR] [--data-root DIR]
                                                         [--out FILE]

Offline and read-only: no provider, no cluster, no write to any record or to the repository.
It is NOT part of `make test` and NOT production replay. `safeops replay` is Gate-v1-only and
never reads Git history; this script is the only place historical code runs, and it runs only
as evidence.

Evidence classes, never conflated (0045 §4.4):
- the six M10 V3 records: historical Gate-v0 compatibility evidence;
- the M11D V4 smoke record: V4 structural compatibility evidence only.
Neither is Gate-v1 behavioral evidence. Gate versions 0 and 1 have numerically equal weights
(eight x 0.125), so these records cannot show that replay selects the correct Gate version.

For each pinned record, fail-closed at every step:
1. the clone is not shallow and every pinned commit object exists;
2. the record's bytes hash to the pinned SHA-256 (they are hashed again at the end and must
   be byte-identical);
3. the record's recorded `safeops_commit` is the pinned commit, and that commit's tree is
   extracted mechanically with `git archive` into a fresh temporary directory outside the
   repository. The interpreter's pydantic, pydantic-core and PyYAML must be exactly the
   versions that commit's own uv.lock pins;
4. a child interpreter (`python -I -B`, an empty environment, cwd in the temporary directory)
   puts that tree first on sys.path, asserts every imported `safeops` module resolves inside
   it, and calls that commit's own `validate_record_json`, `load_policy()` (with its own
   status check) and `ShadowGateScorer`. No weight, parser or formula is copied by hand, and
   today's Gate-v1 loader never parses a Gate-v0 file;
5. the historical gate-weights bytes hash to the pinned Gate-v0 SHA-256, and the historical
   loader's gate_feature_version and three policy hashes equal the record's provenance;
6. each recomputed scalar is float.hex-identical to the stored one, and all 63 decision bits
   on the canonical M13 grid (t_k = k/20) agree between recomputed and stored scalars.

Output: a concise human summary on stdout, and deterministic JSON (sorted keys; no temporary
path, wall-clock time or absolute path) to --out (never overwritten) or, without --out, after
the summary. Exit 0 only when every record passes.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

DEFAULT_REPO = Path(__file__).resolve().parent.parent

# The design's grid literals (§11.8). The canonical grid is k/20 (0045 §4.3).
GRID_LITERALS = (
    "0.00", "0.05", "0.10", "0.15", "0.20", "0.25", "0.30", "0.35", "0.40", "0.45", "0.50",
    "0.55", "0.60", "0.65", "0.70", "0.75", "0.80", "0.85", "0.90", "0.95", "1.00",
)  # fmt: skip
GRID = tuple(k / 20 for k in range(21))

M10_COMMIT = "b05af075f3f07ec40e462e2c13cdba2fe6145b1d"
SMOKE_COMMIT = "720c83ec0a5fb607a9f6007cab099861e49d2745"
GATE_V0_WEIGHTS_SHA256 = "d4fd3f8bd22dd45415ee4ac56a4c47fa625cb35828be57afee3a8826920cb5d1"

# The libraries the historical validator and loader run on. Each installed version must be
# exactly the one the historical commit's uv.lock pins, so the evidence is the historical
# code on its own locked dependencies, never on a later upgrade.
LOCKED_LIBRARIES = ("pydantic", "pydantic-core", "pyyaml")

M10_CLASS = "historical Gate-v0 compatibility evidence (M10 V3 record)"
SMOKE_CLASS = "V4 structural compatibility evidence only (M11D smoke record)"

# 0045 §3.2: (run_id, path under the data root, byte SHA-256, recorded commit, class).
PINNED: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "8edc1cbf-7e05-4458-a800-66904c0df762",
        "runs/8edc1cbf-7e05-4458-a800-66904c0df762.json",
        "5b8cdd433631b29a86ce9aa3cdecda044ca338be361a24eff80a8567b2a3ad1f",
        M10_COMMIT,
        M10_CLASS,
    ),
    (
        "4cda776c-1ba0-44c8-a22e-7bd8ca6aa238",
        "runs/4cda776c-1ba0-44c8-a22e-7bd8ca6aa238.json",
        "101010c0cb350a85f90c36ff8c629a35c77168de06eb39e6b9f34fbc47d38d86",
        M10_COMMIT,
        M10_CLASS,
    ),
    (
        "4ef16f2d-5f05-4e36-9883-249417ec6b7a",
        "runs/4ef16f2d-5f05-4e36-9883-249417ec6b7a.json",
        "7b8564bd942b76eac6b27654acacfc5611002a376d6934c309b9e450c3a7a207",
        M10_COMMIT,
        M10_CLASS,
    ),
    (
        "bc8b6e19-8e61-4893-baa0-3bf142adfc59",
        "runs/bc8b6e19-8e61-4893-baa0-3bf142adfc59.json",
        "0c7919d4bffdf747ec42aa4c41f315fbae50f9fc618f26e914ac7babaf50e42d",
        M10_COMMIT,
        M10_CLASS,
    ),
    (
        "b087ac55-ba1d-4e4a-8d8f-e6f2dcf3e033",
        "runs/b087ac55-ba1d-4e4a-8d8f-e6f2dcf3e033.json",
        "5e775368d896c2217f2914d010da88ffddd93a2b4d7dca38b0a9440afcd80b55",
        M10_COMMIT,
        M10_CLASS,
    ),
    (
        "0bb06ec4-fa59-427d-91a2-08f89ed4ae66",
        "runs/0bb06ec4-fa59-427d-91a2-08f89ed4ae66.json",
        "8ee1a727f95b4792df0ba0a5f2f1f5b2a9d4cd36aa39d5bc16d333b14c058071",
        M10_COMMIT,
        M10_CLASS,
    ),
    (
        "240c7265-4cb6-4575-af4c-1d93bf4c0058",
        "qualification/m11d/v4-smoke/attempts/147dfab6-0f85-49f6-b59c-5334031620a8/record/"
        "240c7265-4cb6-4575-af4c-1d93bf4c0058.json",
        "c84c5d362cf3faca144085bdcdbad9065442c4f8601fcecfb45cee36d3d012bd",
        SMOKE_COMMIT,
        SMOKE_CLASS,
    ),
)

EVIDENCE_NOTE = (
    "Historical compatibility evidence only, outside make test and separate from production"
    " replay. The six M10 records are historical Gate-v0 compatibility evidence; the M11D"
    " smoke record is V4 structural compatibility evidence only. Neither class is Gate-v1"
    " behavioral evidence. Gate versions 0 and 1 have numerically equal weights, so these"
    " records cannot prove that replay selects the correct Gate version."
)

# Runs inside the historical tree, under `python -I -B`. It prints one JSON object.
CHILD = r"""
import hashlib, json, sys
from pathlib import Path

import importlib.metadata
tree = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(tree))
LIBRARIES = ("pydantic", "pydantic-core", "pyyaml")
from safeops.experiment.schema import validate_record_json
from safeops.features.policy import GATE_WEIGHTS_FILE, STATUS, load_policy
from safeops.gate.shadow import ShadowGateScorer
from safeops.policy import CONFIG_DIR

def inside(f):
    return f is not None and Path(f).resolve().is_relative_to(tree)

policy = load_policy()
scorer = ShadowGateScorer(policy)
weights_path = Path(CONFIG_DIR) / GATE_WEIGHTS_FILE
rows = []
for p in sys.argv[2:]:
    raw = Path(p).read_bytes()
    r = validate_record_json(raw.decode("utf-8"))
    s = scorer.score(r.feature_vector, run_id=r.run_id)
    pv = r.provenance
    g = r.gate
    rows.append({
        "run_id": r.run_id,
        "schema_version": r.schema_version,
        "safeops_commit": pv.safeops_commit,
        "safeops_tree_dirty": pv.safeops_tree_dirty,
        "provenance": {
            "gate_feature_version": pv.gate_feature_version,
            "evidence_requirements_hash": pv.evidence_requirements_hash,
            "conflict_rules_hash": pv.conflict_rules_hash,
            "action_semantics_hash": pv.action_semantics_hash,
        },
        "live_gate": None if g is None else [g.strategy, g.decision, g.score],
        "stored": [r.shadow_gates.safeops.risk_score.hex(),
                   r.shadow_gates.confidence.confidence.hex(),
                   r.shadow_gates.random.draw.hex()],
        "recomputed": [s.safeops.risk_score.hex(), s.confidence.confidence.hex(),
                       s.random.draw.hex()],
        "read_sha256": hashlib.sha256(raw).hexdigest(),
    })
mods = {n: getattr(m, "__file__", None) for n, m in sys.modules.items()
        if n.split(".")[0] == "safeops"}
print(json.dumps({
    "libraries": {n: importlib.metadata.version(n) for n in LIBRARIES},
    "status": STATUS,
    "policy_provenance": policy.provenance(),
    "gate_weights_sha256": hashlib.sha256(weights_path.read_bytes()).hexdigest(),
    "config_inside_tree": Path(CONFIG_DIR).resolve().is_relative_to(tree),
    "safeops_modules": sorted(mods),
    "modules_outside_tree": sorted(n for n, f in mods.items() if not inside(f)),
    "rows": rows,
}, sort_keys=True))
"""


class CheckError(Exception):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(repo: Path, *args: str, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=text, check=False)


def require_full_clone(repo: Path, commits: list[str]) -> str:
    shallow = git(repo, "rev-parse", "--is-shallow-repository")
    if shallow.returncode != 0 or shallow.stdout.strip() != "false":
        raise CheckError(f"{repo} must be a full (non-shallow) clone: {shallow.stdout.strip()!r}")
    for commit in commits:
        if git(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
            raise CheckError(f"pinned commit {commit} is missing from {repo}")
    head = git(repo, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise CheckError("cannot resolve HEAD")
    return head.stdout.strip()


def locked_versions(repo: Path, commit: str) -> dict[str, str]:
    """The versions the commit's own uv.lock pins for LOCKED_LIBRARIES."""
    lock = git(repo, "show", f"{commit}:uv.lock")
    if lock.returncode != 0:
        raise CheckError(f"{commit} has no uv.lock")
    try:
        packages = tomllib.loads(lock.stdout)["package"]
    except (tomllib.TOMLDecodeError, KeyError) as exc:
        raise CheckError(f"{commit}:uv.lock is unreadable: {exc}") from exc
    pinned = {p["name"]: p["version"] for p in packages if p.get("name") in LOCKED_LIBRARIES}
    missing = sorted(set(LOCKED_LIBRARIES) - set(pinned))
    if missing:
        raise CheckError(f"{commit}:uv.lock pins no {', '.join(missing)}")
    return pinned


def decision_bits(scalars: tuple[float, float, float]) -> tuple[bool, ...]:
    """safeops risk_score <= t, confidence >= t, random draw <= p, on the canonical grid."""
    risk, confidence, draw = scalars
    return (
        tuple(risk <= t for t in GRID)
        + tuple(confidence >= t for t in GRID)
        + tuple(draw <= p for p in GRID)
    )


def run_historical(repo: Path, commit: str, paths: list[Path]) -> tuple[dict, str]:
    archive = git(repo, "archive", "--format=tar", commit, text=False)
    if archive.returncode != 0:
        raise CheckError(f"git archive {commit} failed: {archive.stderr[:300]!r}")
    with tempfile.TemporaryDirectory(prefix="m13-historical-") as d:
        root = Path(d).resolve()
        if root.is_relative_to(repo.resolve()):
            raise CheckError("the temporary directory is inside the repository")
        tree = root / "tree"
        tree.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tf:
            tf.extractall(tree, filter="data")
        child = root / "child.py"
        child.write_text(CHILD)
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(child), str(tree), *map(str, paths)],
            cwd=root,
            env={},
            capture_output=True,
            text=True,
            check=False,
        )
    if proc.returncode != 0:
        tail = proc.stderr.strip().splitlines()[-3:]
        raise CheckError(f"historical code at {commit} failed: {' | '.join(tail)}")
    return json.loads(proc.stdout), sha256(archive.stdout)


def check(repo: Path, data_root: Path) -> dict:
    canonical = [float(x) for x in GRID_LITERALS]
    if [x.hex() for x in GRID] != [x.hex() for x in canonical]:
        raise CheckError("the k/20 grid is not the design's literals")
    commits = sorted({p[3] for p in PINNED})
    head = require_full_clone(repo, commits)

    paths = {rid: data_root / rel for rid, rel, *_ in PINNED}
    before = {}
    for rid, rel, pinned, _, _ in PINNED:
        try:
            before[rid] = sha256(paths[rid].read_bytes())
        except OSError as exc:
            raise CheckError(f"record {rel} unreadable: {exc}") from exc
        if before[rid] != pinned:
            raise CheckError(f"record {rel} hashes to {before[rid]}, pinned {pinned}")

    failures: list[str] = []
    commit_results, rows = [], {}
    for commit in commits:
        members = [p for p in PINNED if p[3] == commit]
        out, archive_sha = run_historical(repo, commit, [paths[p[0]] for p in members])
        locked = locked_versions(repo, commit)
        if out["libraries"] != locked:
            failures.append(
                f"the interpreter's libraries {out['libraries']} are not {commit}'s"
                f" uv.lock pins {locked}"
            )
        ok = (
            out["status"] == "pre-v1"
            and out["gate_weights_sha256"] == GATE_V0_WEIGHTS_SHA256
            and out["policy_provenance"]["gate_feature_version"] == 0
            and out["config_inside_tree"] is True
            and out["modules_outside_tree"] == []
        )
        if not ok:
            failures.append(f"historical policy at {commit} is not the pinned Gate v0")
        commit_results.append(
            {
                "commit": commit,
                "archive_sha256": archive_sha,
                "historical_status": out["status"],
                "libraries_installed": out["libraries"],
                "libraries_locked_by_commit": locked,
                "libraries_match_lock": out["libraries"] == locked,
                "gate_weights_sha256": out["gate_weights_sha256"],
                "gate_weights_sha256_matches_pin": out["gate_weights_sha256"]
                == GATE_V0_WEIGHTS_SHA256,
                "policy_provenance": out["policy_provenance"],
                "config_inside_tree": out["config_inside_tree"],
                "safeops_modules_loaded": len(out["safeops_modules"]),
                "modules_outside_tree": out["modules_outside_tree"],
                "records": [p[0] for p in members],
            }
        )
        for row in out["rows"]:
            rows[row["run_id"]] = (row, out["policy_provenance"])

    records = []
    for rid, rel, pinned, commit, label in PINNED:
        row, provenance = rows[rid]
        stored = tuple(float.fromhex(x) for x in row["stored"])
        recomputed = tuple(float.fromhex(x) for x in row["recomputed"])
        names = ("safeops-t", "confidence-t", "random-p")
        scalars = {
            n: {"stored_hex": s, "recomputed_hex": r, "hex_equal": s == r}
            for n, s, r in zip(names, row["stored"], row["recomputed"], strict=True)
        }
        bits_equal = decision_bits(recomputed) == decision_bits(stored)
        result = {
            "run_id": rid,
            "path": rel,
            "evidence_class": label,
            "sha256_pinned": pinned,
            "sha256_before": before[rid],
            "sha256_read_by_historical_validator": row["read_sha256"],
            "schema_version": row["schema_version"],
            "safeops_commit": row["safeops_commit"],
            "safeops_commit_is_pinned": row["safeops_commit"] == commit,
            "safeops_tree_dirty": row["safeops_tree_dirty"],
            "policy_provenance_equals_historical_loader": row["provenance"] == provenance,
            "live_gate": row["live_gate"],
            "scalars": scalars,
            "decision_bits_checked": len(GRID) * 3,
            "decision_bits_equal": bits_equal,
        }
        problems = [
            k
            for k, good in (
                ("read bytes differ from the pinned bytes", row["read_sha256"] == pinned),
                ("recorded commit is not the pinned commit", row["safeops_commit"] == commit),
                ("policy provenance", result["policy_provenance_equals_historical_loader"]),
                ("scalar hex", all(s["hex_equal"] for s in scalars.values())),
                ("decision bits", bits_equal),
                ("live gate", row["live_gate"] == ["always-act", "execute", None]),
            )
            if not good
        ]
        failures.extend(f"{rid}: {p}" for p in problems)
        result["pass"] = not problems
        records.append(result)

    after = {rid: sha256(paths[rid].read_bytes()) for rid in paths}
    for r in records:
        r["sha256_after"] = after[r["run_id"]]
        r["bytes_identical_after"] = after[r["run_id"]] == before[r["run_id"]]
        if not r["bytes_identical_after"]:
            failures.append(f"{r['run_id']}: record bytes changed during the check")
            r["pass"] = False

    return {
        "check": "m13-historical-replay-compatibility",
        "decision": "0045 §5.3",
        "evidence_note": EVIDENCE_NOTE,
        "checkout_head": head,
        "grid": {"definition": "k/20, k=0..20", "points": list(GRID)},
        "gate_v0_weights_sha256_pinned": GATE_V0_WEIGHTS_SHA256,
        "commits": commit_results,
        "records": records,
        "failures": failures,
        "result": "PASS" if not failures else "FAIL",
    }


def summary(report: dict) -> str:
    lines = [f"M13 historical compatibility check: {report['result']}", report["evidence_note"]]
    for c in report["commits"]:
        lines.append(
            f"  commit {c['commit']}: status {c['historical_status']}, Gate version"
            f" {c['policy_provenance']['gate_feature_version']}, weights sha256"
            f" {c['gate_weights_sha256']} (pin match {c['gate_weights_sha256_matches_pin']}),"
            f" {c['safeops_modules_loaded']} safeops modules, all inside the extracted tree:"
            f" {not c['modules_outside_tree']}; libraries match its uv.lock:"
            f" {c['libraries_match_lock']}"
        )
    for r in report["records"]:
        hexes = sum(s["hex_equal"] for s in r["scalars"].values())
        lines.append(
            f"  {'PASS' if r['pass'] else 'FAIL'} {r['run_id']} [{r['evidence_class']}]:"
            f" {hexes}/3 scalars float.hex-identical, 63 bits equal {r['decision_bits_equal']},"
            f" bytes identical after {r['bytes_identical_after']}"
        )
    lines.extend(f"  failure: {f}" for f in report["failures"])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO, help="a full clone")
    parser.add_argument(
        "--data-root", type=Path, default=None, help="directory holding runs/ (default REPO/data)"
    )
    parser.add_argument("--out", type=Path, default=None, help="new file for the JSON report")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    data_root = (args.data_root or repo / "data").resolve()
    if args.out is not None and os.path.lexists(args.out):
        print(f"FAIL --out {args.out} already exists; never overwritten")
        return 2
    try:
        report = check(repo, data_root)
    except CheckError as exc:
        print(f"FAIL {exc}")
        return 2
    text = json.dumps(report, sort_keys=True, indent=2) + "\n"
    print(summary(report))
    if args.out is None:
        print(text, end="")
    else:
        with open(args.out, "x") as f:
            f.write(text)
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
