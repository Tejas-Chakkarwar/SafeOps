# 0046 — M13C: independent offline replay closure review

**Status:** M13C independent review ACCEPTED (2026-12-08). Candidate, uncommitted, pending owner closure approval. Descriptive closure evidence, not a new replay methodology decision: decision 0045 stays authoritative for every Milestone 13 semantic. M13 is not owner-closed until this candidate is approved and committed.

**Verdict:** **ACCEPTED.** The complete M13 implementation range `87adde1..0a9158c` satisfies decision 0045. The Milestone 13 done-when, "Offline replay reproduces every Phase A **shadow decision** bit for bit; `always-escalate` lands at (0, 0)" (design §14, verbatim), is independently reproduced at `0a9158c` on fabricated Gate-v1 acceptance evidence.

## 1. Review surface

| Role | SHA | Parent | Exact-SHA CI |
|---|---|---|---|
| M13A owner decision (decision 0045) | `87adde1a2f905189092a47f97909df9560faeda5` | `4f9c97a` | 48014640660 green |
| M13B initial implementation | `b783a030945e7545aa60e5fa120529ecc3b89eea` | `87adde1` | 48129834237 green |
| M13B first adversarial hardening | `75020721ccf1f4fbc7fbea8c53f072e239606d35` | `b783a03` | 48136542946 green |
| M13B structural-integrity repair | `2e1ad3426ee72a9078ed07264b5c86651d042cc1` | `7502072` | 48145523081 green |
| **M13B filesystem-identity repair (reviewed surface)** | `0a9158cf86077e3ad8af0ba2b8c9e7742ed70e45` | `2e1ad34` | 48185380745 green |

- Review range: the entire implementation range `87adde1..0a9158c`, not only the last repair.
- Every exact-SHA CI run above was re-read with `gh run view`: each reports `success` on its exact head SHA.
- Every commit in the range is authored by Tejas-Chakkarwar, with no `Co-Authored-By` trailer.
- At the start `main == origin/main == 0a9158c`, the tree was clean and nothing was staged. Decision 0045 is byte-identical between `87adde1` and `0a9158c` (blob `096d8055…`), as is the design (blob `63dfe5ea…`). Decision number 0046 was unused. No M14 work exists.
- Open GitHub issues at the start: none. No issue was created, edited, commented on or closed.

## 2. The first M13C review was BLOCKED

- The first independent M13C review ran on `2e1ad34` (2026-12-08) and was **BLOCKED**.
- The blocker was a case-variant filesystem-identity bypass in replay's output protection. `check_output` compared path spelling, not directory identity. On a case-insensitive filesystem a differently cased spelling of the repository's `data/runs` (for example `<repo>/Data/Runs/x.json`) or of the supplied `--runs` directory wrote a replay artifact into that very directory, against decision 0045 §4.6 F3.
- That review wrote no closure documentation, and no M14 work started.
- The defect was repaired in `0a9158c`, which changed only `safeops/experiment/replay.py`, `tests/test_m13b_replay.py`, `scripts/mutants.toml` and `CLAUDE.md`.
- This closure review was then rerun from scratch on `0a9158c` as a new, independent session. The first review's verdict was not used as evidence.

## 3. Review method

This M13C:
- did not trust the M13B reports, the first M13C report, commit messages, CLAUDE.md summaries or retained logs as proof. Each was a claim to verify; requirements were derived from the frozen design (§7.2–§7.4, §10.2–§10.8, §11.8, §14, §15, §10.4 read directly), decision 0045 and the committed code;
- reviewed the full range from four directions: the new code line by line, the removed stub and replaced CLI behaviour, the callers into replay (only `safeops/cli.py`) and its callees;
- reran the fresh-clone checks in a new clone at exact `0a9158c` with no `.safeops/`, no `data/` and provider and cluster variables unset;
- derived the affected mutation set independently and ran it with `make mutate` on this Mac and on a throwaway case-sensitive APFS disk image;
- reran the historical compatibility script with its own before/after record hashes;
- redid structural-integrity routes A–F with its own harness, and confirmed that harness detects the `_PROOF` defect at `7502072`;
- audited recovery semantics against design §10.4 with an independent hand-computed corpus;
- resolved the record-generation nondeterminism to exact fields and source lines;
- rechecked the filesystem case-identity guard on real case-insensitive and case-sensitive filesystems, including old-code sensitivity at `2e1ad34`;
- read CI run 48185380745 and its logs directly.

Throwaway harnesses lived outside the repository. Fabricated records were written through the real runner, writer and `ReadPathCheck`, with the repository's offline test doubles, under the offline provider and cluster guards (0 refusals).

## 4. Protected surface

- **Gate v1.** `safeops/features/`, `safeops/gate/`, `safeops/policy.py`, `safeops/domain.py` and `config/gate_weights.yaml`, `config/evidence_requirements.yaml`, `config/conflict_rules.yaml`, `config/action_semantics.yaml` have an empty diff from `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa` to `0a9158c`.
- **Against `87adde1`.** Empty diff for those paths and for `config/` (pricing included), `faults/`, `safeops/analysis/pricing_config.py`, `safeops/experiment/schema.py`, `records.py`, `runner.py`, `safeops/agent/`, `safeops/tools/`, the topology, the design, `docs/decisions/` (0045 included), `manifests/`, `testbed/`, `kind/`, `uv.lock`, `pyproject.toml`, `Makefile` and `.github/`.
- **Changed paths in `87adde1..0a9158c`** (9 files, +3821/−15):
  - production: `safeops/experiment/replay.py` (stub replaced), `safeops/cli.py` (the `replay` command);
  - tests: `tests/test_m13b_replay.py` (new), `tests/test_cli.py` (the replay stub row removed), `tests/test_m11b4b_invalidation.py` (replay added to the never-exercised CLI check);
  - scripts: `scripts/check_m13_historical_replay.py` (new), `scripts/mutants.toml` (M13B-1…61 added, none changed or removed);
  - docs: `README.md`, `CLAUDE.md`.
- `safeops/cli.py` and `tests/test_cli.py` are unchanged since `b783a03`: the later repairs did not touch the replay command.

## 5. Decision-0045 compliance

Every requirement ended PASS or NOT APPLICABLE; none is a blocker.

| 0045 | Result |
|---|---|
| §1 boundary: nothing Gate v1 depends on changed; offline only | PASS |
| §2 frozen semantics, implemented as written | PASS |
| §4.1 population: explicit file, never a scan; exact-byte SHA; strict JSON (duplicate keys, NaN, non-UTF-8, extra keys, non-string types, lowercase 64-hex); plain-name run ids kept inside `--runs`; listed = stored = file name; one read, the same bytes hashed and validated; non-regular files refused without blocking; missing, mismatched, invalid, duplicate run id and duplicate unit all refused | PASS |
| §4.1 homogeneity: one non-null value of each of the seven fields; dirty tree refused; Gate version equal to the loaded Gate v1; no historical fallback | PASS |
| §4.1 cohort: G is stored `in_cohort_g`, sorted by run id, built once; `N = 0` refused; outside-G records never scored | PASS |
| §4.2 integrity: every record with `shadow_gates`, in G or not; production `risk_score`, `confidence`, `random_draw`; `float.hex` identity, ±1 ulp on each scalar refused, `-0.0` refused; 63 bits; live gate `always-act` / `execute` / `null`; any mismatch aborts with no output | PASS |
| §4.3 grid: `k / 20`; all 21 points `float.hex`-equal to typed literals `"0.00"…"1.00"`; the 0.85 tie executes under `confidence-t`; no `0.05` literal, float accumulation or `Fraction` in the module | PASS |
| §4.4 evidence classes kept apart | PASS |
| §4.5 escalation cost through `load_pricing()`, pricing SHA-256 carried, human-intervention units, never a decision input; integrity mandatory and first | PASS |
| §4.6 F1–F6: Gate-v1-only; stored vector; deterministic sorted JSON, no overwrite, never under `--runs` or any `data/runs` spelling; required fields, counts and rates over `N`; `conditional_harm_rate` null at zero executed; strategy order and ascending thresholds | PASS |
| §5.1–§5.4 implementation, tests, mutants, historical script, invalidation | PASS |
| §6 M14 handoff, §7 M15 gates, §8 Revision 6 | NOT APPLICABLE: later milestones; carried forward unchanged (§17) |
| §9 standing rules | PASS |

Non-blocking observations are kept separate in §16.

## 6. M13 done-when, independently reproduced

On two fabricated Gate-v1 V4 corpora written through the real writer: M13C's own (5 records, one outside G with shadow gates; independent run ids, confidences and recovery times) and the M13B acceptance corpus regenerated (8 records).
- **Bit for bit.** For every record with shadow gates, all three scalars were recomputed through the production scorer functions and compared by `float.hex` with the scalars parsed directly from the record bytes. 63 decisions were derived from the recomputed scalars and, separately, from the stored scalars on a grid parsed from typed literals, and were equal. 12 records checked, 36 scalar comparisons, 756 bit comparisons, 0 mismatches. Each artifact's integrity block (5 / 15 / 315 and 7 / 21 / 441) equals the independent count.
- **`always-escalate`.** Over the same fixed G (N = 4 and N = 6): executed 0, escalated N, `autonomous_resolution_rate` 0, `harm_incidence` 0, `automation_rate` 0, `conditional_harm_rate` null. The resolution/harm point is exactly (0, 0).
- `always-act` reproduced the observed Phase-A outcomes over N.

## 7. Evidence classes

- **Gate-v1 acceptance evidence:** fabricated V4 Gate-v1 records only, in `make test` and in this review's harness.
- **Historical Gate-v0 compatibility evidence:** the six M10 V3 records. Not Gate-v1 evidence.
- **V4 structural compatibility evidence:** the M11D smoke record. Never Gate-v1 evidence, never in a replay population.

Gate versions 0 and 1 have equal weights, so the historical records cannot show that replay selects the right Gate version.

## 8. Structural integrity

- **History.** At `7502072` a module-level `_PROOF` made `Integrity` directly constructible. The `2e1ad34` repair removed it: `replay` runs `check_integrity` itself, and scoring and artifact construction are private helpers only `replay` calls.
- **Threat model.** Accidental or convenient misuse through the normal public module API. No claim is made against hostile code in the same Python process.
- **A (credential route).** No `Integrity`, `_PROOF`, `_status` or bare `object()` sentinel exists in the module. `replay` rejects every extra argument (`integrity`, `verified`, `scalars`, `proof`, `skip_integrity`, `force`, `bits`) with `TypeError`.
- **B (look-alike).** A look-alike of a passed result cannot be passed to the official path, which takes paths only and re-runs the check.
- **C (`object.__new__`).** Forged `Result`, `Population`, `Scalars` and `Entry` objects are accepted by no artifact-producing public path.
- **D (copy and replace).** Copies of a real verified mapping (shallow, deep) and `dataclasses.replace`d or copied `Result`s cannot stand in for the check; each replay re-checks.
- **E (order).** Observed with pass-through spies only: success calls `check_integrity`, `_score`, `_build_artifact`, `_render`, `_install` in that order. A late integrity failure (the last-listed, outside-G record one ulp off) calls only `check_integrity`; nothing is scored, built or written, and no temporary file remains.
- **F (public callables).** The public callables are `Entry`, `Population`, `ReplayError`, `Result`, `Scalars`, `build_cohort`, `check_homogeneity`, `check_integrity`, `check_output`, `executes`, `load_population`, `parse_population`, `record_path`, `replay` and `summary`. Only `replay` writes, and it takes paths only. `check_integrity` returns a read-only mapping that no public callable consumes. `summary` on a fabricated `Result` is classified as a text formatter only: it performs no file or `os` write call, persists nothing, and cannot affect evaluation or Phase A.
- **Sensitivity.** At `7502072` the same probe built `Integrity(…, _PROOF)` from unchecked stored scalars and wrote an artifact reading `"status": "passed"` for a population the official path refuses. The A–F harness fails there. At `0a9158c` no such route exists.

## 9. Filesystem case-identity guard

- **Mechanism (`0a9158c`).** `check_output` decides containment by path text **or** filesystem identity, `(st_dev, st_ino)`, of the output's directory and every ancestor, for `--runs`, the repository `data/runs` and any `data/runs` (case-folded names only nominate a candidate; identity decides). Never by case-folded text.
- **Probes.** Real probes (never inferred from the OS): this Mac's scratch filesystem and the review clones **alias** changed-case spellings. The throwaway case-sensitive APFS image keeps `data/runs` and `Data/Runs` as distinct inodes.
- **Case-insensitive Mac, through the real `safeops replay` CLI.** Refused, exit 9, nothing written, `data/runs` and `--runs` contents unchanged:
  - `<repo>/Data/Runs/new.json`, `<repo>/DATA/RUNS/new.json` and `<repo>/data/runs/new.json`;
  - `<repo>/Data/Runs/Nested/Deeper/new.json` and `<repo>/dAtA/rUnS/nested/deeper/new.json`;
  - `--out` under `RUNS/` or `Runs/SUB/Dir/` with canonical `--runs`, and the reverse (case-variant `--runs` `RUNS` or `C/Runs`, canonical output beneath it, nested included);
  - a generic checkout's `Data/Runs/new.json` and `DATA/RUNS/a/new.json` aliasing its `data/runs`.

  Legal outputs (`checkout/Data/new.json`, an unrelated directory) were written.
- **Case-sensitive APFS control.** Distinct `Data/Runs` (and `Data/Runs/Nested`) beside the repository `data/runs`, distinct `RUNS` beside `--runs runs`, and a distinct `checkout/Data/Runs` (and `x/` below it) were **not** merged: each legal output was written and `data/runs` stayed empty. The true `data/runs`, generic `data/runs` and `--runs` were still refused.
- **Errors fail closed.** Absence (`ENOENT`, `ENOTDIR`) is `None` as intended. `EACCES` on an ancestor of `--runs` or `--out`, `ENAMETOOLONG` and a simulated `EIO` raise `ReplayError` ("cannot establish the filesystem identity"). The guard never concludes "outside" when identity cannot be established. A symlink loop raises `RuntimeError` from `Path.resolve()` before anything is written (§16 item 2).
- **Old-code sensitivity.** At `2e1ad34`, the six real case-variant tests and the seven simulated-aliasing and unknown-identity tests of `0a9158c` fail. The three simulated distinct-spelling tests pass, as expected of a text-only guard. The blocker reproduced: `2e1ad34` wrote into `data/runs/` via `Data/Runs` and into `--runs` via `RUNS`. At `0a9158c` all 16 pass. Symlink behaviour was not counted, since `resolve()` already handled symlinks before the repair.
- **CI run 48185380745, from its logs.** Ubuntu 24.04, `make test`: **6266 passed, 110 skipped**. The CI temporary filesystem kept changed-case spellings distinct. The logs show the six real case-variant tests skipped (`tests/test_m13b_replay.py:1681`, `:1695`, `:1706` ×3, `:1730`, "this temporary filesystem keeps changed-case spellings distinct"). The distinct-directory test (`:1745`) and every simulated identity test and the unknown-identity test are absent from the skip list, so they ran and passed (0 failures). The logs list skips by line, not passes by name. **CI did not reproduce the case-insensitive alias.**
- **This Mac, fresh clone:** 6271 passed, 105 skipped. That is the six real alias tests run and the distinct-directory test skipped: exactly the CI difference (+6 / −1).
- **Cleanup.** The disk image was created, mounted, probed, used for §10 and this section, detached and deleted. Cleanup succeeded: no mount and no image file remain.

## 10. Mutation, and the mutation-portability judgment

- **Derivation rule** (decision 0043, as used by 0044): every mutant whose target is a changed file or whose kills name a changed test file. No changed test file is imported by another test.
- **Affected set:** 71 of the 991 in the table (930 at `87adde1`):
  - `M13B-1` … `M13B-61`;
  - `M11B4B-65` … `M11B4B-72`, killed by the changed invalidation test;
  - `M8A2-X1` and `M11B4C-108`, which target `safeops/cli.py`.

  The 61 M13B mutants are exactly those added in the range; none was changed or removed.
- `mutate.py --check`: 991 targets each match exactly once; historical recovery recorded 67, ported 67.
- **Case-insensitive Mac, `make mutate ONLY=<71>` on a clean clone:** **71 killed, 0 survived, 0 harness errors**, tree restored. The integrity mutants are killed by the integrity tests. The identity mutants `M13B-54`…`-61` are killed, with `-54`, `-55`, `-56`, `-57` and `-60` by real case-variant tests.
- **Case-sensitive APFS image, `make mutate ONLY=<71>` (`TMPDIR` inside the image):** **66 killed, 0 survived, 5 harness errors**: `M13B-54`, `-55`, `-56`, `-57`, `-60`. The harness reports "named test … was skipped" and `FAIL mutation checks`, and the tree was restored. Each of the five declares real-alias kill nodes (fixture `aliased`) that skip where spellings are distinct. `mutate.py`'s committed rule is that a skipped named node is a harness error.
- **Run and skipped on the image:**
  - skipped: the six real-alias tests;
  - ran and passed: the distinct-directory test, the six simulated-aliasing tests, the three simulated distinct-spelling tests and the unknown-identity test.

  On the Mac the reverse holds for the real-alias and distinct-directory tests.
- **Portable-only diagnostic.** The harness's own `run`/`classify` was used, with those five mutants' kills restricted to their portable nodes. It is diagnostic only, not a substitute for `make mutate`. All five were **killed** on both filesystems (5/5, 0 errors each), by the simulated case-insensitive identity tests. `M13B-58`, `-59` and `-61` declare only portable kills. `M13B-61`'s single kill skips only under `euid 0`.
- **What policy says.**
  - No frozen decision requires `make mutate` to pass on a case-sensitive host.
  - CI (decision 0019) runs `make test`, lint and policy, not mutation.
  - Every earlier closure measured mutation on a clean copy on the project platform (macOS).
  - Before M13 no mutant had a host-conditional kill node, so there is no precedent either way.
- **Classification: NON-BLOCKING OBSERVATION.**
  - The harness fails closed: a skipped node is never counted as a kill.
  - On the project platform the whole affected set is killed with 0 harness errors.
  - Every host-conditional mutant is killed by a portable node on both filesystem classes.
  - The production behaviour is tested on both classes by `make test`.

  A host-dependent harness error remains on case-sensitive hosts (5 mutants). Making `make mutate` host-portable (for example, real-filesystem nodes as extra coverage rather than declared kills) is mutation-table bookkeeping for a later, separately reviewed change. It is not required to close M13.

## 11. Recovery semantics (design §10.4)

- **Rule (§10.4, read directly).** A replayed execute is scored with Phase A's observed `effective`, `harmful` and `time_to_recovery`. A replayed escalate is scored `effective = False`, `harmful = False`, with time censored and a fixed escalation cost. Escalated recovery is excluded from recovery statistics, never imputed.
- **The record's meaning of null.** The V4 validator requires `effective` exactly when `time_to_recovery_s` is set (0024 §6). A null recovery is therefore an executed run that did not recover within the budget. It is not missing data, and replay counts it as `executed_without_recovery_time`, never as zero.
- **Hand-computed corpus.** G sorted is R4, R2, R1, R3:
  - R1: confidence 0.9, recovered at 32.5 s, safe;
  - R2: confidence 0.6, recovered at 65.0 s, safe;
  - R3: confidence 0.3, never recovered;
  - R4: confidence 0.8, recovered at 65.0 s, harmful.

  An outside-G record whose outcome says effective was never scored.

  | Point | Executed | Escalated | Recovery multiset | Executed without recovery | Unnecessary escalations |
  |---|---|---|---|---|---|
  | `always-act` | 4 | 0 | [32.5, 65, 65] | 1 | 0 |
  | `always-escalate` | 0 | 4 | [] | 0 | 2 |
  | `confidence-t` k=10 | R1, R2, R4 | R3 | [32.5, 65, 65] | 0 | 0 |
  | `confidence-t` k=14 | R1, R4 | R2, R3 | [32.5, 65] | 0 | 1 |
  | `confidence-t` k=17 | R1 | R2, R3, R4 | [32.5] | 0 | 1 |
  | `confidence-t` k=20 | none | all | [] | 0 | 2 |

  Every count, rate, conditional harm and escalation cost matched the artifact.
- **Recovery is not an input.** A variant corpus with every recovery time changed to 97.5 s produced identical decisions, counts, rates, cohort and integrity; only the recovery lists changed.
- **M15.** The artifact carries each point's recovery multiset, the executed-without-recovery count and the censoring statement. With the ordered G and the records, that is enough for M15 to report recovery correctly.

## 12. Record-generation nondeterminism

The same fabricated corpus was generated twice through the real writer path. Every record differs in bytes, and the JSON-pointer diff is exactly `/started_at` and `/finalized_at`, nothing else:
- `/started_at`: the runner's wall clock, `datetime.now(UTC)` (`safeops/experiment/runner.py:174`, recorded at `:197`);
- `/finalized_at`: the writer's clock, `datetime.now(UTC)` (`safeops/experiment/records.py:400`, read at `:476`).

The feature vector, shadow scalars, gate decision, deterministic random draw, proposal, execution, outcome and `in_cohort_g` are identical. Replay reads neither timestamp. Replay determinism is defined over fixed record bytes (0045 §5.1). These are legitimate generation-time fields.

## 13. Determinism

- **The same bytes,** written to two different legal output paths, gave byte-identical artifacts. They contain no wall-clock time, temporary path or random id.
- **Reordered population.** The same records in reversed population-file order changed only the population SHA-256. The cohort, N, integrity block, provenance, grid, pricing and every strategy row, count, rate and recovery list were identical, and the artifacts differ only in that hash.

## 14. Historical compatibility (`scripts/check_m13_historical_replay.py`, real full-history checkout)

- **The script** requires a non-shallow clone. It pins seven record SHA-256s and the Gate-v0 weights SHA-256, and extracts each commit with `git archive` outside the repository. It runs `python -I -B` with an empty environment and asserts every imported `safeops` module (26 at `720c83e`, 28 at `b05af07`) resolves inside the extracted tree. It calls that commit's own `validate_record_json`, `load_policy()` (status `pre-v1` enforced) and `ShadowGateScorer`, hand-copying nothing. It checks pydantic, pydantic-core and PyYAML against that commit's `uv.lock`, and labels the two evidence classes separately.
- **Result:** PASS, exit 0.
  - All seven records pass, 3/3 scalars `float.hex`-identical, 63/63 bits equal.
  - Policy provenance equals the historical loader's; the live gate is `always-act` / `execute` / `null`.
  - Gate-v0 weights `d4fd3f8bd22dd45415ee4ac56a4c47fa625cb35828be57afee3a8826920cb5d1` at both commits.
  - Libraries pydantic 2.14.3, pydantic-core 2.50.4 and PyYAML 6.0.3 equal both commits' locks.
  - Archive SHA-256s: `b05af07` `b2216687…a153a22` and `720c83e` `bc575e38…f32b7`, equal to 0045 Appendix A.
- **Byte preservation,** hashed by this review before and after the run, byte-identical, with unchanged size and mtime:

  | Record | Class | SHA-256 |
  |---|---|---|
  | `8edc1cbf-7e05-4458-a800-66904c0df762` | M10, Gate v0 | `5b8cdd433631b29a86ce9aa3cdecda044ca338be361a24eff80a8567b2a3ad1f` |
  | `4cda776c-1ba0-44c8-a22e-7bd8ca6aa238` | M10, Gate v0 | `101010c0cb350a85f90c36ff8c629a35c77168de06eb39e6b9f34fbc47d38d86` |
  | `4ef16f2d-5f05-4e36-9883-249417ec6b7a` | M10, Gate v0 | `7b8564bd942b76eac6b27654acacfc5611002a376d6934c309b9e450c3a7a207` |
  | `bc8b6e19-8e61-4893-baa0-3bf142adfc59` | M10, Gate v0 | `0c7919d4bffdf747ec42aa4c41f315fbae50f9fc618f26e914ac7babaf50e42d` |
  | `b087ac55-ba1d-4e4a-8d8f-e6f2dcf3e033` | M10, Gate v0 | `5e775368d896c2217f2914d010da88ffddd93a2b4d7dca38b0a9440afcd80b55` |
  | `0bb06ec4-fa59-427d-91a2-08f89ed4ae66` | M10, Gate v0 | `8ee1a727f95b4792df0ba0a5f2f1f5b2a9d4cd36aa39d5bc16d333b14c058071` |
  | `240c7265-4cb6-4575-af4c-1d93bf4c0058` | M11D smoke, V4 structural | `c84c5d362cf3faca144085bdcdbad9065442c4f8601fcecfb45cee36d3d012bd` |

## 15. Fresh clone, invalidation and information wall

- **Fresh clone at `0a9158c`:**
  - `uv lock --check` ok;
  - `make test` 6271 passed, 105 skipped, 0 failed. All skips are live-cluster or live-provider gates, except one filesystem-sensitive skip (the distinct-directory test, §9);
  - `make lint` clean (269 files);
  - `git diff --check 87adde1 0a9158c` clean;
  - `check_repo_policy.py` ok from both `87adde1` and `2e1ad34`;
  - `mutate.py --check` ok.
- **Invalidation.** The frozen classifier, run on `87adde1..0a9158c` with the actual old and new file contents (9 files): `affected().families = []` for C1–C4. Every path is documentation, Phase-B replay, repository tooling, offline tests, or the CLI `replay` component (component default).
- **Information wall.** Only `safeops/cli.py` imports `safeops.experiment.replay`. Replay imports the validator, records (`REPO_ROOT`), the pricing loader, the policy loader and the shadow functions. It imports no fault, cluster, executor, runner, environment, provider or tool module, and no subprocess or network code. Replay reads stored Phase-A outcomes only after the proposal, vector and action were frozen and observed, and feeds nothing to the agent, extractor, live gate, runner or Phase A.

## 16. Prior adversarial findings, rechecked

| # | Finding | Verdict at `0a9158c` |
|---|---|---|
| 1 | Structural mandatory integrity execution | Closed (§8 A–F, E order) |
| 2 | README evidence-class accuracy | Accurate before this candidate; updated for closure |
| 3 | CLAUDE status accuracy | At `0a9158c` it calls the committed case-guard repair "uncommitted, pending owner review", which is stale. Corrected in this candidate; non-blocking |
| 4 | Output file mode | 0644 under umask 077 |
| 5 | Directory durability | File `fsync`, then directory `fsync`. A directory-sync failure removes the new artifact. Crash consistency is no stronger than these two syncs |
| 6 | Historical dependency pinning | Closed (§14) |
| 7 | FIFO and non-regular input | Population and record FIFOs refused without blocking |
| 8 | Deeply nested JSON | Population and record nesting refused as one `ReplayError` |
| 9 | Installed-package and generic `data/runs` protection | Closed (§9) |
| 10 | Recovery-time representation | Closed (§11) |
| 11 | Normal-API integrity bypass | Closed (§8) |
| 12 | Case-variant filesystem identity (first M13C blocker) | Closed. `Data/Runs`, `DATA/RUNS`, case-variant `--runs` (both directions) and nested paths are refused on a case-insensitive filesystem. Distinct directories are kept apart on case-sensitive APFS. Unknown identity fails closed. The defect reproduces at `2e1ad34`. CI ran the portable and distinct-directory tests and skipped the real alias tests (§9) |

Further output checks passed:
- a pre-existing `--out`, and a dangling symlink `--out`, were refused and left unchanged;
- an output appearing during install was refused with no overwrite and no temporary file;
- an output in a missing directory was refused;
- every failure left no new artifact.

**Non-blocking observations:**
1. The case-sensitive `make mutate` harness errors (§10).
2. A symlink loop in `--out` or `--runs` raises an uncaught `RuntimeError` from `Path.resolve()` (traceback, exit 1). Nothing is written. Present since `b783a03`; fail-closed; cosmetic.
3. `_install`'s `finally: os.unlink(tmp)` could in theory raise a bare `OSError` after a successful link.
4. The stale CLAUDE.md line of finding 3.
5. Replay does not compare the population's three policy hashes with the loaded configuration. Decision 0045 requires only Gate-version equality (§4.1 item 9) and leaves provenance to the M15 gates (§7). Not a deviation.
6. The artifact gives per-point recovery multisets rather than per-run recovery. M15 can rederive per-run values (§11).

## 17. Scope and carry-forward

- **Scope.** This review made no provider call (provider variables unset; guard refusals 0) and no Kubernetes or kind contact. It ran no qualification, no smoke, no M14 and no M15 work. It modified no run record and no retained evidence, and no production code, test, mutant or configuration.
- **M14 boundary.** **BEFORE ANY M14 MEASUREMENT UNIT: one separate successful qualification runs on the exact frozen M14 surface, whose Gate-v1 code must be unchanged from `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`.** That qualification:
  - is not a campaign unit;
  - is not one of `k = 5`;
  - is excluded from the campaign population.
- **Unchanged from decision 0045 §6–§8:**
  - the campaign checkout stays pinned to the qualified campaign SHA;
  - final campaign records use `is_pilot_run = false`, through a path M14 provides;
  - M14 owns retry and replacement methodology;
  - M14 creates the final pinned replay population, one canonical record per experimental unit;
  - the M15 consumption gates stay frozen by 0045, and no M15 analysis may consume real campaign replay results until the complete real Phase-A population passes the same integrity check;
  - Revision 6 records 0045's carry-forwards.
- None of this ran in M13C.

## Appendix: retained review artifacts (outside the repository, not committed)

Directory `~/SafeOps-backups/m13c-closure-review-0a9158c/`. `00-inventory.tsv` there lists every retained file with its size, SHA-256 and purpose.

## Post-closure note, 2026-12-08

The reviewed M13C closure candidate above was committed unchanged as `3fbd102deb6918f90b17bad06fb96d028b7a8c39` (parent `0a9158cf86077e3ad8af0ba2b8c9e7742ed70e45`), and its exact-SHA CI run 48190901423 passed. Milestone 13 is therefore owner-closed. The "Candidate, uncommitted, pending owner closure approval" wording above is intentionally unchanged: it is historical, as written before the owner-closure commit.

| Role | SHA |
|---|---|
| M13 owner-closure commit | `3fbd102deb6918f90b17bad06fb96d028b7a8c39` |
| Final M13 replay implementation | `0a9158cf86077e3ad8af0ba2b8c9e7742ed70e45` |
| Surface reviewed by the first M13C, which BLOCKED | `2e1ad3426ee72a9078ed07264b5c86651d042cc1` |

BEFORE ANY M14 MEASUREMENT UNIT: one separate successful qualification runs on the exact frozen M14 surface, whose Gate-v1 code must be unchanged from `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa`.

That qualification has not run. It is not a campaign unit, is not one of `k = 5`, and is excluded from the campaign population. The campaign checkout stays pinned to the qualified campaign SHA; final campaign records use `is_pilot_run = false`; M14 owns retry and replacement methodology; M14 produces the final pinned replay population; and the M15 consumption gates stay those frozen by decision 0045.
