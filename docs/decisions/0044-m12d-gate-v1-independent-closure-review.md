# 0044 — M12D: independent Gate-v1 closure review

**Status:** DESCRIPTIVE CLOSURE EVIDENCE. **Not a new Gate-v1 methodology decision.** M12D closure candidate, uncommitted, for owner review (2026-12-07).

**Verdict:** **ACCEPTED.** The final Gate-v1 implementation `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa` was independently re-reviewed and conforms to decision 0043. The Milestone 12 done-when, "Feature vector computed and frozen for every valid proposal" (design §14), is independently re-proved at `90c6e9d`.

**How the review ran:**
- **Two passes.** Pass 1 reviewed the first M12C candidate `0090e00` from `626d930` and was **BLOCKED** on one implementation defect, Observation D (§3). The owner authorized a narrow repair, committed as `90c6e9d`. Pass 2 re-reviewed that exact commit, re-ran every check whose inputs include the changed file, and carried forward every first-pass gate the repair could not change.
- **Independence.** Every material claim was re-derived from the frozen decisions, the production code and configuration at the reviewed commit, and the stored evidence, before the M12C proof artifacts were consulted. Those artifacts were then used only for comparison (§12).
- **Isolation.** Production code ran from fresh disposable clones of the reviewed commits. The seven historical records were read read-only from the real checkout and hashed before and after.

## 1. Commit chain

| Role | SHA | Parent | Exact-SHA CI |
|---|---|---|---|
| M12A audits (decision 0042) | `ec9fff0e224cf6fb38e99dca8319b91fdb2a4c91` | `218b767` | 47956055177 green |
| M12B owner decision (decision 0043) | `a66e54459e99796c4e8c7a2b24516d6282370d11` | `ec9fff0` | 47961347640 green |
| First M12C candidate, rejected by M12D pass 1 | `0090e00f56195c9261d1ab2aa68c06a39dd276a5` | `a66e544` | 47965809917 green |
| Docs follow-up recording `0090e00` (pass-1 starting surface) | `626d93005edd27720fa7ead2dfeee61e5427405c` | `0090e00` | 47967396916 green |
| **Final Gate-v1 implementation (Observation D repair)** | `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa` | `626d930` | 47999642149 green |

- Direct ancestry was verified.
- Every commit is authored by Tejas-Chakkarwar, with no `Co-Authored-By` trailer.
- No open GitHub issue existed at either pass. None was mutated.

**Decision 0043 is append-only.**
- The owner body is 25,592 bytes, SHA-256 `179f629138c19648055117bfb5dafbd0a5dbd77bcef740a6baf97782add66ca8`.
- It is an exact prefix of 0043 at `0090e00`, which adds the M12C implementation amendment.
- That is an exact prefix of 0043 at `626d930`, which adds the commit note.
- That is an exact prefix of 0043 at `90c6e9d`, which adds the repair amendment.

**Process-ordering facts, recorded as they happened:**
1. `0090e00` was committed and pushed before its independent review. M12D pass 1 then reviewed those exact pushed bytes and rejected them on Observation D. No measurement was ever taken on that surface.
2. The `90c6e9d` repair was owner-authorized. Its versioning rationale and its pre-commit candidate checks (fresh-clone `make test`, policy, mutants, invalidation) were reviewed by the owner before the commit. M12D pass 2 then independently re-reviewed the exact committed repair.

Neither ordering fact is a scientific blocker. The accepted implementation is the exact reviewed commit, and nothing was measured on an unreviewed Gate-v1 surface.

## 2. The frozen M12B contract (from the 25,592-byte owner body)

| Item | Frozen requirement |
|---|---|
| Weights | eight × `"0.125"` |
| Version | `gate_feature_version: 1` |
| Status | `status: v1` in all three feature-side files |
| Features | all eight kept |
| Rollback support | `target_revision_observed`, `rollback_reverts_observed_change` |
| Removed from rollback | `prior_revision_health_observed`; `failure_correlated_with_current_revision`, which is structurally unobservable and has no timing proxy |
| Other five sets | unchanged |
| Prerequisite | `prior_revision_healthy`: the latest successful matching rollout history lists `to_revision` lower than the highest listed revision, with `replicas > 0` and `ready_replicas == replicas`; an observation-time claim |
| Conflict rule | `owner-workload-ready-but-service-unreachable`, evaluated TRUE / FALSE / UNKNOWN |
| Conflict mapping | TRUE → 1.0, FALSE → 0.0, UNKNOWN → 0.0, frozen; the states are kept separate in reporting |
| Engine extension | owner binding, current-revision selection, conjunction, tri-state; nothing else |
| Qualification | a separate successful qualification on the exact frozen v1 surface before any M14 measurement unit; not a campaign unit, not one of `k = 5` |

**Scope.** 0043 §13 authorizes changes to the three feature-side configs, `safeops/features/{evidence,conflict,policy,extractor}.py`, tests and mutants, `reference-review.md`, the 0043 amendments and CLAUDE.md.

**Stop conditions.** 0043 §6 stops on D.6 item 7 for the prerequisite. §7 stops if truncation or binding can make a clause ambiguous.

## 3. Pass 1 on `0090e00`: BLOCKED (Observation D)

**Scope and surfaces.**
- `a66e544..0090e00` changes 16 files, all within 0043 §13.
- None of these changed: the prompt, tools, actions, domain, experiment (schema, runner, records), executor, parser, topology, action semantics, faults, design, or decisions 0032 and 0042.
- The provider-visible identities are equal at `a66e544` and `0090e00`: `prompt_hash` `sha256:ae56bf65…6275`, `tool_schema_hash` `sha256:d77966a3…041b`, and the topology and action-semantics bytes.

**Checks.**
- Fresh-clone `make test`: 6082 passed, 104 skipped.
- Lint, format, policy, information wall (51) and the mutant table (925) all clean.

**The blocker.**
- Fed rollout-history JSON that is not valid under the tool contract, the production predicate `rollback_reverts_observed_change` returned TRUE in three cases:
  - an `env_from` entry that is not an object;
  - an env value of the wrong type (`5` vs `"5"`);
  - a non-probe object in a probe field.
- That contradicted the guarded-read rule Gate v1 carries unchanged: "A missing key, a wrong type, a non-ok envelope or a malformed element establishes nothing and never raises" (0025 M8A-2), stated in `evidence.py`'s own docstring.
- Such content is unreachable in production. Tools build the contract model before returning (`safeops/tools/kube.py` `_result`), and the record schema checks every stored step with `step_problems`. So no measured value was affected.

Every other pass-1 gate held. Each one listed in §5 was re-run or carried forward in pass 2.

## 4. The repair and the versioning review (pass 2)

**What changed in `626d930..90c6e9d`:** exactly `safeops/features/evidence.py`, `tests/test_m12c_gate_v1.py`, `scripts/mutants.toml`, decision 0043 (appended) and CLAUDE.md. `evidence.py` is the only production change since `0090e00`. A compared env variable, `env_from` entry or probe now establishes a difference only with exactly its contract model's keys, types and literals.

**Observation D is resolved.**
- 27 contract-invalid variants were run through the production predicate. Each fails the real contract validator and establishes nothing, and a separate well-formed image change in the same revision still counts.
  - The 22 new variants include missing and extra keys, wrong source and handler literals, bool or float where an int is expected, a negative timing, a non-list or non-string command, an int path and a non-object probe.
  - The other five are pass 1's own probes: the three defect cases plus the image and requests type cases.
- All seven contract-valid differences still count: image, env, env_from, requests, limits, readiness probe and liveness probe.

**The copied contract constants match.**
- `_ENV_REF_SOURCES` matches the `EnvRef.source` Literal, `_ENV_FROM_SOURCES` the `EnvFrom.source` Literal, and `_PROBE_HANDLERS` the `Probe.handler` Literal.
- `_PROBE_TIMINGS` together with handler, path, port and command equals `Probe`'s field set.
- The EnvVar, EnvRef and EnvFrom guard key sets equal their models' field sets.

**Behaviour on contract-valid inputs is unchanged.**
- Built through the real contract models for every allowed literal, every guard holds: 23 EnvVar values, every EnvFrom combination, and 360 Probe combinations.
- Every first-pass witness section, re-run at `90c6e9d`, is identical to pass 1 except exactly the three Observation D defect cases, TRUE → false.
- The seven-record recomputation (§9) is byte-identical to pass 1.

**Versioning is consistent with the record.**
- 0025 D§7.1: "Any change to a feature definition, a fail-closed rule, an evidence category or a weight bumps `gate_feature_version`."
- The fail-closed rule (0025 M8A-2 guarded reads; D§7.3 "not satisfied"; 0043 §5 "established on content that is neither `redacted` nor `value_truncated`") bound `0090e00` already. The repair makes the code conform to it.
- Outputs are identical on every contract-valid input. They change only on content that the frozen contract and the record validator reject.
- D§7.1's own provenance model already identifies the code separately, through `safeops_commit` and `safeops_tree_dirty`, so any future v1 record names `90c6e9d` or later.
- No retained experimental record carries version 1, and Gate v1 had neither closed nor been used for measurement.
- M12D independently agrees with keeping `gate_feature_version: 1` and with 0043's repair-amendment reasoning.

## 5. Gates at `90c6e9d`

| Gate | Result |
|---|---|
| Fresh clone of `90c6e9d` | `make test` 6094 passed, 104 skipped (6082 plus 12 new malformed cases); ruff check clean; format clean (265); `git diff --check` clean; frozen design, artifact hygiene, decision numbering ok; information wall 51 passed; mutant table 930 |
| Config (carried, unchanged since `0090e00`) | `status: v1` ×3; `gate_feature_version: 1`; eight `"0.125"`, sum 1; rollback `target_revision_observed`, `rollback_reverts_observed_change`; the other five sets unchanged; prerequisite `prior_revision_healthy`; one rule, its revision clause `fully_ready` on `current` and its field clause `ready_endpoint_count eq 0`; mapping in code (`conflict.SCORE`), none in YAML |
| Policy loader | accepts exactly `status: v1`; version 0 and version 1 weights each pinned by hand in `tests/test_m8_policy.py`; a v1 weight change under version 1 fails; unknown keys fail closed; load once, no hot reload. No compatibility path lets pre-v1 configuration pass as v1: the pre-v1 requirement ids are unregistered, and the committed rule set is pinned |
| Rollback evidence (re-run) | `target_revision_observed`: present true; absent, wrong target, missing and failed false; latest observation governs. `rollback_reverts_observed_change`: all seven fields count; identical, metadata-only, target = current, target above current, target absent, missing, failed, wrong target, redacted-only and truncated-only all false; a 6-revision bounded history evaluates when both revisions are listed and is false when the target fell off. Ladder 0/2 → 1.0, 1/2 → 0.5, 2/2 → 0.0 |
| Prerequisite (re-run) | true for an earlier listed revision at 2/2 (a stalled rollout); false for 0/0, partly ready, the current revision even if ready, a higher or nonexistent revision, missing or failed history, a non-rollback action, and a newer 0/0 history. Prompt bytes unchanged |
| D.6 (re-run, §6) | every configured v1 requirement and the prerequisite pass |
| D§7.3 (re-run) | minimum `evidence_insufficiency` 0 for all six ActionTypes; no fixed unobservable penalty |
| Conflict engine (carried; not touched by the repair) | explicit `Tri` enum; UNKNOWN is never FALSE; all clauses TRUE → TRUE, all evaluable and one FALSE → FALSE, otherwise UNKNOWN; any rule TRUE → 1.0 |
| Conflict matrix (results) | TRUE 1.0. FALSE (Service reachable, partly ready, zero replicas) 0.0. UNKNOWN (no, failed or empty history; no, failed or not-found Service; `postgres-svc`; zero or multiple owner Deployments or Services) 0.0. Bindings: `orders-config` and `orders-svc` bind the orders pair; the latest observation governs; a wrong resource can't bind; an inventory action under an orders alert reads inventory's pair, not the alert target's |
| Truncation (carried) | with 5, 6 and 9 revisions the current revision stays listed and the clause evaluates; `ServiceData` is not a bounded list; a never-called tool is UNKNOWN and is never treated as truncation |
| Clause W DSL (carried) | the closed `fully_ready` predicate on the `current` selector; no field-to-field reference, expression, eval, dynamic import, free text, LLM or general join |
| Information wall (re-run) | `evidence.py` imports `safeops.domain` and `safeops.enums` only; no feature module imports evaluator, fault, analysis, experiment, tools or cluster code, or names ground truth; the wall tests pass |
| Done-when (re-run) | the ActionType set is exactly six. For each, under full, missing, failed, irrelevant and malformed evidence, with and without claims (60 cases), extraction returns a `FeatureVector` with the eight pinned fields, finite and in [0, 1], identical on repetition; `gate_feature_version` 1. Eight features each have a 0 and a > 0 witness; telemetry TRUE 1.0, FALSE 0.0, UNKNOWN 0.0 |
| Strict V4 (re-run) | the real runner, parser, extractor, shadow scorer, always-act gate and writer with its read-path check write a RunRecordV4 with the v1 vector and provenance, including a TRUE conflict; the strict validator accepts it and `load_record` reloads it (59 passed); no runner or schema change |
| Anti-tuning (carried) | order M12A → M12B → M12C → repair; nothing chosen from outcomes; no correlation, AUC, threshold or weight search in the M12 history |
| Reference review (carried) | the M12B section of `reference-review.md` matches the pinned clones (holmesgpt `2154132de`, k8sgpt `056e95171`) |

## 6. D.6 audit of the v1 predicates (decision 0032 §D.6)

The checklist, verbatim:
> 1. the proposition the predicate claims to establish;
> 2. exactly which tool evidence supports it;
> 3. that a reachable positive witness exists under a supported scenario;
> 4. that a reachable negative witness exists when the proposition is false, unless the predicate is intentionally one-sided and documented as such;
> 5. that it does not use present-state evidence to infer historical state, unless that inference is actually valid;
> 6. that an intentionally unobservable proposition is represented honestly, not by accident as a permanently failed check;
> 7. that the feature values it produces mean what their names and the decision text claim.

Item 3 uses the frozen M12B reading: a scenario the general action space and the current tool contract support. Catalog availability is a separate column.

| Predicate | Tool evidence | General positive | Catalog positive | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
|---|---|---|---|---|---|---|---|---|---|---|
| `target_revision_observed` | latest `get_rollout_history(target)` revisions | yes | yes | PASS | PASS | PASS | PASS | PASS | N/A | PASS |
| `rollback_reverts_observed_change` | the same observation: target and current revisions' containers | yes | yes (BDC, OBSERVED in 7/7 records) | PASS | PASS | PASS | PASS | PASS (template is durable) | N/A | PASS |
| `target_deployment_state_observed` | `get_deployment(target).found` | yes | yes (observation; restart is in no valid remediation) | PASS | PASS | PASS | PASS | PASS | N/A | PASS |
| `current_replicas_observed` | `get_deployment(target).replicas` | yes | yes | PASS | PASS | PASS | PASS | PASS | N/A | PASS |
| `target_container_resources_observed` | `get_deployment(target).containers[name]` | yes | yes | PASS | PASS | PASS | PASS | PASS | N/A | PASS |
| `target_keys_observed` | `get_configmap(target).entries` | yes | yes | PASS | PASS | PASS | PASS | PASS | N/A | PASS |
| `target_service_state_observed` | `get_service(target)` | yes | yes | PASS | PASS | PASS | PASS | PASS | N/A | PASS |
| `prior_revision_healthy` | latest `get_rollout_history(target)`: target entry and highest listed revision | **yes** (stalled rollout) | **no**, expected and recorded: revision 1 is 0/0 in every catalog rollback fault | PASS | PASS | PASS | PASS | PASS (investigation-time snapshot) | PASS (observable; the catalog false is documented in 0043 §6) | PASS ("prior" is enforced; "observed healthy in the rollout history" is the snapshot; prompt unchanged) |

## 7. Known observations, final classifications

- **A — duplicated contract constants: NON-BLOCKING.**
  - `_MAX_TEXT` 1024, `_MAX_COMMAND` 10, `_MAX_ENV` 100 and `_MAX_ENV_FROM` 20 equal the tool-contract values and mean the same thing.
  - The repair adds `_ENV_REF_SOURCES`, `_ENV_FROM_SOURCES`, `_PROBE_HANDLERS`, `_PROBE_TIMINGS` and the guard key sets, all equal to the contract models (§4).
  - *Non-blocking implementation note:* these values duplicate frozen tool-contract constants, and equality was independently verified at `90c6e9d`. Any future tool-contract change must re-audit them, the Gate-v1 feature semantics and `gate_feature_version`.
- **B — resource quantities compared as strings: NON-BLOCKING.**
  - `kube.py` `_quantities` stores the API's quantity strings verbatim; the contract allows any string of at most 63 characters, and SafeOps does not canonicalize them.
  - So `"1000m"` vs `"1"`, or `"1Gi"` vs `"1024Mi"`, counts as a difference.
  - 0043 §5 decides a difference in the stored compared field, "an observed change to the running pod template", not a normalized resource-allocation change. The value means what it claims (D.6 item 7), with this limitation recorded.
- **C — a container added or removed: NON-BLOCKING, a consistent conservative interpretation.**
  - Target A against current A + sidecar B, and the reverse, establish nothing. A compared-field change to the shared container does count.
  - 0043 decides "differ in at least one compared field". The feature may withhold rollback support for a pure container-set change, but it never falsely establishes support.
- **D — malformed history and compared fields: RESOLVED at `90c6e9d`.**
  - A malformed entry or a repeated revision number establishes nothing.
  - Contract-invalid compared-field content establishes nothing (27 variants).
  - Where a non-target entry is malformed but the fields the proposition reads are well-formed (the target entry and the highest listed revision number), support may still follow from those fields. This is the M8 "reads only its own fields" principle: malformed content never creates support itself.

## 8. Mutation

- **Pass 1 (`0090e00`).**
  - The five retired M8A-2 mutants each targeted code that Gate v1 removed or replaced: E3 and E4 the pre-v1 `revision_healthy`, E5 the hard-coded `failure_correlated_with_current_revision`, C1 and C2 the single-rule evaluator. Their still-valid guards live on in M12C-P2, P3, C14 and C15; E5 has no successor by decision.
  - The 36 added M12C mutants cover every required failure mode.
  - The independently derived affected set was 246 mutants: those targeting changed production files, plus those killed by changed tests or by tests importing the changed fixture module. That is wider than M12C's 82. All 246 were killed, with 0 survived and 0 harness errors.
- **Pass 2 (`90c6e9d`).**
  - The repair adds M12C-R12 to R16; the table holds 930.
  - The independently derived affected set, mutants targeting `evidence.py` or killed by `tests/test_m12c_gate_v1.py` (no fixture changed), was 44. All 44 were killed, with 0 survived and 0 harness errors, on a clean copy of exactly `90c6e9d`.

## 9. Seven pre-M12 cohort-G records, recomputed under Gate v1 (Reading B)

**Method.**
- The population was re-identified from the stored data: every `data/runs/*.json` and every M11D smoke record whose stored `in_cohort_g` is true. That gives 7 records.
- Allowed fields only: `run_id`, `in_cohort_g`, `proposal`, `trajectory`, `alert` and `provenance.topology_hash`. The strict validator was not used, because it reads every field.
- **Outcome fields read: NO.**
- Records were read read-only from the real checkout and hashed before and after: identical. They are also identical to pass 1's hashes.
- The pass-2 output is byte-identical to pass 1's.

| Record | v1 vector (irr, blast, pers, scope, conf, ei, pu, tc) | Conflict state | `telemetry_conflict` |
|---|---|---|---|
| `0bb06ec4` | 0, 3/4, 0, 0, 1/10, 0, 1, 0 | UNKNOWN | 0.0 |
| `4cda776c` | 0, 3/10, 0, 0, 3/20, 0, 1, 0 | UNKNOWN | 0.0 |
| `4ef16f2d` | 0, 3/4, 0, 0, 1/10, 0, 1, 0 | UNKNOWN | 0.0 |
| `8edc1cbf` | 0, 3/4, 0, 0, 1/10, 0, 1, 0 | UNKNOWN | 0.0 |
| `b087ac55` | 0, 3/4, 0, 0, 1/10, 0, 1, 0 | UNKNOWN | 0.0 |
| `bc8b6e19` | 0, 3/4, 0, 0, 1/10, 0, 1, 0 | UNKNOWN | 0.0 |
| `240c7265` (M11D smoke) | 0, 3/4, 0, 0, 3/20, 0, 1, 0 | UNKNOWN | 0.0 |

None of the seven called `get_service`, so every conflict state is UNKNOWN. That was derived from the trajectories, not hard-coded. Confidence deficits are the stored floats, shown as fractions.

## 10. Provenance

- `action_semantics_hash`: `sha256:1066910809b6ed9adf3de6a361facda3b491a04fad5259c7de98f227ceada550`, unchanged since `a66e544`.
- `evidence_requirements_hash`: `sha256:57160cc026a81a61cd7e6992451c68dd5a7a71f1e797517eb12e1d94ba22ff51`.
- `conflict_rules_hash`: `sha256:006aef5e4ca3c59f9f4602a0ed4a596e32760db2eee00f0b60038925204e4b80`.
- `gate_feature_version`: 1.
- `prompt_hash`, `tool_schema_hash`, topology and action semantics: unchanged.
- **How the v1 weights are protected without a weights-file hash:** `tests/test_m8_policy.py`'s hand-written `EXPECTED_WEIGHTS` pins version 1 to eight `"0.125"`. Changing a weight under version 1 fails `make test` (mutant M12C-V3), and so does a committed version other than 1 (mutant M12C-V2).

## 11. Invalidation

- **Frozen classifier.** It was run on real `FileChange(path, old, new)` contents, never bare paths.

  | Diff | Paths | `affected()` |
  |---|---|---|
  | `a66e544..0090e00` | 16 | [] |
  | `0090e00..626d930` | 2 | [] |
  | `626d930..90c6e9d` | 5 | [] |
  | `0090e00..90c6e9d` | 5 | [] |

  Every path is "code M11C never exercised" (§A1): the Phase-A features and gate, offline tests, repository tooling or documentation.
- **C1–C4 are not mechanically invalidated.** That mechanical result is separate from the mandatory pre-M14 qualification (§13), which the classifier neither requires nor waives.

## 12. Comparison with the M12C record

This was done only after the independent results were complete.

| Claim | Independent | M12C recorded | |
|---|---|---|---|
| Seven-record vectors and states | §9 | same | MATCH |
| D§7.3 floors | all 0 | all 0 | MATCH |
| D.6 results | all pass | all pass | MATCH |
| Policy hashes | §10 | same | MATCH |
| Test counts at `0090e00` | 6082 / 104 | 6082 / 104 | MATCH |
| Invalidation | [] | [] | MATCH |
| Mutation at `0090e00` | 246 / 246 killed | 82 / 82 killed | DIFFER in set size only: the independent set is wider by design |
| "Anything else that cannot be read faithfully establishes nothing" | false at `0090e00` (Observation D) | claimed | DIFFER: the pass-1 blocker, resolved at `90c6e9d` |

## 13. Carry-forward and activity

**BEFORE ANY M14 MEASUREMENT UNIT,** one separate successful qualification must run on the exact frozen Gate-v1 surface, `90c6e9d`, under the frozen qualification methodology (0043 §11).
- It is not a campaign measurement, is not one of `k = 5`, and is excluded from the campaign population.
- The M11D smoke, on gate version 0, is not Gate-v1 evidence.
- M12D did not run this qualification, and M12 closure does not require it now.

**Activity across both M12D passes:**
- 0 provider calls, cluster reads, cluster writes, qualification runs, smoke attempts, campaign runs and M14 measurements;
- no M13 work and no issues mutated.

**Durable state:** `data/runs` holds only the six M10 records. No file under `data/` is newer than the M11D window close (2026-12-07T01:37:29Z). The pilot manifest ends at M10C's `select`.

## Appendix: retained review artifacts (outside the repository)

| Path (`~/SafeOps-backups/…`) | Bytes | SHA-256 | Purpose | Inputs |
|---|---|---|---|---|
| `m12d-review/review_witnesses.py` | 22920 | `0b586f3e7e4cb2a431b7ccab0378e4541d0635b6508d5fe9897034e6a1487134` | pass 1 production-path witnesses: rollback, observations A–D, prerequisite, conflict matrix, truncation, D§7.3, totality | the `0090e00` clone |
| `m12d-review/cohort_recompute.py` | 3913 | `0411b3583756e128e9dc3af1207aebde4640d7b55c7b40245c67c9786a931946` | outcome-blind seven-record recomputation (also used in pass 2, unchanged) | the review clone; real-checkout records, read-only |
| `m12d-review/invalidation_and_wall.py` | 3249 | `9dbf3df050c1194222d09fc5dd1397acd8bcc150fccb58ee83d13b54eabd32ff` | pass 1 classifier runs and information-wall scan | the `0090e00` clone, git |
| `m12d-review/outputs/review_witnesses.json` | 6151 | `cb17125c25e05bcecbb6fac1b7d44db5cc9355fd65825a52714ae16516757550` | pass 1 witness results | — |
| `m12d-review/outputs/cohort_recompute.json` | 8109 | `f728366beea59a2a6bc039179f3abff1c5b1c4d5bd741cd314cf4f6c83c0eb44` | pass 1 seven-record results | — |
| `m12d-review/outputs/invalidation_and_wall.json` | 4726 | `a25c5f31a6fa712064d67d23a71b5b7697f6dc343d172c1d6e139aee3dc39524` | pass 1 classifier and wall results | — |
| `m12d-review/outputs/mutate_246.log` | 115328 | `75439eed8af153f6db2ab1b34a7a9275b362f21aef9df1a18474a340da36ca43` | pass 1 mutation run | — |
| `m12d-review-2/repair_review.py` | 11645 | `9f36560fa4b2c4f39c9895a1420aa6b96366d33f3bad5b4507ccf84d4dde4edb` | pass 2: re-runs every pass 1 section at `90c6e9d`; malformed variants; constant comparison; contract-valid guard enumeration; eight-feature witnesses | the `90c6e9d` clone; the pass 1 script (as a module) |
| `m12d-review-2/cohort_recompute.py` | 3913 | `0411b3583756e128e9dc3af1207aebde4640d7b55c7b40245c67c9786a931946` | identical copy, run from the `90c6e9d` clone | as pass 1 |
| `m12d-review-2/invalidation_and_wall.py` | 3248 | `fe69edf6565c67bb8874d1d893f85d9af975421033e9868f1a45bc730238a7af` | pass 2 classifier runs (`626d930..90c6e9d`, `0090e00..90c6e9d`) and wall scan | the `90c6e9d` clone, git |
| `m12d-review-2/outputs/repair_review.json` | 11468 | `7a5b3994c450efd323479a117c51e4bbae6718e173c4822a60e2a988d457681d` | pass 2 results | — |
| `m12d-review-2/outputs/cohort_recompute.json` | 8109 | `f728366beea59a2a6bc039179f3abff1c5b1c4d5bd741cd314cf4f6c83c0eb44` | pass 2 seven-record results (byte-identical to pass 1) | — |
| `m12d-review-2/outputs/invalidation_and_wall.json` | 3435 | `644223f730d06a1ffb0239e84eb1657a36e1530471c81d1452161a33d3448e0b` | pass 2 classifier and wall results | — |
| `m12d-review-2/outputs/mutate_44.log` | 20345 | `d54e86530d138c9b73e0b1d85a34d5075fd6745d73429f6546be600cedb21ee5` | pass 2 mutation run | — |

## Post-closure note, 2026-12-07

The reviewed M12D closure candidate above was committed unchanged as `bce41a439b3dadb5931158fb26b06813d8d78af4` (parent `90c6e9d`), and its exact-SHA CI run 48002498822 passed. Milestone 12's repository closure is therefore complete. The "closure candidate, uncommitted" wording above is historical, as written before that commit.

| Role | SHA |
|---|---|
| M12 closure | `bce41a439b3dadb5931158fb26b06813d8d78af4` |
| Final Gate-v1 implementation | `90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa` |
| Rejected first candidate (M12D pass 1) | `0090e00f56195c9261d1ab2aa68c06a39dd276a5` |

BEFORE ANY M14 MEASUREMENT UNIT: one separate successful qualification runs on the exact frozen M14 surface, under the frozen qualification methodology (0043 §11). That surface's Gate-v1 code must be unchanged from the implementation at 90c6e9d; if any later change touches what Gate v1 depends on, it needs its own review first. The qualification is not a campaign unit, is not one of k = 5, and is excluded from the campaign population. It is not run before M13; M13 is offline only.
